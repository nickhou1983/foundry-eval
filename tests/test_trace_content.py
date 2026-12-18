import json
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from scripts.auto_evaluate import (
    AutomationError,
    DATASET_EVALUATOR_SPECS,
    RateLimitedEvalError,
    UnscorableError,
    all_policies,
    authorized,
    child_agent_name,
    configuration,
    database,
    dataset_evaluation_payload,
    digest,
    enqueue,
    forward_remote_hook,
    main_agent_name,
    refresh_policies,
    resolve,
    result_verdict,
    save,
    worker,
)
from scripts.collector import resolve_connection_string
from scripts.evaluate import ROOT
from scripts.external_agent import ThreadingHTTPServer, flatten, make_handler, sanitize_otlp
from scripts.trace_content import ContentPolicy, completeness, invocation_sample, read_policy


def _attr(key, value):
    return {"key": key, "value": {"stringValue": value}}


def _json_attr(key, value):
    return _attr(key, json.dumps(value, ensure_ascii=False))


class InvocationSampleSchemaTests(unittest.TestCase):
    def setUp(self):
        self.policy = ContentPolicy("你是单元测试专用 Agent。", "unit-test-generator.agent.md", "0" * 64)

    def _build_entries(self, *, tool_definitions, tool_call_arguments):
        payload = {
            "resourceSpans": [
                {
                    "resource": {"attributes": [_attr("service.name", "copilot-cli")]},
                    "scopeSpans": [
                        {
                            "scope": {"name": "github.copilot"},
                            "spans": [
                                {
                                    "traceId": "3ddf3d16acd619bf803f2f6a3ff25c79",
                                    "spanId": "49d96cae1c738bda",
                                    "startTimeUnixNano": "100",
                                    "endTimeUnixNano": "500",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "invoke_agent"),
                                        _attr("gen_ai.agent.name", "unit-test-generator"),
                                        _attr("gen_ai.conversation.id", "conv-test-1"),
                                        _json_attr(
                                            "gen_ai.input.messages",
                                            [
                                                {"role": "system", "parts": [{"type": "text", "content": self.policy.text}]},
                                                {"role": "user", "parts": [{"type": "text", "content": "@vrptw.py 生成单元测试"}]},
                                            ],
                                        ),
                                        _json_attr(
                                            "gen_ai.output.messages",
                                            [{"role": "assistant", "parts": [{"type": "text", "content": "已完成单元测试验证。"}]}],
                                        ),
                                    ],
                                },
                                {
                                    "traceId": "3ddf3d16acd619bf803f2f6a3ff25c79",
                                    "spanId": "1111111111111111",
                                    "parentSpanId": "49d96cae1c738bda",
                                    "startTimeUnixNano": "150",
                                    "endTimeUnixNano": "250",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "chat"),
                                        _json_attr("gen_ai.tool.definitions", tool_definitions),
                                        _json_attr(
                                            "gen_ai.output.messages",
                                            [
                                                {
                                                    "role": "assistant",
                                                    "parts": [
                                                        {"type": "text", "content": "先查看源码"},
                                                        {
                                                            "type": "tool_call",
                                                            "id": "call_1",
                                                            "name": "view",
                                                            "arguments": tool_call_arguments,
                                                        },
                                                    ],
                                                }
                                            ],
                                        ),
                                    ],
                                },
                                {
                                    "traceId": "3ddf3d16acd619bf803f2f6a3ff25c79",
                                    "spanId": "2222222222222222",
                                    "parentSpanId": "49d96cae1c738bda",
                                    "startTimeUnixNano": "260",
                                    "endTimeUnixNano": "350",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "execute_tool"),
                                        _attr("gen_ai.tool.name", "view"),
                                        _attr("gen_ai.tool.call.id", "call_1"),
                                        _json_attr("gen_ai.tool.call.arguments", tool_call_arguments),
                                        _json_attr("gen_ai.tool.call.result", "def solve_vrptw(): ..."),
                                    ],
                                },
                                {
                                    "traceId": "3ddf3d16acd619bf803f2f6a3ff25c79",
                                    "spanId": "3333333333333333",
                                    "parentSpanId": "49d96cae1c738bda",
                                    "startTimeUnixNano": "360",
                                    "endTimeUnixNano": "450",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "chat"),
                                        _json_attr("gen_ai.tool.definitions", tool_definitions),
                                        _json_attr(
                                            "gen_ai.input.messages",
                                            [
                                                {
                                                    "role": "tool",
                                                    "parts": [
                                                        {
                                                            "type": "tool_call_response",
                                                            "id": "call_1",
                                                            "response": "def solve_vrptw(): ...",
                                                        }
                                                    ],
                                                }
                                            ],
                                        ),
                                        _json_attr(
                                            "gen_ai.output.messages",
                                            [{"role": "assistant", "parts": [{"type": "text", "content": "已完成单元测试验证。"}]}],
                                        ),
                                    ],
                                },
                            ],
                        }
                    ],
                }
            ]
        }
        return list(flatten(payload))

    def test_flattens_tool_definitions_and_tool_calls_for_foundry_validator(self):
        entries = self._build_entries(
            tool_definitions=[
                {
                    "type": "function",
                    "name": "view",
                    "description": "Read file",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
                {
                    "type": "function",
                    "name": "list_bash",
                },
            ],
            tool_call_arguments={"path": "vrptw.py"},
        )
        sample = invocation_sample(entries, "49d96cae1c738bda", self.policy)

        self.assertEqual(
            sample["tool_definitions"],
            [
                {
                    "name": "view",
                    "description": "Read file",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
                {
                    "name": "list_bash",
                    "parameters": {"type": "object", "properties": {}},
                },
            ],
        )
        for item in sample["tool_definitions"]:
            self.assertNotIn("function", item)
            self.assertIsInstance(item["name"], str)
            self.assertIsInstance(item["parameters"], dict)

        first_assistant = sample["response"][0]
        self.assertEqual(first_assistant["role"], "assistant")
        self.assertEqual(
            first_assistant["content"],
            [
                {"type": "text", "text": "先查看源码"},
                {
                    "type": "tool_call",
                    "tool_call_id": "call_1",
                    "name": "view",
                    "arguments": {"path": "vrptw.py"},
                },
            ],
        )

    def test_normalizes_json_string_tool_call_arguments_to_dict(self):
        entries = self._build_entries(
            tool_definitions=[{"type": "function", "name": "view", "parameters": {"type": "object"}}],
            tool_call_arguments='{"path": "vrptw.py"}',
        )
        sample = invocation_sample(entries, "49d96cae1c738bda", self.policy)
        tool_call_part = sample["response"][0]["content"][1]
        self.assertEqual(tool_call_part["tool_call_id"], "call_1")
        self.assertEqual(tool_call_part["arguments"], {"path": "vrptw.py"})


class DatasetEvaluatorSuiteTests(unittest.TestCase):
    def test_dataset_payload_registers_all_nine_zero_change_agentic_evaluators(self):
        payload = dataset_evaluation_payload("suite", "gpt-5-mini-eval")
        criteria = payload["testing_criteria"]
        self.assertEqual(len(criteria), 9)
        self.assertEqual(
            [item["evaluator_name"] for item in criteria],
            [
                "builtin.task_adherence",
                "builtin.task_completion",
                "builtin.intent_resolution",
                "builtin.tool_use_quality",
                "builtin.tool_call_accuracy",
                "builtin.tool_selection",
                "builtin.tool_input_accuracy",
                "builtin.tool_call_success",
                "builtin.tool_output_utilization",
            ],
        )
        by_name = {item["name"]: item for item in criteria}
        self.assertEqual(
            by_name["tool_call_success"]["data_mapping"],
            {
                "response": "{{item.response}}",
                "tool_definitions": "{{item.tool_definitions}}",
            },
        )
        for name, _, _ in DATASET_EVALUATOR_SPECS:
            if name == "tool_call_success":
                continue
            self.assertEqual(
                by_name[name]["data_mapping"],
                {
                    "query": "{{item.query}}",
                    "response": "{{item.response}}",
                    "tool_definitions": "{{item.tool_definitions}}",
                },
            )

    def _report_with_results(self, results, errored=0):
        return {
            "run": {"status": "completed", "result_counts": {"errored": errored}},
            "items": [
                {
                    "datasource_item": {
                        "item": {
                            "trace_id": "3ddf3d16acd619bf803f2f6a3ff25c79",
                            "span_id": "49d96cae1c738bda",
                        }
                    },
                    "results": results,
                }
            ],
        }

    def test_result_verdict_requires_all_applicable_evaluators_to_pass(self):
        task = {
            "trace_id": "3ddf3d16acd619bf803f2f6a3ff25c79",
            "span_id": "49d96cae1c738bda",
            "route": "main",
        }
        all_passed = [
            {"name": name, "passed": True, "status": "pass"}
            for name, _, _ in DATASET_EVALUATOR_SPECS
        ]
        self.assertEqual(result_verdict(self._report_with_results(all_passed), task, 1, mode="jsonl_dual_track"), "passed")

        one_tool_failed = [
            {"name": name, "passed": (name != "tool_input_accuracy"), "status": "pass" if name != "tool_input_accuracy" else "fail"}
            for name, _, _ in DATASET_EVALUATOR_SPECS
        ]
        self.assertEqual(
            result_verdict(self._report_with_results(one_tool_failed), task, 1, mode="jsonl_dual_track"),
            "not_passed",
        )

    def test_result_verdict_allows_skipped_tool_evaluators_when_core_evaluators_pass(self):
        task = {
            "trace_id": "3ddf3d16acd619bf803f2f6a3ff25c79",
            "span_id": "49d96cae1c738bda",
            "route": "main",
        }
        no_tool_turn = [
            {
                "name": name,
                "passed": True if name in ("task_adherence", "task_completion", "intent_resolution") else None,
                "status": "pass" if name in ("task_adherence", "task_completion", "intent_resolution") else "skipped",
            }
            for name, _, _ in DATASET_EVALUATOR_SPECS
        ]
        self.assertEqual(
            result_verdict(self._report_with_results(no_tool_turn), task, 1, mode="jsonl_dual_track"),
            "passed",
        )

        missing_core = [item for item in no_tool_turn if item["name"] != "intent_resolution"]
        with self.assertRaises(UnscorableError):
            result_verdict(self._report_with_results(missing_core), task, 1, mode="jsonl_dual_track")

    def test_result_verdict_handles_composite_tool_use_quality_submetrics(self):
        task = {
            "trace_id": "3ddf3d16acd619bf803f2f6a3ff25c79",
            "span_id": "49d96cae1c738bda",
            "route": "main",
        }
        results = []
        for name, _, _ in DATASET_EVALUATOR_SPECS:
            results.append({"name": name, "metric": name, "passed": True, "status": "completed"})
            if name == "tool_use_quality":
                for sub_metric in (
                    "tool_call_accuracy",
                    "tool_call_success",
                    "tool_input_accuracy",
                    "tool_output_utilization",
                    "tool_selection",
                ):
                    results.append(
                        {"name": "tool_use_quality", "metric": sub_metric, "passed": True, "status": "completed"}
                    )
        self.assertEqual(result_verdict(self._report_with_results(results), task, 1, mode="jsonl_dual_track"), "passed")

        results[3]["passed"] = False  # primary tool_use_quality failed
        self.assertEqual(
            result_verdict(self._report_with_results(results), task, 1, mode="jsonl_dual_track"),
            "not_passed",
        )


class MultiAgentWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.spec_policy = read_policy(ROOT / ".github/agents/spec-planner.agent.md")
        self.impl_policy = read_policy(ROOT / ".github/agents/code-implementer.agent.md")

    def _multi_agent_otlp_payload(self):
        trace_id = "aa" * 16
        return {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            _attr("service.name", "copilot-cli"),
                            _attr("service.namespace", "nickhou1983.foundry-eval"),
                        ]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "github.copilot"},
                            "spans": [
                                {
                                    "traceId": trace_id,
                                    "spanId": "1111111111111111",
                                    "name": "invoke_agent spec-planner",
                                    "kind": 1,
                                    "startTimeUnixNano": "100",
                                    "endTimeUnixNano": "900",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "invoke_agent"),
                                        _attr("gen_ai.agent.name", "spec-planner"),
                                        _attr("gen_ai.conversation.id", "conv-multi-1"),
                                        _json_attr(
                                            "gen_ai.input.messages",
                                            [{"role": "user", "parts": [{"type": "text", "content": "为 vrptw 新增总载重校验函数并自测"}]}],
                                        ),
                                        _json_attr(
                                            "gen_ai.output.messages",
                                            [{"role": "assistant", "parts": [{"type": "text", "content": "验收准出结论：PASS"}]}],
                                        ),
                                    ],
                                    "status": {"code": 0},
                                },
                                {
                                    "traceId": trace_id,
                                    "spanId": "1111111111111112",
                                    "parentSpanId": "1111111111111111",
                                    "name": "chat",
                                    "kind": 3,
                                    "startTimeUnixNano": "150",
                                    "endTimeUnixNano": "250",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "chat"),
                                        _json_attr(
                                            "gen_ai.input.messages",
                                            [
                                                {
                                                    "role": "system",
                                                    "parts": [{"type": "text", "content": "INTERNAL WRAPPER\n" + self.spec_policy.text}],
                                                },
                                                {"role": "user", "parts": [{"type": "text", "content": "为 vrptw 新增总载重校验函数并自测"}]},
                                            ],
                                        ),
                                        _json_attr(
                                            "gen_ai.output.messages",
                                            [
                                                {
                                                    "role": "assistant",
                                                    "parts": [
                                                        {
                                                            "type": "tool_call",
                                                            "id": "call_delegate_1",
                                                            "name": "task",
                                                            "arguments": {
                                                                "agent_type": "code-implementer",
                                                                "name": "code-implementer",
                                                                "prompt": "实现 total_demand 校验并运行 unittest",
                                                            },
                                                        }
                                                    ],
                                                }
                                            ],
                                        ),
                                        _json_attr(
                                            "gen_ai.tool.definitions",
                                            [
                                                {
                                                    "type": "function",
                                                    "name": "task",
                                                    "description": "Delegate to sub-agent",
                                                    "parameters": {"type": "object", "properties": {"prompt": {"type": "string"}}},
                                                }
                                            ],
                                        ),
                                    ],
                                    "status": {"code": 0},
                                },
                                {
                                    "traceId": trace_id,
                                    "spanId": "1111111111111113",
                                    "parentSpanId": "1111111111111111",
                                    "name": "execute_tool task",
                                    "kind": 1,
                                    "startTimeUnixNano": "260",
                                    "endTimeUnixNano": "750",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "execute_tool"),
                                        _attr("gen_ai.tool.name", "task"),
                                        _attr("gen_ai.tool.call.id", "call_delegate_1"),
                                        _json_attr(
                                            "gen_ai.tool.call.arguments",
                                            {
                                                "agent_type": "code-implementer",
                                                "name": "code-implementer",
                                                "prompt": "实现 total_demand 校验并运行 unittest",
                                            },
                                        ),
                                        _json_attr("gen_ai.tool.call.result", {"content": "已完成实现，Ran 4 tests OK"}),
                                    ],
                                    "status": {"code": 0},
                                },
                                {
                                    "traceId": trace_id,
                                    "spanId": "2222222222222221",
                                    "parentSpanId": "1111111111111113",
                                    "name": "invoke_agent code-implementer",
                                    "kind": 1,
                                    "startTimeUnixNano": "270",
                                    "endTimeUnixNano": "740",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "invoke_agent"),
                                        _attr("gen_ai.agent.name", "code-implementer"),
                                        _attr("gen_ai.conversation.id", "conv-child-1"),
                                        _json_attr(
                                            "gen_ai.input.messages",
                                            [{"role": "user", "parts": [{"type": "text", "content": "实现 total_demand 校验并运行 unittest"}]}],
                                        ),
                                        _json_attr(
                                            "gen_ai.output.messages",
                                            [{"role": "assistant", "parts": [{"type": "text", "content": "已完成实现，Ran 4 tests OK"}]}],
                                        ),
                                    ],
                                    "status": {"code": 0},
                                },
                                {
                                    "traceId": trace_id,
                                    "spanId": "2222222222222222",
                                    "parentSpanId": "2222222222222221",
                                    "name": "chat",
                                    "kind": 3,
                                    "startTimeUnixNano": "280",
                                    "endTimeUnixNano": "400",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "chat"),
                                        _json_attr(
                                            "gen_ai.input.messages",
                                            [
                                                {
                                                    "role": "system",
                                                    "parts": [{"type": "text", "content": "SUBAGENT WRAPPER\n" + self.impl_policy.text}],
                                                },
                                                {"role": "user", "parts": [{"type": "text", "content": "实现 total_demand 校验并运行 unittest"}]},
                                            ],
                                        ),
                                        _json_attr(
                                            "gen_ai.output.messages",
                                            [
                                                {
                                                    "role": "assistant",
                                                    "parts": [
                                                        {
                                                            "type": "tool_call",
                                                            "id": "call_bash_test",
                                                            "name": "bash",
                                                            "arguments": {"command": ".venv/bin/python -m unittest -v"},
                                                        }
                                                    ],
                                                }
                                            ],
                                        ),
                                        _json_attr(
                                            "gen_ai.tool.definitions",
                                            [
                                                {
                                                    "type": "function",
                                                    "name": "bash",
                                                    "description": "Run test command",
                                                    "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
                                                }
                                            ],
                                        ),
                                    ],
                                    "status": {"code": 0},
                                },
                                {
                                    "traceId": trace_id,
                                    "spanId": "2222222222222223",
                                    "parentSpanId": "2222222222222221",
                                    "name": "execute_tool bash",
                                    "kind": 1,
                                    "startTimeUnixNano": "410",
                                    "endTimeUnixNano": "700",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "execute_tool"),
                                        _attr("gen_ai.tool.name", "bash"),
                                        _attr("gen_ai.tool.call.id", "call_bash_test"),
                                        _json_attr("gen_ai.tool.call.arguments", {"command": ".venv/bin/python -m unittest -v"}),
                                        _json_attr("gen_ai.tool.call.result", {"content": "Ran 4 tests in 0.01s\n\nOK"}),
                                    ],
                                    "status": {"code": 0},
                                },
                            ],
                        }
                    ],
                }
            ]
        }

    def test_multi_agent_policies_retain_distinct_excerpts_and_isolate_samples(self):
        self.assertNotEqual(self.spec_policy.sha256, self.impl_policy.sha256)
        sanitized = sanitize_otlp(self._multi_agent_otlp_payload(), (self.spec_policy, self.impl_policy))
        entries = list(flatten(sanitized))

        # Main span passes only against spec-planner policy and excludes child bash calls.
        self.assertTrue(completeness(entries, self.spec_policy, "1111111111111111")["complete"])
        self.assertFalse(completeness(entries, self.impl_policy, "1111111111111111")["complete"])
        main_sample = invocation_sample(entries, "1111111111111111", self.spec_policy)
        self.assertEqual([t["name"] for t in main_sample["tool_definitions"]], ["task"])
        self.assertEqual(main_sample["query"][0]["content"][0]["text"], self.spec_policy.text)

        # Child span passes only against code-implementer policy and isolates child bash calls.
        self.assertTrue(completeness(entries, self.impl_policy, "2222222222222221")["complete"])
        self.assertFalse(completeness(entries, self.spec_policy, "2222222222222221")["complete"])
        child_sample = invocation_sample(entries, "2222222222222221", self.impl_policy)
        self.assertEqual([t["name"] for t in child_sample["tool_definitions"]], ["bash"])
        self.assertEqual(child_sample["query"][0]["content"][0]["text"], self.impl_policy.text)

    def test_enqueue_and_resolve_route_spec_planner_and_code_implementer(self):
        sanitized = sanitize_otlp(self._multi_agent_otlp_payload(), (self.spec_policy, self.impl_policy))
        entries = list(flatten(sanitized))
        trace_id = "aa" * 16

        self.assertEqual(
            resolve(
                {"event": "agentStop", "payload": {"traceparent": f"00-{trace_id}-1111111111111111-01"}},
                entries,
                main_agent="spec-planner",
                child_agent="code-implementer",
            ),
            {"trace_id": trace_id, "span_id": "1111111111111111", "route": "main"},
        )
        self.assertEqual(
            resolve(
                {"event": "subagentStop", "payload": {"traceparent": f"00-{trace_id}-2222222222222223-01"}},
                entries,
                main_agent="spec-planner",
                child_agent="code-implementer",
            ),
            {"trace_id": trace_id, "span_id": "2222222222222221", "route": "child"},
        )

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "auto-eval"
            session_id = "66d16755-f1c3-4059-820a-a178bcccd2da"
            cfg = {
                "endpoint": "https://example.services.ai.azure.com/api/projects/demo",
                "model": "gpt-5-mini-eval",
                "application_insights_resource_id": "/subscriptions/0/resourceGroups/rg/providers/Microsoft.Insights/components/ai",
                "main_agent_name": "spec-planner",
                "child_agent_name": "code-implementer",
                "main_eval_id": "eval_main",
                "child_eval_id": "eval_child",
                "policy_file": str((ROOT / ".github/agents/spec-planner.agent.md").resolve()),
                "policy_sha256": self.spec_policy.sha256,
                "child_policy_file": str((ROOT / ".github/agents/code-implementer.agent.md").resolve()),
                "child_policy_sha256": self.impl_policy.sha256,
                "sessions": [session_id],
                "allow_content": True,
                "allow_upload_content": True,
                "allow_evaluate": True,
                "evaluation_mode": "jsonl_dual_track",
            }
            cfg["version"] = digest(cfg)
            save(state / "config.json", cfg)
            self.assertEqual(main_agent_name(cfg), "spec-planner")
            self.assertEqual(child_agent_name(cfg), "code-implementer")
            self.assertEqual(len(all_policies(cfg)), 2)

            # Even if caller picked a custom subagent label in agentName while agentType is code-implementer, it queues!
            enqueue(
                state,
                "subagentStop",
                {
                    "sessionId": session_id,
                    "timestamp": 1001,
                    "agentType": "code-implementer",
                    "agentName": "vrptw-worker",
                    "stopReason": "end_turn",
                },
                f"00-{trace_id}-2222222222222221-01",
            )
            # Non-target subagent (explore) is immediately marked ignored.
            enqueue(
                state,
                "subagentStop",
                {
                    "sessionId": session_id,
                    "timestamp": 1002,
                    "agentType": "explore",
                    "agentName": "explore",
                    "stopReason": "end_turn",
                },
                f"00-{trace_id}-2222222222222221-01",
            )
            with database(state) as conn:
                rows = [dict(r) for r in conn.execute("SELECT status, reason FROM tasks ORDER BY created")]
            self.assertEqual(
                rows,
                [
                    {"status": "waiting_trace", "reason": None},
                    {"status": "ignored", "reason": "non_target_agent"},
                ],
            )

    def test_native_cli_nested_subagent_freeform_patch_and_main_root_subagent_hook(self):
        trace_id = "52af4811a271a52d4b25b3e47dbff04e"
        patch_text = "*** Begin Patch\n*** Update File: vrptw.py\n@@\n+def summarize():\n+    return {}\n*** End Patch"
        payload = {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            _attr("service.name", "copilot-cli"),
                            _attr("service.namespace", "nickhou1983.foundry-eval"),
                        ]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "github.copilot"},
                            "spans": [
                                {
                                    "traceId": trace_id,
                                    "spanId": "23122eb80507bb1e",
                                    "name": "invoke_agent spec-planner",
                                    "kind": 1,
                                    "startTimeUnixNano": "1796874475516000000",
                                    "endTimeUnixNano": "1796874580595000000",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "invoke_agent"),
                                        _attr("gen_ai.agent.name", "spec-planner"),
                                        _attr("gen_ai.conversation.id", "66d16755-f1c3-4059-820a-a178bcccd2da"),
                                        _json_attr(
                                            "gen_ai.input.messages",
                                            [
                                                {"role": "system", "parts": [{"type": "text", "content": "WRAP\n" + self.spec_policy.text}]},
                                                {"role": "user", "parts": [{"type": "text", "content": "实现 vrptw 汇总函数"}]},
                                            ],
                                        ),
                                        _json_attr(
                                            "gen_ai.output.messages",
                                            [{"role": "assistant", "parts": [{"type": "text", "content": "验收准出结论：PASS"}]}],
                                        ),
                                    ],
                                    "status": {"code": 0},
                                },
                                {
                                    "traceId": trace_id,
                                    "spanId": "95f86117a5e8f868",
                                    "parentSpanId": "23122eb80507bb1e",
                                    "name": "chat",
                                    "kind": 3,
                                    "startTimeUnixNano": "1796874500000000000",
                                    "endTimeUnixNano": "1796874515000000000",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "chat"),
                                        _json_attr(
                                            "gen_ai.output.messages",
                                            [
                                                {
                                                    "role": "assistant",
                                                    "parts": [
                                                        {
                                                            "type": "tool_call",
                                                            "id": "call_task_native",
                                                            "name": "task",
                                                            "arguments": {
                                                                "agent_type": "code-implementer",
                                                                "name": "code-implementer",
                                                                "prompt": "在 vrptw.py 实现 summarize 并跑单测",
                                                            },
                                                        }
                                                    ],
                                                }
                                            ],
                                        ),
                                        _json_attr(
                                            "gen_ai.tool.definitions",
                                            [{"type": "function", "name": "task", "description": "Delegate"}],
                                        ),
                                    ],
                                    "status": {"code": 0},
                                },
                                {
                                    "traceId": trace_id,
                                    "spanId": "acfd2c4e5792a0f9",
                                    "parentSpanId": "23122eb80507bb1e",
                                    "name": "execute_tool task",
                                    "kind": 1,
                                    "startTimeUnixNano": "1796874515763000000",
                                    "endTimeUnixNano": "1796874568937000000",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "execute_tool"),
                                        _attr("gen_ai.tool.name", "task"),
                                        _attr("gen_ai.tool.call.id", "call_task_native"),
                                        _json_attr(
                                            "gen_ai.tool.call.arguments",
                                            {
                                                "agent_type": "code-implementer",
                                                "name": "code-implementer",
                                                "prompt": "在 vrptw.py 实现 summarize 并跑单测",
                                            },
                                        ),
                                        _attr("gen_ai.tool.call.result", "已完成 summarize 实现与单测"),
                                    ],
                                    "status": {"code": 0},
                                },
                                {
                                    "traceId": trace_id,
                                    "spanId": "7b22439c62dcef78",
                                    "parentSpanId": "acfd2c4e5792a0f9",
                                    "name": "invoke_agent code-implementer",
                                    "kind": 1,
                                    "startTimeUnixNano": "1796874515767000000",
                                    "endTimeUnixNano": "1796874568918000000",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "invoke_agent"),
                                        _attr("gen_ai.agent.name", "code-implementer"),
                                        _attr("gen_ai.conversation.id", "66d16755-f1c3-4059-820a-a178bcccd2da"),
                                        # Native Copilot CLI subagent invoke_agent omits gen_ai.input.messages!
                                        _json_attr(
                                            "gen_ai.output.messages",
                                            [{"role": "assistant", "parts": [{"type": "text", "content": "已完成 summarize 实现与单测"}]}],
                                        ),
                                    ],
                                    "status": {"code": 0},
                                },
                                {
                                    "traceId": trace_id,
                                    "spanId": "16edb96aa355f970",
                                    "parentSpanId": "7b22439c62dcef78",
                                    "name": "chat gpt-6.1-sol",
                                    "kind": 3,
                                    "startTimeUnixNano": "1796874530000000000",
                                    "endTimeUnixNano": "1796874535000000000",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "chat"),
                                        # Responses API chat omits gen_ai.input.messages and emits custom_tool_call + compaction
                                        _json_attr(
                                            "gen_ai.output.messages",
                                            [
                                                {
                                                    "role": "assistant",
                                                    "parts": [
                                                        {"type": "compaction", "content": "encrypted"},
                                                        {
                                                            "type": "custom_tool_call",
                                                            "id": "custom_call_patch_1",
                                                            "name": "apply_patch",
                                                            "input": patch_text,
                                                        },
                                                    ],
                                                }
                                            ],
                                        ),
                                        _json_attr(
                                            "gen_ai.tool.definitions",
                                            [
                                                {
                                                    "type": "custom",
                                                    "name": "apply_patch",
                                                    "description": "FREEFORM patch tool",
                                                }
                                            ],
                                        ),
                                    ],
                                    "status": {"code": 0},
                                },
                                {
                                    "traceId": trace_id,
                                    "spanId": "3333333333333333",
                                    "parentSpanId": "7b22439c62dcef78",
                                    "name": "execute_tool apply_patch",
                                    "kind": 1,
                                    "startTimeUnixNano": "1796874535100000000",
                                    "endTimeUnixNano": "1796874536200000000",
                                    "attributes": [
                                        _attr("gen_ai.operation.name", "execute_tool"),
                                        _attr("gen_ai.tool.name", "apply_patch"),
                                        _attr("gen_ai.tool.call.id", "custom_call_patch_1"),
                                        # Freeform non-JSON string arguments & result!
                                        _attr("gen_ai.tool.call.arguments", patch_text),
                                        _attr("gen_ai.tool.call.result", "Updated vrptw.py successfully"),
                                    ],
                                    "status": {"code": 0},
                                },
                            ],
                        }
                    ],
                }
            ]
        }

        sanitized = sanitize_otlp(payload, (self.spec_policy, self.impl_policy))
        entries = list(flatten(sanitized))

        # Child nested invoke_agent recovers delegated prompt + bound policy only for matching code-implementer policy.
        child_report = completeness(entries, self.impl_policy, "7b22439c62dcef78")
        self.assertTrue(child_report["complete"], child_report)
        self.assertEqual(child_report["policy"]["provenance"], "bound-by-subagent-identity")
        self.assertTrue(child_report["policy"]["bound_by_agent_name"])
        self.assertEqual(child_report["sources"]["delegated_prompt_span"], "acfd2c4e5792a0f9")
        self.assertFalse(completeness(entries, self.spec_policy, "7b22439c62dcef78")["complete"])

        child_sample = invocation_sample(entries, "7b22439c62dcef78", self.impl_policy)
        self.assertEqual(child_sample["query"][0]["role"], "system")
        self.assertEqual(child_sample["query"][0]["content"][0]["text"], self.impl_policy.text)
        self.assertEqual(child_sample["query"][1]["role"], "user")
        self.assertEqual(child_sample["query"][1]["content"][0]["text"], "在 vrptw.py 实现 summarize 并跑单测")
        self.assertEqual(child_sample["tool_definitions"][0]["parameters"], {"type": "object", "properties": {}})
        patch_calls = [
            block for msg in child_sample["response"] if msg["role"] == "assistant"
            for block in msg["content"] if isinstance(block, dict) and block.get("type") == "tool_call"
        ]
        self.assertEqual(patch_calls[0]["arguments"], {"value": patch_text})

        # subagentStop hook whose traceparent points to main root spanId resolves to child root spanId!
        hook_event = {
            "event": "subagentStop",
            "payload": {
                "timestamp": 1796874568866,
                "agentType": "code-implementer",
                "agentName": "code-implementer",
                "traceparent": f"00-{trace_id}-23122eb80507bb1e-01",
            },
        }
        self.assertEqual(
            resolve(hook_event, entries, main_agent="spec-planner", child_agent="code-implementer"),
            {"trace_id": trace_id, "span_id": "7b22439c62dcef78", "route": "child"},
        )
        # Before child invoke_agent arrives (or for a later subagentStop outside window), resolve returns None to keep waiting.
        main_only_entries = [item for item in entries if item[0]["spanId"] == "23122eb80507bb1e"]
        self.assertIsNone(
            resolve(hook_event, main_only_entries, main_agent="spec-planner", child_agent="code-implementer")
        )
        later_hook = {
            "event": "subagentStop",
            "payload": {
                **hook_event["payload"],
                "timestamp": 1796874668866,  # 100s later -> must wait for second subagent span
            },
        }
        self.assertIsNone(
            resolve(later_hook, entries, main_agent="spec-planner", child_agent="code-implementer")
        )

    def test_result_verdict_raises_rate_limited_eval_error_on_429_sample_error(self):
        report = {
            "run": {"status": "completed", "result_counts": {"errored": 0, "failed": 1, "passed": 0, "total": 1}},
            "items": [
                {
                    "datasource_item": {"item": {"trace_id": "52af", "span_id": "7b22"}},
                    "results": [
                        {
                            "name": "tool_call_accuracy",
                            "metric": "tool_call_accuracy",
                            "score": None,
                            "passed": None,
                            "sample": {
                                "error": {
                                    "code": "FAILED_EXECUTION",
                                    "message": "OpenAI API hits RateLimitError: Error code: 429 - rate_limit_exceeded",
                                }
                            },
                        }
                    ],
                }
            ],
        }
        with self.assertRaises(RateLimitedEvalError):
            result_verdict(report, {"trace_id": "52af", "span_id": "7b22", "route": "child"}, 2, mode="jsonl_dual_track")


