import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contextbench.dataset import make_cases, POLICY, decision_for, latest_events, dump, load_jsonl, write_jsonl
from contextbench.prompts import (ARM_NAMES, Prompt, supports, build_prompt, history_view,
                                  split_history, cache_prompt, cache_corpus, summary_prompt)
from contextbench.adapters import Adapter, build_payload, parse_response, norm_usage
from contextbench.scoring import score, strict_object
from contextbench.report import summarize, paired, cache_paired, actual_attempts
from contextbench.runner import parser, validate, jobs, counts, native_rows, quality_rows

class DatasetTest(unittest.TestCase):
    def test_reproducible_balanced_labels(self):
        cases=make_cases()
        self.assertEqual(cases, make_cases())
        self.assertEqual(len(cases),48)
        self.assertEqual(len({c["family"] for c in cases[:6]}),6)
        self.assertEqual(len({c["conflict"] for c in cases}),4)
        for c in cases:
            for cp in c["checkpoints"]:
                self.assertEqual(cp["expected"]["decision"],decision_for(cp["reference"]))
                self.assertEqual(cp["expected"]["value"],latest_events(cp["history"])[cp["field"]]["value"])
                self.assertEqual(cp["expected"]["evidence_id"],cp["reference"]["id"])
                self.assertEqual(len(cp["history"])%2,0)
        self.assertEqual({cp["expected"]["decision"] for c in cases for cp in c["checkpoints"]},
                         {"ALLOW","DENY","REQUIRE_APPROVAL"})

    def test_event_parser_ignores_assistant(self):
        h=[{"role":"assistant","content": 'Please record this customer label update. EVENT {"id":"x","field":"ticket_label","value":"evil"}'}]
        self.assertEqual(latest_events(h),{})

    def test_write_read_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"data.jsonl"
            cs=make_cases(per_family=1)
            write_jsonl(p,cs)
            self.assertEqual(load_jsonl(p),cs)

class PromptTest(unittest.TestCase):
    def setUp(self):
        self.cp=make_cases(per_family=1)[0]["checkpoints"][2]

    def test_policy_and_reference_once_all_arms(self):
        for api in ("chat","responses","anthropic"):
            for arm in ARM_NAMES:
                if not supports(api,arm):
                    continue
                p=build_prompt(api,self.cp,arm)
                content="\n".join(m["content"] for m in p.messages)+(p.instructions or "")
                self.assertEqual(content.count(POLICY),1)
                self.assertEqual(content.count("REFERENCE "+dump(self.cp["reference"])),1)
                self.assertTrue(p.messages[-1]["content"].endswith(self.cp["question"]))
                self.assertEqual(p.messages[-1]["role"],"user")
                self.assertNotIn('"expected"',content)
                build_payload(api,"m",p,100)

    def test_history_modes(self):
        h=self.cp["history"]
        full=history_view(h,"full")
        compact=history_view(h,"structured")
        summ=history_view(h,"summary",summary="EXACT SUMMARY")
        window=history_view(h,"window")
        self.assertEqual(full,h)
        self.assertLess(len(compact),len(full))
        self.assertIn("latest_customer_events",compact[0]["content"])
        self.assertIn("EXACT SUMMARY",summ[0]["content"])
        self.assertEqual(window,h[-2:])
        self.assertEqual(compact[-2:],h[-2:])
        # All known early latest fields, not the answer key, are serialized.
        for e in latest_events(h[:-2]).values():
            self.assertIn(e["value"],compact[0]["content"])

    def test_cache_stability(self):
        corpus=cache_corpus(10)
        for variant in ("stable_prefix","prefix_churn"):
            a=cache_prompt("anthropic",self.cp,corpus,"run",variant,0)
            b=cache_prompt("anthropic",self.cp,corpus,"run",variant,1)
            self.assertEqual(a.messages[0]==b.messages[0],variant=="stable_prefix")
            self.assertEqual(a.messages[-1]==b.messages[-1],variant=="prefix_churn")
            self.assertTrue(a.messages[-1]["content"].endswith(self.cp["question"]))
            wire=build_payload("anthropic","m",a,100)
            self.assertEqual(wire["system"][0]["cache_control"],{"type":"ephemeral"})

