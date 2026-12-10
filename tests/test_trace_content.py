import json
from pathlib import Path
import tempfile
import unittest

from scripts.auto_evaluate import (
    DATASET_EVALUATOR_SPECS,
    RateLimitedEvalError,
    UnscorableError,
    all_policies,
    child_agent_name,
    database,
    dataset_evaluation_payload,
    digest,
    enqueue,
    main_agent_name,
    resolve,
    result_verdict,
    save,
)
from scripts.evaluate import ROOT
from scripts.external_agent import flatten, sanitize_otlp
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


if __name__ == "__main__":
    unittest.main()
