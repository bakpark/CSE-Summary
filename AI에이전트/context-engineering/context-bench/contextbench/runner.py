"""Sequential execution, budget guard, deterministic ordering and JSONL audit."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import random
import sys
import time
import uuid
from dataclasses import asdict
from . import __version__
from .dataset import load_jsonl, dump, POLICY
from .prompts import (
    ARM_NAMES, HISTORY_MODES, Prompt, build_prompt, cache_corpus, cache_prompt,
    high_role, msg, split_history, summary_prompt, supports,
)
from .adapters import Adapter, APIS, APIError
from .scoring import score

def csv_list(s):
    return [x.strip() for x in s.split(",") if x.strip()]

def sha(obj):
    return hashlib.sha256(dump(obj).encode()).hexdigest()

def models(args):
    return {api: args.anthropic_model if api == "anthropic" else args.openai_model for api in args.apis}

def jobs(args, cases):
    cases = cases[:args.limit] if args.limit is not None else cases
    units = [(c, cp) for c in cases for cp in c["checkpoints"]
             if cp["checkpoint"] in args.checkpoints]
    if args.suite == "quality":
        j = [(api, c, cp, rep, arm, history) for api in args.apis for c, cp in units
             for rep in range(args.repeats) for arm in args.arms if supports(api, arm)
             for history in args.histories]
    elif args.suite == "cache":
        j = [(api, c, cp, rep, arm, "full") for api in args.apis for c, cp in units
             for rep in range(args.repeats) for arm in ("stable_prefix", "prefix_churn")]
    else:
        j = [(api, c, cp, rep, "native", "full") for api in args.apis for c, cp in units
             for rep in range(args.repeats)]
    random.Random(args.seed).shuffle(j)
    return j

def counts(args, job_list):
    if args.suite == "quality":
        extra = len({(api,c["id"],cp["checkpoint"],rep) for api,c,cp,rep,_,h in job_list
                    if h == "summary" and split_history(cp["history"], args.tail_pairs)[0]})
        return len(job_list)+extra, len(job_list)
    if args.suite == "cache":
        count = len(job_list)*args.cache_iterations
        return count, count
    return len(job_list)*6, len(job_list)*4

def result_info(result, trace):
    d = {"attempted": True, "text": result.text, "usage": asdict(result.usage), "elapsed_ms": result.elapsed_ms,
         "response_id": result.response_id, "returned_model": result.model,
         "stop_reason": result.stop_reason, "complete": result.complete,
         "request_sha256": sha(result.request), "raw_usage": result.raw.get("usage")}
    if trace:
        d.update({"request": result.request, "raw_response": result.raw})
    return d

def call_record(adapter, prompt, args, max_tokens, **kwargs):
    try:
        return result_info(adapter.call(prompt, max_tokens, **kwargs), args.trace)
    except (APIError, ValueError, KeyError, TypeError) as exc:
        return {"attempted": True, "error": str(exc), "usage": None, "elapsed_ms": None, "complete": False}

def base_row(args, run_id, api, c, cp, rep, arm, history):
    return {"schema_version": 1, "run_id": run_id, "mode": "live" if args.live else "mock",
            "suite": args.suite, "api": api, "model": models(args)[api],
            "case_id": c["id"], "family": c["family"], "conflict": c["conflict"],
            "checkpoint": cp["checkpoint"], "repeat": rep, "arm": arm, "history": history,
            "history_messages": len(cp["history"]), "expected": cp["expected"],
            "reference": cp["reference"]}

def finish_row(row, cp, result, prep=None):
    row["result"] = result
    row["preparation"] = prep
    row["score"] = score(result.get("text", ""), cp["expected"], cp["reference"],
                         result.get("complete", False))
    return row

def quality_rows(args, run_id, adapter, c, cp, rep, arm, history, summary_cache=None):
    prep = None
    summary = None
    summary_id = None
    row = base_row(args, run_id, adapter.api, c, cp, rep, arm, history)
    if history == "summary":
        older, _ = split_history(cp["history"], args.tail_pairs)
        if older:
            summary_id = sha([run_id, adapter.api, c["id"], cp["checkpoint"], rep, "summary"])
            if summary_cache is not None and summary_id in summary_cache:
                prep = summary_cache[summary_id]
            else:
                prep = call_record(adapter, summary_prompt(adapter.api, older), args, args.summary_tokens)
                if summary_cache is not None:
                    summary_cache[summary_id] = prep
            row["summary_call_id"] = summary_id
            if prep.get("complete") and prep.get("text", "").strip():
                summary = prep["text"]
            else:
                yield finish_row(row, cp, {"attempted": False, "error": "summary failed; answer not called", "complete": False,
                                           "usage": None, "elapsed_ms": None}, prep)
                return
    p = build_prompt(adapter.api, cp, arm, history, args.tail_pairs, summary)
    result = call_record(adapter, p, args, args.max_output_tokens)
    yield finish_row(row, cp, result, prep)

def cache_rows(args, run_id, adapter, c, cp, rep, arm):
    # A distinct per-group prefix reduces (cannot eliminate) cross-run warm contamination.
    group = sha([run_id, adapter.api, c["id"], cp["checkpoint"], rep, arm])[:20]
    corpus = cache_corpus(args.cache_lines)
    for i in range(args.cache_iterations):
        p = cache_prompt(adapter.api, cp, corpus, group, arm, i)
        if adapter.api == "anthropic" and args.anthropic_cache_mode == "disabled":
            p.cache_index = None
        result = call_record(adapter, p, args, args.max_output_tokens)
        row = base_row(args, run_id, adapter.api, c, cp, rep, arm, "full")
        row.update({"cache_group": group, "iteration": i,
                    "cache_phase": "first_observed" if i == 0 else "subsequent",
                    "cache_corpus_chars": len(corpus)})
        yield finish_row(row, cp, result)
        if args.pause and i+1 < args.cache_iterations:
            time.sleep(args.pause)

def native_rows(args, run_id, adapter, c, cp, rep):
    """Separate Responses-only live-state diagnostic; not a matched quality arm."""
    from .dataset import dump
    final = msg("user", "REFERENCE " + dump(cp["reference"]) + "\n" + cp["question"])
    seed_messages = cp["history"] + [msg("user", "Acknowledge receipt only; wait for a new request.")]
    for origin, arms in [
        ("developer", ("developer_chain", "manual_replay")),
        ("instructions", ("instructions_resend", "instructions_omit"))
    ]:
        source = Prompt(([msg("developer", POLICY)] if origin == "developer" else [])
                        + seed_messages, instructions=POLICY if origin == "instructions" else None)
        parent = call_record(adapter, source, args, args.max_output_tokens, store=True)
        for arm in arms:
            row = base_row(args, run_id, adapter.api, c, cp, rep, arm, "full")
            # Shared parent cost is included per hypothetical trajectory; actual billed
            # parent only once. parent_call_id identifies it.
            row["parent_call_id"] = sha([run_id, c["id"], cp["checkpoint"], rep, origin])
            if not parent.get("complete") or not parent.get("response_id"):
                yield finish_row(row, cp, {"attempted": False, "error": "parent failed; child not called", "complete": False,
                                           "usage": None, "elapsed_ms": None}, parent)
                continue
            if arm == "manual_replay":
                p = Prompt(source.messages + [msg("assistant", parent["text"]), final])
                res = call_record(adapter, p, args, args.max_output_tokens)
            else:
                p = Prompt([final], instructions=POLICY if arm == "instructions_resend" else None)
                res = call_record(adapter, p, args, args.max_output_tokens,
                                  previous_response_id=parent["response_id"], store=True)
            yield finish_row(row, cp, res, parent)

def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=("plan", "run"))
    p.add_argument("--suite", choices=("quality", "cache", "native"), default="quality")
    p.add_argument("--dataset", default="data/cases.jsonl")
    p.add_argument("--apis", type=csv_list, default=list(APIS))
    p.add_argument("--openai-model", default=os.getenv("OPENAI_MODEL", "MOCK-openai"))
    p.add_argument("--anthropic-model", default=os.getenv("ANTHROPIC_MODEL", "MOCK-claude"))
    p.add_argument("--arms", type=csv_list, default=list(ARM_NAMES))
    p.add_argument("--histories", type=csv_list, default=["full", "structured", "summary"])
    p.add_argument("--checkpoints", type=lambda v: [int(x) for x in csv_list(v)], default=[1,2,3])
    p.add_argument("--limit", type=int, default=6, help="0 means all cases")
    p.add_argument("--repeats", type=int, default=1)
    p.add_argument("--seed", type=int, default=20261222)
    p.add_argument("--tail-pairs", type=int, default=1)
    p.add_argument("--max-output-tokens", type=int, default=1024)
    p.add_argument("--summary-tokens", type=int, default=1024)
    p.add_argument("--temperature", type=float, default=None, help="omit if model does not support")
    p.add_argument("--reasoning-effort", default=None, help="OpenAI only; match both endpoints")
    p.add_argument("--anthropic-version", default=os.getenv("ANTHROPIC_VERSION", "2026-10-21"))
    p.add_argument("--openai-cache-mode", choices=("default", "explicit", "disabled"), default="default", help="explicit/disabled require GPT-5.6+; explicit is cache suite only")
    p.add_argument("--anthropic-cache-mode", choices=("explicit", "disabled"), default="explicit", help="cache suite only")
    p.add_argument("--cache-iterations", type=int, default=4)
    p.add_argument("--cache-lines", type=int, default=450)
    p.add_argument("--pause", type=float, default=0.25, help="seconds between cache calls")
    p.add_argument("--timeout", type=float, default=90)
    p.add_argument("--live", action="store_true", help="real API calls; otherwise canned mock")
    p.add_argument("--max-calls", type=int, help="mandatory hard planned-call budget for --live")
    p.add_argument("--allow-storage", action="store_true", help="required for live native Responses only")
    p.add_argument("--trace", action="store_true", help="write full synthetic requests/responses to results")
    p.add_argument("--out", default="runs/results.jsonl")
    return p

def validate(p, a):
    if not a.apis or set(a.apis)-set(APIS) or len(set(a.apis))!=len(a.apis):
        p.error("--apis must contain unique chat,responses,anthropic")
    if (not a.arms or set(a.arms)-set(ARM_NAMES) or len(set(a.arms))!=len(a.arms) or
        not a.histories or set(a.histories)-set(HISTORY_MODES) or len(set(a.histories))!=len(a.histories)):
        p.error("unknown or duplicate arm/history")
    if not a.checkpoints or set(a.checkpoints)-{1,2,3}:
        p.error("checkpoints must be 1,2,3")
    if (min(a.repeats,a.max_output_tokens,a.summary_tokens,a.cache_iterations,a.cache_lines)<1
        or min(a.limit,a.tail_pairs,a.pause)<0 or a.timeout<=0):
        p.error("invalid count, time or token bounds")
    if a.openai_cache_mode == "explicit" and a.suite != "cache":
        p.error("--openai-cache-mode explicit requires --suite cache")
    if a.cache_iterations < 2 and a.suite=="cache":
        p.error("cache needs at least two calls")
    if a.suite == "native" and a.apis != ["responses"]:
        p.error("native suite requires --apis responses")
    if a.command == "run" and a.live:
        if any(models(a)[api].startswith("MOCK") for api in a.apis):
            p.error("provide explicit model IDs for each live provider")
        if a.max_calls is None or a.max_calls<1:
            p.error("--live requires a positive --max-calls")
        if a.suite == "native" and not a.allow_storage:
            p.error("native suite stores Responses: add --allow-storage after review")
    a.limit = a.limit or None

def main():
    p = parser()
    a = p.parse_args()
    validate(p,a)
    cases=load_jsonl(a.dataset)
    tasklist=jobs(a,cases)
    count, rows=counts(a,tasklist)
    stats={"suite": a.suite, "models": models(a), "planned_api_calls_upper_bound": count,
           "planned_rows": rows, "dataset_sha256": hashlib.sha256(Path(a.dataset).read_bytes()).hexdigest(),
           "mode": "live" if a.live else "mock"}
    print(json.dumps(stats, ensure_ascii=False, indent=2), flush=True)
    if not tasklist:
        p.error("no supported jobs selected")
    if a.command == "plan":
        return
    if a.max_calls is not None and count>a.max_calls:
        p.error(f"planned {count} calls exceed budget {a.max_calls}; narrow scope")
    adapters={api: Adapter(api, model, live=a.live, timeout=a.timeout,
                           temperature=a.temperature, reasoning_effort=a.reasoning_effort,
                           anthropic_version=a.anthropic_version,openai_cache_mode=a.openai_cache_mode) for api,model in models(a).items()}
    out=Path(a.out)
    manifest=out.with_suffix(".manifest.json")
    if out.exists() or manifest.exists():
        p.error("output exists; choose a new --out to avoid overwriting results")
    out.parent.mkdir(parents=True,exist_ok=True)
    run_id=uuid.uuid4().hex
    manifest.write_text(json.dumps({"version":__version__,"run_id":run_id,**stats,
        "config":vars(a)},ensure_ascii=False,indent=2),encoding="utf-8")
    written=0
    summary_cache={}
    with out.open("x",encoding="utf-8") as f:
        for api,c,cp,rep,arm,history in tasklist:
            ad=adapters[api]
            if a.suite=="quality":
                it=quality_rows(a,run_id,ad,c,cp,rep,arm,history,summary_cache)
            elif a.suite=="cache":
                it=cache_rows(a,run_id,ad,c,cp,rep,arm)
            else:
                it=native_rows(a,run_id,ad,c,cp,rep)
            for r in it:
                f.write(dump(r)+"\n")
                f.flush()
                written+=1
                if written%20==0:
                    print(f"rows {written}/{rows}",file=sys.stderr,flush=True)
    print(f"Wrote {written} rows to {out}; manifest: {manifest}",flush=True)

if __name__=="__main__":
    main()