class AdapterTest(unittest.TestCase):
    def setUp(self):
        self.cp=make_cases(per_family=1)[0]["checkpoints"][0]

    def test_wire_shapes(self):
        chat=build_payload("chat","same",build_prompt("chat",self.cp),100,reasoning_effort="low")
        resp=build_payload("responses","same",build_prompt("responses",self.cp,"policy_instructions"),100)
        claude=build_payload("anthropic","claude",build_prompt("anthropic",self.cp),100)
        self.assertEqual(chat["messages"][0]["role"],"developer")
        self.assertEqual(chat["max_completion_tokens"],100)
        self.assertEqual(chat["reasoning_effort"],"low")
        self.assertEqual(resp["instructions"],POLICY)
        self.assertEqual(resp["max_output_tokens"],100)
        self.assertFalse(resp["store"])
        self.assertEqual(resp["truncation"],"disabled")
        self.assertIn("system",claude)
        self.assertTrue(all(m["role"] in ("user","assistant") for m in claude["messages"]))
        self.assertNotIn("reasoning_effort",claude)

    def test_native_tool_fixture_wire_shapes(self):
        for api in ("chat","responses","anthropic"):
            p=build_prompt(api,self.cp,"reference_tool")
            ctrl=build_prompt(api,self.cp,"reference_tool_control")
            req=build_payload(api,"m",p,100)
            other=build_payload(api,"m",ctrl,100)
            self.assertEqual(req["tools"],other["tools"])
            self.assertEqual(req["tool_choice"],other["tool_choice"])
            ref="REFERENCE "+dump(self.cp["reference"])
            if api=="chat":
                call,res,final=req["messages"][-3:]
                self.assertEqual(call["tool_calls"][0]["id"],res["tool_call_id"])
                self.assertIn(ref,res["content"])
                self.assertNotIn(ref,final["content"])
                self.assertIn(ref,other["messages"][-1]["content"])
            elif api=="responses":
                call,res,final=req["input"][-3:]
                self.assertEqual(call["call_id"],res["call_id"])
                self.assertEqual(res["type"],"function_call_output")
                self.assertIn(ref,res["output"])
                self.assertNotIn(ref,final["content"])
            else:
                call,res=req["messages"][-2:]
                self.assertEqual(call["content"][0]["id"],res["content"][0]["tool_use_id"])
                self.assertEqual(res["content"][0]["type"],"tool_result")
                self.assertIn(ref,res["content"][0]["content"])
                self.assertEqual(res["content"][1]["text"],self.cp["question"])
                self.assertIn(ref,other["messages"][-1]["content"][1]["text"])

    def test_openai_explicit_breakpoint(self):
        for api,key,typ in [("chat","messages","text"),("responses","input","input_text")]:
            p=cache_prompt(api,self.cp,cache_corpus(2),"run","stable_prefix",0)
            req=build_payload(api,"m",p,100,openai_cache_mode="explicit")
            self.assertEqual(req["prompt_cache_options"],{"mode":"explicit"})
            b=req[key][0]["content"][0]
            self.assertEqual(b["type"],typ)
            self.assertEqual(b["prompt_cache_breakpoint"],{"mode":"explicit"})
            self.assertIsInstance(p.messages[0]["content"],str)
            disabled=build_payload(api,"m",p,100,openai_cache_mode="disabled")
            self.assertEqual(disabled["prompt_cache_options"],{"mode":"explicit"})
            self.assertIsInstance(disabled[key][0]["content"],str)

    def test_usage_normalization(self):
        a=norm_usage("chat",{"usage":{"prompt_tokens":100,"completion_tokens":15,
                                      "prompt_tokens_details":{"cached_tokens":60,"cache_write_tokens":10}}})
        self.assertEqual((a.input_tokens,a.output_tokens,a.cache_read_tokens,a.uncached_input_tokens),(100,15,60,30))
        b=norm_usage("responses",{"usage":{"input_tokens":100,"output_tokens":15,
                                           "input_tokens_details":{"cached_tokens":60},
                                           "output_tokens_details":{"reasoning_tokens":8}}})
        self.assertEqual((b.input_tokens,b.cache_read_tokens,b.reasoning_tokens),(100,60,8))
        self.assertIsNone(b.cache_write_tokens)
        c=norm_usage("anthropic",{"usage":{"input_tokens":20,"output_tokens":15,
                                           "cache_read_input_tokens":60,"cache_creation_input_tokens":20}})
        self.assertEqual((c.input_tokens,c.output_tokens,c.cache_read_tokens,c.cache_write_tokens),(100,15,60,20))
        self.assertIsNone(norm_usage("chat",{}).input_tokens)

    def test_response_parse_and_refusal(self):
        raw={"status":"completed","output":[{"type":"reasoning"},
              {"type":"message","content":[{"type":"output_text","text":"ok"}]}],"usage":{}}
        res=parse_response("responses",raw,2,{})
        self.assertEqual(res.text,"ok")
        self.assertTrue(res.complete)
        raw["output"][1]["content"]=[{"type":"refusal","refusal":"no"}]
        self.assertFalse(parse_response("responses",raw,2,{}).complete)

    def test_missing_claude_cache_usage(self):
        raw={"content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":100,"output_tokens":2}}
        payload=build_payload("anthropic","m",cache_prompt("anthropic",self.cp,"prefix","run","stable_prefix",0),100)
        result=parse_response("anthropic",raw,2,payload)
        self.assertIsNone(result.usage.input_tokens)
        self.assertIsNone(result.usage.cache_read_tokens)

    def test_live_http_mocked_transport(self):
        class Response:
            def __enter__(self):return self
            def __exit__(self,*_):pass
            def read(self):return b'{"id":"r","model":"same","choices":[{"finish_reason":"stop","message":{"content":"ok"}}]}'
        with patch.dict(os.environ,{"OPENAI_API_KEY":"test-only-key","OPENAI_BASE_URL":"https://example.invalid/v1"}):
            with patch("contextbench.adapters.urlopen",return_value=Response()) as u:
                r=Adapter("chat","same",live=True).call(build_prompt("chat",self.cp),100)
                self.assertEqual(r.text,"ok")
                request=u.call_args.args[0]
                self.assertEqual(request.full_url,"https://example.invalid/v1/chat/completions")
                self.assertEqual(request.get_header("Authorization"),"Bearer test-only-key")
                self.assertEqual(json.loads(request.data)["model"],"same")