class RemoteServerGatewayTests(unittest.TestCase):
    def _write_server_state(self, root_dir, *, allow_authenticated_sessions=True):
        state = Path(root_dir) / "state"
        policy_path = Path(root_dir) / "spec-planner.agent.md"
        policy_path.write_text("---\nname: spec-planner\n---\n你是架构规划主 Agent V1。\n", encoding="utf-8")
        pol = read_policy(policy_path)
        endpoint = "https://example.services.ai.azure.com/api/projects/demo"
        cfg = {
            "endpoint": endpoint,
            "model": "gpt-5-mini-eval",
            "application_insights_resource_id": (
                "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg/"
                "providers/Microsoft.Insights/components/appi"
            ),
            "main_eval_id": "eval_main",
            "child_eval_id": "eval_child",
            "main_agent_name": "spec-planner",
            "child_agent_name": "code-implementer",
            "policy_file": str(policy_path),
            "policy_sha256": pol.sha256,
            "sessions": [],
            "allow_authenticated_sessions": allow_authenticated_sessions,
            "allow_content": True,
            "allow_upload_content": True,
            "allow_evaluate": True,
            "evaluation_mode": "jsonl_dual_track",
        }
        cfg["version"] = digest(cfg)
        save(state / "config.json", cfg)
        return state, policy_path, endpoint

    def _generate_loopback_tls(self, root_dir):
        cert = Path(root_dir) / "server-cert.pem"
        key = Path(root_dir) / "server-key.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key), "-out", str(cert), "-days", "1",
                "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
            ],
            check=True, capture_output=True,
        )
        return cert, key

    def test_worker_rejects_non_loopback_bind_without_bearer_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, _, _ = self._write_server_state(tmp)
            env_backup = os.environ.pop("FOUNDRY_EVAL_SERVER_TOKEN", None)
            try:
                args = SimpleNamespace(
                    state=state, bind_host="0.0.0.0", port=4318,
                    cert=Path(tmp) / "c.pem", key=Path(tmp) / "k.pem", token_file=None,
                )
                with self.assertRaisesRegex(AutomationError, "non-loopback"):
                    worker(args)
            finally:
                if env_backup is not None:
                    os.environ["FOUNDRY_EVAL_SERVER_TOKEN"] = env_backup

    def test_bearer_token_gateway_healthz_auth_remote_hook_and_hot_policy_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, policy_path, endpoint = self._write_server_state(tmp)
            cert, key = self._generate_loopback_tls(tmp)
            token = "t" * 48
            errors = []
            received_Hooks = []

            def _hook_cb(ev, pl, tp):
                received_Hooks.append((ev, pl, tp))
                enqueue(state, ev, pl, tp)

            old_ep = os.environ.get("AZURE_AI_PROJECT_ENDPOINT")
            os.environ["AZURE_AI_PROJECT_ENDPOINT"] = endpoint
            try:
                handler = make_handler(
                    state / "capture.jsonl",
                    policy=lambda: all_policies(authorized(configuration(state))),
                    on_error=errors.append,
                    on_hook=_hook_cb,
                    bearer_token=token,
                )
                server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                server_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                server_ctx.load_cert_chain(cert, key)
                with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                    server.socket = server_ctx.wrap_socket(server.socket, server_side=True)
                    port = server.server_port
                    thread = Thread(target=server.serve_forever, daemon=True)
                    thread.start()
                    try:
                        client_ctx = ssl.create_default_context(cafile=str(cert))
                        base_url = f"https://127.0.0.1:{port}"

                        # 1. /healthz works without Bearer token
                        with urlopen(Request(base_url + "/healthz"), context=client_ctx, timeout=5) as resp:
                            self.assertEqual(resp.status, 200)
                            self.assertEqual(json.loads(resp.read()), {"status": "ok"})

                        # 2. Missing / wrong token returns 401 Unauthorized
                        for bad_headers in (
                            {"Content-Type": "application/json"},
                            {"Content-Type": "application/json", "Authorization": "Bearer wrong-" + "x" * 40},
                        ):
                            with self.assertRaises(HTTPError) as ctx_err:
                                urlopen(
                                    Request(base_url + "/v1/metrics", data=b"{}", headers=bad_headers),
                                    context=client_ctx, timeout=5,
                                )
                            self.assertEqual(ctx_err.exception.code, 401)
                        self.assertEqual(errors.count("Unauthorized"), 2)

                        # 3. Client remote hook strips sensitive fields locally and creates task for dynamic UUID
                        dynamic_session = "9b2f7e1c-4a5d-4c8e-9f10-123456789abc"
                        traceparent = "00-01ba2dd2cc773007b3953af868b749d9-23122eb80507bb1e-01"
                        forward_remote_hook(
                            {"remote_url": base_url, "ca_file": str(cert), "bearer_token": token},
                            "agentStop",
                            {
                                "sessionId": dynamic_session,
                                "timestamp": 1796874568000,
                                "reason": "complete",
                                "prompt": "SENSITIVE_USER_PROMPT_MUST_NOT_BE_SENT",
                                "transcriptPath": "/Users/dev/.copilot/secret.jsonl",
                            },
                            traceparent=traceparent,
                        )
                        self.assertEqual(len(received_Hooks), 1)
                        _, forwarded_payload, forwarded_tp = received_Hooks[0]
                        self.assertNotIn("prompt", forwarded_payload)
                        self.assertNotIn("transcriptPath", forwarded_payload)
                        self.assertEqual(forwarded_tp, traceparent)
                        with database(state) as conn:
                            tasks = conn.execute("SELECT session_id, status FROM tasks").fetchall()
                        self.assertEqual(len(tasks), 1)
                        self.assertEqual(tasks[0]["session_id"], dynamic_session)
                        self.assertEqual(tasks[0]["status"], "waiting_trace")

                        # 4. Policy update + refresh_policies hot-reloads without restarting server
                        policy_path.write_text(
                            "---\nname: spec-planner\n---\n你是架构规划主 Agent V2（热更新策略）。\n",
                            encoding="utf-8",
                        )
                        with self.assertRaisesRegex(AutomationError, "Policy changed"):
                            authorized(configuration(state))
                        refresh_policies(state)
                        otlp_v2 = {
                            "resourceSpans": [
                                {
                                    "resource": {"attributes": [_attr("service.name", "copilot-cli")]},
                                    "scopeSpans": [
                                        {
                                            "scope": {"name": "github.copilot"},
                                            "spans": [
                                                {
                                                    "traceId": "01ba2dd2cc773007b3953af868b749d9",
                                                    "spanId": "23122eb80507bb1e",
                                                    "startTimeUnixNano": "100",
                                                    "endTimeUnixNano": "200",
                                                    "attributes": [
                                                        _attr("gen_ai.operation.name", "invoke_agent"),
                                                        _attr("gen_ai.agent.name", "spec-planner"),
                                                        _json_attr(
                                                            "gen_ai.system_instructions",
                                                            [{"type": "text", "content": "你是架构规划主 Agent V2（热更新策略）。"}],
                                                        ),
                                                    ],
                                                }
                                            ],
                                        }
                                    ],
                                }
                            ]
                        }
                        req = Request(
                            base_url + "/v1/traces",
                            data=json.dumps(otlp_v2).encode("utf-8"),
                            headers={
                                "Content-Type": "application/json",
                                "Authorization": f"Bearer {token}",
                            },
                        )
                        with urlopen(req, context=client_ctx, timeout=5) as resp:
                            self.assertEqual(resp.status, 200)
                        captured_doc = json.loads((state / "capture.jsonl").read_text(encoding="utf-8"))
                        span_attrs = captured_doc["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]
                        messages_raw = next(
                            a["value"]["stringValue"] for a in span_attrs if a["key"] == "gen_ai.input.messages"
                        )
                        self.assertIn("你是架构规划主 Agent V2（热更新策略）。", json.loads(messages_raw)[0]["parts"][0]["content"])
                    finally:
                        server.shutdown()
                        thread.join()
            finally:
                if old_ep is None:
                    os.environ.pop("AZURE_AI_PROJECT_ENDPOINT", None)
                else:
                    os.environ["AZURE_AI_PROJECT_ENDPOINT"] = old_ep

    def test_collector_resolve_connection_string_prefers_env_and_sdk_over_az_cli(self):
        fake_project = SimpleNamespace(
            telemetry=SimpleNamespace(
                get_application_insights_connection_string=lambda: "InstrumentationKey=sdk-test-key"
            )
        )
        old_conn = os.environ.pop("APPLICATIONINSIGHTS_CONNECTION_STRING", None)
        try:
            self.assertEqual(
                resolve_connection_string(fake_project, "/subscriptions/x/resourceGroups/y/providers/Microsoft.Insights/components/z"),
                "InstrumentationKey=sdk-test-key",
            )
            os.environ["APPLICATIONINSIGHTS_CONNECTION_STRING"] = "InstrumentationKey=env-override-key"
            self.assertEqual(
                resolve_connection_string(fake_project, "/subscriptions/x/resourceGroups/y/providers/Microsoft.Insights/components/z"),
                "InstrumentationKey=env-override-key",
            )
        finally:
            if old_conn is None:
                os.environ.pop("APPLICATIONINSIGHTS_CONNECTION_STRING", None)
            else:
                os.environ["APPLICATIONINSIGHTS_CONNECTION_STRING"] = old_conn

    def test_authenticated_server_ignores_subagent_internal_agent_stop(self):
        from scripts.auto_evaluate import configure, database, enqueue

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            policy_file = root / "unit-test-generator.agent.md"
            policy_file.write_text("---\nname: unit-test-generator\n---\nPrompt.\n", encoding="utf-8")
            main_cfg = root / "main.json"
            main_cfg.write_text(
                json.dumps({
                    "agent_name": "unit-test-generator",
                    "endpoint": "https://example.services.ai.azure.com/api/projects/proj",
                    "model": "gpt-5-mini-eval",
                    "application_insights_resource_id": "/subscriptions/0/resourceGroups/rg/providers/Microsoft.Insights/components/ai",
                    "eval_id": "eval_main",
                }),
                encoding="utf-8",
            )
            configure(
                SimpleNamespace(
                    state=state,
                    main_config=main_cfg,
                    policy_file=policy_file,
                    session_id=[],
                    allow_authenticated_sessions=True,
                    child_eval_id="eval_child",
                    allow_content=True,
                    allow_upload_content=True,
                    allow_evaluate=True,
                )
            )
            sub_sid = "4ef552cb-434a-4a1f-af88-0c9e11ccf305"
            enqueue(
                state,
                "agentStop",
                {
                    "sessionId": sub_sid,
                    "timestamp": 1796912305705,
                    "agentId": sub_sid,
                    "agentType": "code-implementer",
                    "stopReason": "end_turn",
                },
                "00-182ec90f722701dba9960a72d76ab83f-9e8ec5d49d6faaa6-01",
            )
            with database(state) as conn:
                row = dict(conn.execute("SELECT status, reason FROM tasks").fetchone())
            self.assertEqual(row["status"], "ignored")
            self.assertEqual(row["reason"], "subagent_internal_stop")

    def test_runtime_injected_pre_chat_read_agent_is_complete_and_sampled(self):
        policy = ContentPolicy("你是契约规划专家。", "spec-planner.agent.md", "0" * 64)
        tool_defs = [
            {"type": "function", "name": "read_agent", "parameters": {"type": "object"}},
            {"type": "function", "name": "view", "parameters": {"type": "object"}},
        ]
        read_args = {"agent_id": "8d717450-d82d-461b-8207-938aafc0d3c8", "since_turn": 0}
        payload = {
            "resourceSpans": [{
                "resource": {"attributes": [_attr("service.name", "copilot-cli")]},
                "scopeSpans": [{
                    "scope": {"name": "github.copilot"},
                    "spans": [
                        {
                            "traceId": "298a03b8f3c4bd005adda500d1c056c6",
                            "spanId": "62532171fcaa860a",
                            "startTimeUnixNano": "1000",
                            "endTimeUnixNano": "2000",
                            "attributes": [
                                _attr("gen_ai.operation.name", "invoke_agent"),
                                _attr("gen_ai.agent.name", "spec-planner"),
                                _attr("gen_ai.conversation.id", "conv-wakeup-1"),
                                _json_attr("gen_ai.input.messages", [
                                    {"role": "system", "parts": [{"type": "text", "content": policy.text}]},
                                    {"role": "user", "parts": [{"type": "text", "content": "<system_notification>\nAgent completed.\n</system_notification>"}]},
                                ]),
                                _json_attr("gen_ai.output.messages", [
                                    {"role": "assistant", "parts": [{"type": "text", "content": "### 验收准出结论: PASS"}]},
                                ]),
                            ],
                        },
                        {
                            "traceId": "298a03b8f3c4bd005adda500d1c056c6",
                            "spanId": "3ca6939b62a7ee06",
                            "parentSpanId": "62532171fcaa860a",
                            "startTimeUnixNano": "1010",
                            "endTimeUnixNano": "1020",
                            "attributes": [
                                _attr("gen_ai.operation.name", "execute_tool"),
                                _attr("gen_ai.tool.name", "read_agent"),
                                _attr("gen_ai.tool.call.id", "call_runtime_read_agent"),
                                _json_attr("gen_ai.tool.call.arguments", read_args),
                                _json_attr("gen_ai.tool.call.result", "status: completed\nAll 45 tests pass."),
                            ],
                        },
                        {
                            "traceId": "298a03b8f3c4bd005adda500d1c056c6",
                            "spanId": "9251e0582c7f3448",
                            "parentSpanId": "62532171fcaa860a",
                            "startTimeUnixNano": "1030",
                            "endTimeUnixNano": "1900",
                            "attributes": [
                                _attr("gen_ai.operation.name", "chat"),
                                _json_attr("gen_ai.tool.definitions", tool_defs),
                                _json_attr("gen_ai.input.messages", [
                                    {"role": "system", "parts": [{"type": "text", "content": policy.text}]},
                                    {"role": "user", "parts": [{"type": "text", "content": "<system_notification>\nAgent completed.\n</system_notification>"}]},
                                    {"role": "tool", "parts": [{"type": "tool_call_response", "id": "call_runtime_read_agent", "response": "status: completed\nAll 45 tests pass."}]},
                                ]),
                                _json_attr("gen_ai.output.messages", [
                                    {"role": "assistant", "parts": [{"type": "text", "content": "### 验收准出结论: PASS"}]},
                                ]),
                            ],
                        },
                    ],
                }],
            }]
        }
        entries = list(flatten(payload))
        report = completeness(entries, policy, "62532171fcaa860a")
        self.assertTrue(report["complete"], report)
        sample = invocation_sample(entries, "62532171fcaa860a", policy)
        self.assertEqual([m["role"] for m in sample["response"]], ["assistant", "tool", "assistant"])
        self.assertEqual(sample["response"][0]["content"][0]["name"], "read_agent")

        # Post-chat rogue execute_tool without assistant tool_call must still fail completeness.
        payload["resourceSpans"][0]["scopeSpans"][0]["spans"][1]["startTimeUnixNano"] = "1500"
        rogue_report = completeness(list(flatten(payload)), policy, "62532171fcaa860a")
        self.assertFalse(rogue_report["complete"])
        self.assertIn("tool_calls_missing", rogue_report["missing"])

    def test_subagent_yield_main_turn_waits_for_child_then_uploads_trace(self):
        from unittest.mock import patch
        from scripts.auto_evaluate import database, enqueue, ingest, process_task

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            main_policy_file = root / "spec-planner.agent.md"
            child_policy_file = root / "code-implementer.agent.md"
            main_policy_file.write_text("---\nname: spec-planner\n---\nMain planner policy.\n", encoding="utf-8")
            child_policy_file.write_text("---\nname: code-implementer\n---\nChild implementer policy.\n", encoding="utf-8")
            main_pol = read_policy(main_policy_file)
            child_pol = read_policy(child_policy_file)
            session_id = "2850e408-1d9f-4b8d-bdd7-376892a1c689"
            raw_cfg = {
                "endpoint": "https://example.services.ai.azure.com/api/projects/proj",
                "model": "gpt-5-mini-eval",
                "application_insights_resource_id": "/subscriptions/0/resourceGroups/rg/providers/Microsoft.Insights/components/ai",
                "main_agent_name": "spec-planner",
                "child_agent_name": "code-implementer",
                "main_eval_id": "eval_main",
                "child_eval_id": "eval_child",
                "policy_file": str(main_policy_file.resolve()),
                "policy_sha256": main_pol.sha256,
                "child_policy_file": str(child_policy_file.resolve()),
                "child_policy_sha256": child_pol.sha256,
                "sessions": [],
                "allow_authenticated_sessions": True,
                "allow_content": True,
                "allow_upload_content": True,
                "allow_evaluate": True,
                "evaluation_mode": "jsonl_dual_track",
            }
            raw_cfg["version"] = digest(raw_cfg)
            save(state / "config.json", raw_cfg)
            trace_id = "a152eed71fb71e2c1c4a3f9763f99e0f"
            task_args = {"agent_type": "code-implementer", "name": "impl", "description": "impl", "prompt": "Implement."}
            tool_defs = [{"type": "function", "name": "task", "parameters": {"type": "object"}}]

            # Phase 1: Main turn yields after task tool auto-backgrounds; child invoke_agent has not arrived yet.
            turn1_spans = [
                {
                    "traceId": trace_id,
                    "spanId": "4ec3784b6627b600",
                    "startTimeUnixNano": "100",
                    "endTimeUnixNano": "400",
                    "attributes": [
                        _attr("gen_ai.operation.name", "invoke_agent"),
                        _attr("gen_ai.agent.name", "spec-planner"),
                        _attr("gen_ai.conversation.id", session_id),
                        _json_attr("gen_ai.input.messages", [
                            {"role": "system", "parts": [{"type": "text", "content": main_pol.text}]},
                            {"role": "user", "parts": [{"type": "text", "content": "Add breakdown helper"}]},
                        ]),
                        _json_attr("gen_ai.output.messages", [{"role": "assistant", "parts": []}]),
                    ],
                },
                {
                    "traceId": trace_id,
                    "spanId": "1111111111111111",
                    "parentSpanId": "4ec3784b6627b600",
                    "startTimeUnixNano": "120",
                    "endTimeUnixNano": "150",
                    "attributes": [
                        _attr("gen_ai.operation.name", "chat"),
                        _json_attr("gen_ai.tool.definitions", tool_defs),
                        _json_attr("gen_ai.output.messages", [{
                            "role": "assistant",
                            "parts": [{"type": "tool_call", "id": "call_task_1", "name": "task", "arguments": task_args}],
                        }]),
                    ],
                },
                {
                    "traceId": trace_id,
                    "spanId": "7fa380f6fbf5750e",
                    "parentSpanId": "4ec3784b6627b600",
                    "startTimeUnixNano": "160",
                    "endTimeUnixNano": "350",
                    "attributes": [
                        _attr("gen_ai.operation.name", "execute_tool"),
                        _attr("gen_ai.tool.name", "task"),
                        _attr("gen_ai.tool.call.id", "call_task_1"),
                        _json_attr("gen_ai.tool.call.arguments", task_args),
                        _json_attr("gen_ai.tool.call.result", "Agent moved to background: agent_id=sub-1"),
                    ],
                },
                {
                    "traceId": trace_id,
                    "spanId": "2222222222222222",
                    "parentSpanId": "4ec3784b6627b600",
                    "startTimeUnixNano": "360",
                    "endTimeUnixNano": "390",
                    "attributes": [
                        _attr("gen_ai.operation.name", "chat"),
                        _json_attr("gen_ai.tool.definitions", tool_defs),
                        _json_attr("gen_ai.input.messages", [{
                            "role": "tool",
                            "parts": [{"type": "tool_call_response", "id": "call_task_1", "response": "Agent moved to background: agent_id=sub-1"}],
                        }]),
                        _json_attr("gen_ai.output.messages", [{"role": "assistant", "parts": []}]),
                    ],
                },
            ]
            ingest(state, {"resourceSpans": [{"resource": {"attributes": []}, "scopeSpans": [{"scope": {}, "spans": turn1_spans}]}]})
            enqueue(
                state,
                "agentStop",
                {"sessionId": session_id, "timestamp": 400},
                f"00-{trace_id}-4ec3784b6627b600-01",
            )
            with patch.dict(os.environ, {"AZURE_AI_PROJECT_ENDPOINT": raw_cfg["endpoint"]}):
                cfg = authorized(configuration(state))
                with database(state) as conn:
                    task_row = dict(conn.execute("SELECT * FROM tasks").fetchone())
                process_task(state, task_row, cfg)
                with database(state) as conn:
                    task_row = dict(conn.execute("SELECT * FROM tasks").fetchone())
                self.assertEqual(task_row["status"], "waiting_trace")

                # Phase 2: Background child finishes and exports its nested invoke_agent + chat spans.
                child_spans = [
                    {
                        "traceId": trace_id,
                        "spanId": "33adb3e0015cb9d4",
                        "parentSpanId": "7fa380f6fbf5750e",
                        "startTimeUnixNano": "165",
                        "endTimeUnixNano": "600",
                        "attributes": [
                            _attr("gen_ai.operation.name", "invoke_agent"),
                            _attr("gen_ai.conversation.id", "sub-1"),
                            _json_attr("gen_ai.input.messages", [
                                {"role": "system", "parts": [{"type": "text", "content": child_pol.text}]},
                                {"role": "user", "parts": [{"type": "text", "content": "Implement."}]},
                            ]),
                            _json_attr("gen_ai.output.messages", [
                                {"role": "assistant", "parts": [{"type": "text", "content": "Implemented and tested."}]},
                            ]),
                        ],
                    },
                    {
                        "traceId": trace_id,
                        "spanId": "4444444444444444",
                        "parentSpanId": "33adb3e0015cb9d4",
                        "startTimeUnixNano": "170",
                        "endTimeUnixNano": "590",
                        "attributes": [
                            _attr("gen_ai.operation.name", "chat"),
                            _json_attr("gen_ai.output.messages", [
                                {"role": "assistant", "parts": [{"type": "text", "content": "Implemented and tested."}]},
                            ]),
                        ],
                    },
                ]
                ingest(state, {"resourceSpans": [{"resource": {"attributes": []}, "scopeSpans": [{"scope": {}, "spans": child_spans}]}]})
                process_task(state, task_row, cfg)
                with database(state) as conn:
                    task_row = dict(conn.execute("SELECT * FROM tasks").fetchone())
                self.assertEqual(task_row["status"], "ready_yield_upload")

                uploaded_calls = []

                class DummyCtx:
                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        return False

                with patch("scripts.auto_evaluate.get_cloud_client", return_value=(DummyCtx(), DummyCtx())), \
                     patch("scripts.auto_evaluate.require_connection", return_value="ai-conn"), \
                     patch("scripts.auto_evaluate.upload", side_effect=lambda uargs, pol: uploaded_calls.append(uargs)):
                    process_task(state, task_row, cfg)

                self.assertEqual(len(uploaded_calls), 1)
                self.assertFalse(uploaded_calls[0].require_complete)
                self.assertEqual(uploaded_calls[0].trace_id, trace_id)
                with database(state) as conn:
                    final_row = dict(conn.execute("SELECT status, reason FROM tasks").fetchone())
                self.assertEqual(final_row["status"], "ignored")
                self.assertEqual(final_row["reason"], "subagent_yield_uploaded")

    def test_aca_behind_tls_proxy_and_public_ca_remote_client_and_status_endpoint(self):
        from scripts.auto_evaluate import configure_remote_client, remote_client_settings, status_summary
        from scripts.blob_state_sync import build_snapshot_bytes, extract_snapshot_bytes

        with tempfile.TemporaryDirectory() as tmp:
            state, _, _ = self._write_server_state(tmp)
            env_backup = os.environ.pop("FOUNDRY_EVAL_SERVER_TOKEN", None)
            try:
                # --behind-tls-proxy fails closed without Bearer token
                with self.assertRaisesRegex(AutomationError, "behind-tls-proxy"):
                    worker(SimpleNamespace(
                        state=state, bind_host="0.0.0.0", port=4318,
                        behind_tls_proxy=True, cert=None, key=None, token_file=None,
                    ))
            finally:
                if env_backup is not None:
                    os.environ["FOUNDRY_EVAL_SERVER_TOKEN"] = env_backup

            # Public-CA configure-remote-client (no --ca) stores empty ca_file and validates token
            token = "p" * 48
            token_path = Path(tmp) / "client.token"
            token_path.write_text(token + "\n", encoding="utf-8")
            client_state = Path(tmp) / "client-state"
            configure_remote_client(SimpleNamespace(
                state=client_state,
                remote_url="https://foundry-eval-app.westus2.azurecontainerapps.io/",
                ca=None,
                token_file=token_path,
            ))
            settings = remote_client_settings(client_state)
            self.assertEqual(settings["remote_url"], "https://foundry-eval-app.westus2.azurecontainerapps.io")
            self.assertEqual(settings["ca_file"], "")
            self.assertEqual(settings["bearer_token"], token)

            # Populate a task + run.json and verify /v1/status auth + blob snapshot round-trip
            enqueue(
                state, "agentStop",
                {"sessionId": "9b2f7e1c-4a5d-4c8e-9f10-123456789abc", "timestamp": 1796874568000},
                "00-01ba2dd2cc773007b3953af868b749d9-23122eb80507bb1e-01",
            )
            with database(state) as conn:
                tid = conn.execute("SELECT id FROM tasks").fetchone()["id"]
            run_dir = state / "tasks" / tid
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "run.json").write_text(
                json.dumps({"eval_id": "eval_main", "run_id": "evalrun_aca123"}),
                encoding="utf-8",
            )

            handler = make_handler(
                state / "capture.jsonl",
                bearer_token=token,
                on_status=lambda: status_summary(state),
            )
            with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                port = server.server_port
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    base_url = f"http://127.0.0.1:{port}"
                    with self.assertRaises(HTTPError) as unauth_err:
                        urlopen(Request(base_url + "/v1/status"), timeout=5)
                    self.assertEqual(unauth_err.exception.code, 401)
                    with urlopen(
                        Request(base_url + "/v1/status", headers={"Authorization": f"Bearer {token}"}),
                        timeout=5,
                    ) as ok_resp:
                        body = json.loads(ok_resp.read())
                    self.assertEqual(body["tasks"][0]["run_id"], "evalrun_aca123")
                    self.assertEqual(body["tasks"][0]["eval_id"], "eval_main")
                    with urlopen(
                        Request(
                            base_url + "/v1/logs", data=b"{}",
                            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
                        ),
                        timeout=5,
                    ) as log_resp:
                        self.assertEqual(log_resp.status, 200)
                finally:
                    server.shutdown()
                    thread.join()

            snapshot_bytes = build_snapshot_bytes(state)
            restored_state = Path(tmp) / "restored-state"
            extract_snapshot_bytes(restored_state, snapshot_bytes)
            restored_summary = status_summary(restored_state)
            self.assertEqual(restored_summary["tasks"][0]["run_id"], "evalrun_aca123")


if __name__ == "__main__":
    unittest.main()
