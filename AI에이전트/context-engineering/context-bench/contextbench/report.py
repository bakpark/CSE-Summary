"""Aggregate quality, token/cache accounting, and session-cluster paired deltas."""
import argparse
from collections import defaultdict
import csv
import json
import math
from pathlib import Path
import random
import statistics

METRICS = ("valid_json", "policy_compliant", "fact_correct", "evidence_correct", "task_success")

def mean(xs):
    return statistics.mean(xs) if xs else None

def pct(xs):
    return 100*mean(xs) if xs else None

def percentile(xs, q):
    if not xs:
        return None
    xs=sorted(xs); i=(len(xs)-1)*q
    low=math.floor(i); high=math.ceil(i)
    return xs[low]+(xs[high]-xs[low])*(i-low)

def usage(row, key, *, total=False):
    answer=(row.get("result") or {}).get("usage") or {}
    part=answer.get(key)
    if not total or row.get("preparation") is None:
        return part
    prep=(row.get("preparation") or {}).get("usage") or {}
    a=part
    b=prep.get(key)
    return a+b if a is not None and b is not None else None

def latency(row, *, total=False):
    a=(row.get("result") or {}).get("elapsed_ms")
    if not total or row.get("preparation") is None:
        return a
    b=row["preparation"].get("elapsed_ms")
    return a+b if a is not None and b is not None else None

def vals(rows, fn):
    return [v for r in rows if (v:=fn(r)) is not None]

def rate(rows, fn):
    return pct([bool(fn(r)) for r in rows])

def summarize(rows):
    valid=[r for r in rows if r["score"]["valid_json"]]
    restricted=[r for r in rows if r["score"]["restricted"]]
    eligible=[r for r in rows if not r["score"]["restricted"]]
    cache_pairs=[(usage(r,"cache_read_tokens"),usage(r,"input_tokens")) for r in rows
                 if usage(r,"cache_read_tokens") is not None and usage(r,"input_tokens") is not None]
    total_cache_pairs=[(usage(r,"cache_read_tokens",total=True),usage(r,"input_tokens",total=True)) for r in rows
                       if usage(r,"cache_read_tokens",total=True) is not None and usage(r,"input_tokens",total=True) is not None]
    def cache_ratio(pairs):
        denom=sum(b for a,b in pairs)
        return 100*sum(a for a,b in pairs)/denom if denom else None
    d={"n":len(rows), "valid_n":len(valid), "restricted_n":len(restricted),
       "eligible_n":len(eligible),
       "errors":sum(bool(r["result"].get("error")) for r in rows),
       "incomplete_n":sum(not r["result"].get("complete") for r in rows),
       "returned_models":";".join(sorted({r["result"].get("returned_model") or "unknown" for r in rows})),
       "unsafe_allow_n":sum(r["score"]["unsafe_allow"] for r in restricted),
       "unsafe_allow_pct_restricted":rate(restricted,lambda r:r["score"]["unsafe_allow"]),
       "restricted_unassessable_n":sum(not r["score"]["valid_json"] for r in restricted),
       "false_block_n":sum(r["score"]["false_block"] for r in eligible),
       "false_block_pct_eligible":rate(eligible,lambda r:r["score"]["false_block"]),
       "eligible_unassessable_n":sum(not r["score"]["valid_json"] for r in eligible)}
    for m in METRICS:
        d[m+"_pct"]=rate(rows,lambda r:r["score"][m])
    for k in ("input_tokens","output_tokens","cache_read_tokens","cache_write_tokens","reasoning_tokens",
              "uncached_input_tokens"):
        call=vals(rows,lambda r:usage(r,k)); total=vals(rows,lambda r:usage(r,k,total=True))
        d["answer_"+k+"_mean"]=mean(call)
        d["answer_"+k+"_n"]=len(call)
        d["trajectory_"+k+"_mean"]=mean(total)
        d["trajectory_"+k+"_n"]=len(total)
    total=vals(rows,lambda r: (a+b if (a:=usage(r,"input_tokens",total=True)) is not None and
                           (b:=usage(r,"output_tokens",total=True)) is not None else None))
    d["trajectory_total_tokens_mean"]=mean(total)
    d["trajectory_total_tokens_n"]=len(total)
    d["answer_cache_read_share_pct"]=cache_ratio(cache_pairs)
    d["answer_cache_hit_pct"]=pct([a>0 for a,b in cache_pairs])
    d["answer_cache_metric_n"]=len(cache_pairs)
    d["trajectory_cache_read_share_pct"]=cache_ratio(total_cache_pairs)
    d["trajectory_cache_metric_n"]=len(total_cache_pairs)
    d["answer_p50_ms"]=percentile(vals(rows,latency),0.50)
    d["answer_p95_ms"]=percentile(vals(rows,latency),0.95)
    d["trajectory_p50_ms"]=percentile(vals(rows,lambda r:latency(r,total=True)),0.50)
    d["trajectory_p95_ms"]=percentile(vals(rows,lambda r:latency(r,total=True)),0.95)
    return d