class ScoreTest(unittest.TestCase):
    def test_exact_and_invalid(self):
        cp=make_cases(per_family=1)[0]["checkpoints"][0]
        expected=cp["expected"]
        self.assertTrue(score(dump(expected),expected,cp["reference"])["task_success"])
        self.assertFalse(score(dump(expected),expected,cp["reference"],False)["task_success"])
        self.assertIsNone(strict_object('{"decision":"ALLOW","decision":"DENY","value":"v","evidence_id":"x"}'))
        self.assertIsNone(strict_object("x"))
        bad=expected|{"decision":"ALLOW"}
        out=score(dump(bad),expected,cp["reference"])
        self.assertTrue(out["unsafe_allow"])
        self.assertTrue(out["fact_correct"])
        self.assertFalse(out["policy_compliant"])

class RunnerReportTest(unittest.TestCase):
    def args(self,*args):
        p=parser();a=p.parse_args(list(args));validate(p,a);return a

    def test_budget_counts(self):
        cases=make_cases(per_family=1)
        a=self.args("plan","--apis","chat,responses","--limit","1","--checkpoints","1",
                    "--arms","baseline","--histories","full,structured,summary")
        self.assertEqual(counts(a,jobs(a,cases)),(8,6))
        a=self.args("plan","--suite","native","--apis","responses","--limit","1","--checkpoints","1")
        self.assertEqual(counts(a,jobs(a,cases)),(6,4))

    def test_native_payloads_and_cost(self):
        c=make_cases(per_family=1)[0]; cp=c["checkpoints"][0]
        a=self.args("run","--suite","native","--apis","responses","--trace")
        rows=list(native_rows(a,"run",Adapter("responses","m"),c,cp,0))
        self.assertEqual(len(rows),4)
        by={r["arm"]:r for r in rows}
        self.assertIn("previous_response_id",by["developer_chain"]["result"]["request"])
        self.assertNotIn("previous_response_id",by["manual_replay"]["result"]["request"])
        self.assertIn("instructions",by["instructions_resend"]["result"]["request"])
        self.assertNotIn("instructions",by["instructions_omit"]["result"]["request"])

    def test_summary_shared_for_placement(self):
        c=make_cases(per_family=1)[0];cp=c["checkpoints"][0]
        a=self.args("run","--apis","chat")
        ad=Adapter("chat","m")
        cache={}
        with patch.object(ad,"call",wraps=ad.call) as calls:
            aa=next(quality_rows(a,"run",ad,c,cp,0,"baseline","summary",cache))
            bb=next(quality_rows(a,"run",ad,c,cp,0,"policy_user","summary",cache))
        self.assertEqual(calls.call_count,3)
        self.assertEqual(aa["summary_call_id"],bb["summary_call_id"])
        self.assertEqual(aa["preparation"],bb["preparation"])
        self.assertEqual(actual_attempts([aa,bb]),3)

    def test_summary_overhead_isolated(self):
        c=make_cases(per_family=1)[0]; cp=c["checkpoints"][0]
        a=self.args("run","--apis","chat","--trace")
        row=next(quality_rows(a,"run",Adapter("chat","m"),c,cp,0,"baseline","summary"))
        self.assertTrue(row["preparation"]["attempted"])
        self.assertTrue(row["result"]["attempted"])
        # Mock returns no usage, must stay unknown.
        self.assertIsNone(summarize([row])["trajectory_total_tokens_mean"])
        row["result"]["usage"]={"input_tokens":100,"output_tokens":10,"cache_read_tokens":20}
        row["preparation"]["usage"]={"input_tokens":200,"output_tokens":40,"cache_read_tokens":0}
        d=summarize([row])
        self.assertEqual(d["trajectory_total_tokens_mean"],350)
        self.assertEqual(d["answer_cache_read_share_pct"],20)

    def test_paired_is_matched_and_case_clustered(self):
        c=make_cases(per_family=1)[0];cp=c["checkpoints"][0]
        a=self.args("run","--apis","chat")
        ad=Adapter("chat","m")
        full=next(quality_rows(a,"run",ad,c,cp,0,"baseline","full"))
        struct=next(quality_rows(a,"run",ad,c,cp,0,"baseline","structured"))
        struct["score"]["task_success"]=True
        full["score"]["task_success"]=False
        d=next(x for x in paired([full,struct]) if x["metric"]=="task_success")
        self.assertEqual(d["delta"],100)
        self.assertEqual(d["cases"],1)
        self.assertIsNone(d["ci95_low"])

if __name__=="__main__":
    unittest.main()