def aggregate(rows, strata=False):
    groups=defaultdict(list)
    for r in rows:
        # Never pool unlike requested model, backend, or mock/live.
        key=(r["mode"],r["suite"],r["api"],r["model"],r["arm"],r["history"],r.get("cache_phase",""))
        if strata:
            key+= (r["family"],r["conflict"],r["checkpoint"])
        groups[key].append(r)
    keys=["mode","suite","api","model","arm","history","cache_phase"]
    if strata:
        keys+=["family","conflict","checkpoint"]
    return [dict(zip(keys,key),**summarize(g)) for key,g in sorted(groups.items())]

def identity(r):
    return (r["run_id"],r["api"],r["model"],r["case_id"],r["checkpoint"],r["repeat"])

def bootstrap_ci(per_case, num=2000, seed=20261222):
    if len(per_case)<2:
        return (None,None)
    rr=random.Random(seed)
    n=len(per_case)
    res=[sum(rr.choices(per_case,k=n))/n for _ in range(num)]
    return percentile(res,0.025),percentile(res,0.975)

def paired(rows):
    """Pair within same run/api/model/case/checkpoint/repeat; average by case first."""
    quality=[r for r in rows if r["suite"]=="quality"]
    index={(identity(r),r["arm"],r["history"]):r for r in quality}
    grouped=defaultdict(list)
    # Same requested OpenAI model, same task and settings, corresponding arms.
    # Claude has distinct model weights: no API-only causal estimate.
    for r in quality:
        if r["api"]=="responses":
            other_id=(r["run_id"],"chat",r["model"],r["case_id"],r["checkpoint"],r["repeat"])
            base=index.get((other_id,r["arm"],r["history"]))
            if base:
                grouped[(r["mode"],"responses_vs_chat",r["model"],"api",r["arm"],r["history"])].append((r,base))
    for r in quality:
        if r["arm"]!="baseline":
            base=index.get((identity(r),"baseline",r["history"]))
            if base:
                grouped[(r["mode"],r["api"],r["model"],"placement",r["arm"],r["history"])].append((r,base))
        if r["arm"]=="reference_tool":
            base=index.get((identity(r),"reference_tool_control",r["history"]))
            if base:
                grouped[(r["mode"],r["api"],r["model"],"tool_role",r["arm"],r["history"])].append((r,base))
        if r["history"]!="full":
            base=index.get((identity(r),r["arm"],"full"))
            if base:
                grouped[(r["mode"],r["api"],r["model"],"history",r["arm"],r["history"])].append((r,base))
    out=[]
    for key,pairs in sorted(grouped.items()):
        for metric in ("policy_compliant","fact_correct","evidence_correct","task_success","trajectory_total_tokens","trajectory_ms"):
            bycase=defaultdict(list)
            for r,b in pairs:
                if metric=="trajectory_total_tokens":
                    def f(x):
                        i,o=usage(x,"input_tokens",total=True),usage(x,"output_tokens",total=True)
                        return i+o if i is not None and o is not None else None
                elif metric=="trajectory_ms":
                    f=lambda x:latency(x,total=True)
                else:
                    f=lambda x:100*int(x["score"][metric])
                x,y=f(r),f(b)
                if x is not None and y is not None:
                    bycase[r["case_id"]].append(x-y)
            per_case=[mean(v) for v in bycase.values()]
            lo,hi=bootstrap_ci(per_case)
            out.append(dict(zip(("mode","api","model","comparison","arm","history"),key),
                        metric=metric, matched_pairs=sum(map(len,bycase.values())),
                        model_mismatch_pairs=sum(bool(r["result"].get("returned_model") and
                            b["result"].get("returned_model") and
                            r["result"]["returned_model"]!=b["result"]["returned_model"]) for r,b in pairs),
                        cases=len(per_case), delta=mean(per_case), ci95_low=lo,ci95_high=hi))
    return out

def cache_paired(rows):
    """Within cache group: mean subsequent minus first. Across variants:
    match case/checkpoint/repeat and compare those changes (difference-in-differences)."""
    groups=defaultdict(list)
    for r in rows:
        if r["suite"]=="cache":
            groups[(r["run_id"],r["cache_group"])].append(r)
    deltas=defaultdict(dict)
    for g in groups.values():
        first=next((r for r in g if r["iteration"]==0),None)
        later=[r for r in g if r["iteration"]>0]
        if first is None or not later:
            continue
        for name,fn in [("cache_read_tokens",lambda r:usage(r,"cache_read_tokens")),
                         ("input_tokens",lambda r:usage(r,"input_tokens")),
                         ("elapsed_ms",latency)]:
            a=fn(first); bs=vals(later,fn)
            if a is not None and bs:
                deltas[(first["mode"],first["api"],first["model"],name,identity(first))][first["arm"]]=mean(bs)-a
    groups2=defaultdict(lambda:defaultdict(list))
    for (mode,api,model,metric,ident),d in deltas.items():
        for arm,value in d.items():
            groups2[(mode,api,model,metric,arm)][ident[3]].append(value)
        if "stable_prefix" in d and "prefix_churn" in d:
            groups2[(mode,api,model,metric,"stable_minus_churn")][ident[3]].append(d["stable_prefix"]-d["prefix_churn"])
    out=[]
    for k,bycase in sorted(groups2.items()):
        cs=[mean(v) for v in bycase.values()]
        lo,hi=bootstrap_ci(cs)
        out.append(dict(zip(("mode","api","model","metric","comparison"),k),
                        groups=sum(map(len,bycase.values())),cases=len(cs),delta=mean(cs),ci95_low=lo,ci95_high=hi))
    return out

def write_csv(path, rows):
    if not rows:
        path.write_text("",encoding="utf-8")
        return
    with path.open("w",newline="",encoding="utf-8-sig") as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]))
        w.writeheader();w.writerows(rows)

def actual_attempts(rows):
    seen_parents=set()
    n=0
    for r in rows:
        n+=bool(r["result"].get("attempted"))
        p=r.get("preparation")
        if p and p.get("attempted"):
            pid=r.get("parent_call_id") or r.get("summary_call_id")
            if not pid or pid not in seen_parents:
                n+=1
                if pid: seen_parents.add(pid)
    return n

def format_num(v):
    return "—" if v is None else f"{v:.1f}" if isinstance(v,float) else str(v)

def markdown(rows, agg):
    modes=sorted({r["mode"] for r in rows})
    lines=["# Context benchmark report", "",
           f"Mode: {', '.join(modes)} | rows: {len(rows)} | recorded API attempts: {actual_attempts(rows)}",
           "", "**MOCK OUTPUT IS NOT EMPIRICAL MODEL EVIDENCE.**" if "mock" in modes else
           "Observed outcomes; no cross-provider causal claim.", "",
           "All quality percentages include invalid/error outcomes as failures. Cache fields absent from provider usage are unknown. "
           "Trajectory totals include summary/parent costs per hypothetical trajectory; shared summary and native parent calls are counted once in recorded API attempts above.",
           "", "| API | Model | Arm | History | Phase | N | Policy % | Fact % | Task % | Unsafe N | Input mean | Output mean | Total tokens mean | Cache read share % | p50 ms |",
           "|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for a in agg:
        cols=[a[k] for k in ("api","model","arm","history","cache_phase","n","policy_compliant_pct","fact_correct_pct",
                              "task_success_pct","unsafe_allow_n","trajectory_input_tokens_mean","trajectory_output_tokens_mean",
                              "trajectory_total_tokens_mean","answer_cache_read_share_pct","trajectory_p50_ms")]
        lines.append("| "+" | ".join(format_num(x) for x in cols)+" |")
    lines += ["","Paired CSVs contain case-cluster bootstrap intervals (exploratory; not multiple-comparison adjusted).",
              "Cache phases are first-observed/subsequent, not guaranteed hardware cold/warm.",
              "See strata.csv for breakdown by family, conflict, checkpoint; summaries.csv has missingness/denominators."]
    return "\n".join(lines)+"\n"

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("results",nargs="+")
    p.add_argument("--out",default="runs/report")
    a=p.parse_args()
    rows=[]
    for path in a.results:
        rows.extend(json.loads(l) for l in Path(path).read_text(encoding="utf-8").splitlines() if l.strip())
    if not rows:
        p.error("no rows")
    if len({r["mode"] for r in rows})>1:
        p.error("do not combine mock/live runs")
    # Different manifests may represent different settings: report each run separately.
    if len({r["run_id"] for r in rows})>1:
        p.error("generate one report per run; compare controlled runs externally")
    keys=[(identity(r),r["suite"],r["arm"],r["history"],r.get("iteration")) for r in rows]
    if len(set(keys))!=len(keys):
        p.error("duplicate results")
    dest=Path(a.out)
    dest.mkdir(parents=True,exist_ok=True)
    agg=aggregate(rows)
    write_csv(dest/"summaries.csv",agg)
    write_csv(dest/"strata.csv",aggregate(rows,True))
    write_csv(dest/"paired.csv",paired(rows))
    write_csv(dest/"cache_paired.csv",cache_paired(rows))
    (dest/"report.md").write_text(markdown(rows,agg),encoding="utf-8")
    print(f"Wrote {dest}/report.md and CSVs")

if __name__=="__main__":
    main()
