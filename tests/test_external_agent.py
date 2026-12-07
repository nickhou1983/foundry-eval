from argparse import Namespace
from contextlib import redirect_stderr
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from http.server import ThreadingHTTPServer

from scripts.external_agent import (
    attribute_values, load_trace, main, make_handler, preview, readable_spans,
    require_connection, sanitize_otlp, upload,
)
from scripts.trace_content import completeness, read_policy


TRACE_ID = "a" * 32
ROOT_ID = "b" * 16
POLICY = "Only edit tests/. Do not call Azure or read credentials."


def string_attribute(key, value):
    return {"key": key, "value": {"stringValue": value}}


def set_content(root, key, value):
    root["attributes"] = [item for item in root["attributes"] if item["key"] != key]
    root["attributes"].append(string_attribute(key, json.dumps(value)))


def text_message(role, content):
    return {"role": role, "parts": [{"type": "text", "content": content}]}


def content_payload():
    payload = otlp_payload()
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    root = spans[0]
    root["attributes"] = [
        item for item in root["attributes"] if item["key"] != "gen_ai.tool.call.arguments"
    ]
    set_content(root, "gen_ai.system_instructions", [
        {"type": "text", "content": "private-system-content\n" + POLICY},
    ])
    root["attributes"].append(string_attribute("gen_ai.conversation.id", "demo-conversation"))
    set_content(root, "gen_ai.input.messages", [
        text_message("user", "Add unit tests without editing production code."),
        {"role": "assistant", "parts": [
            {"type": "tool_call", "id": "call-1", "name": "execute",
             "arguments": {"command": "python3 -m unittest"}},
        ]},
        {"role": "tool", "parts": [
            {"type": "tool_call_response", "id": "call-1", "response": "2 tests passed"},
        ]},
    ])
    set_content(root, "gen_ai.output.messages", [
        {"role": "assistant", "parts": [
            {"type": "reasoning", "content": "private-reasoning"},
            {"type": "text", "content": "Added tests under tests/."},
        ]},
    ])
    set_content(root, "gen_ai.tool.definitions", [
        {"type": "function", "name": "execute", "description": "Run a command",
         "parameters": {"type": "object", "properties": {"command": {"type": "string"}}}},
    ])
    spans.append({
        **root, "spanId": "d" * 16, "parentSpanId": ROOT_ID,
        "attributes": [
            string_attribute("gen_ai.operation.name", "execute_tool"),
            string_attribute("gen_ai.tool.name", "execute"),
            string_attribute("gen_ai.tool.call.id", "call-1"),
            string_attribute("gen_ai.tool.call.arguments", json.dumps({"command": "python3 -m unittest"})),
            string_attribute("gen_ai.tool.call.result", json.dumps("2 tests passed")),
        ],
    })
    return payload


def otlp_payload():
    return {"resourceSpans": [{
        "resource": {"attributes": [
            {"key": "service.name", "value": {"stringValue": "github-copilot"}},
            {"key": "secret.resource", "value": {"stringValue": "private-resource-value"}},
        ]},
        "scopeSpans": [{"scope": {"name": "github.copilot"}, "spans": [{
            "traceId": TRACE_ID, "spanId": ROOT_ID,
            "name": "invoke_agent with-private-content", "kind": "SPAN_KIND_INTERNAL",
            "startTimeUnixNano": "1700000000000000000",
            "endTimeUnixNano": "1700000001000000000",
            "attributes": [
                {"key": "gen_ai.operation.name", "value": {"stringValue": "invoke_agent"}},
                {"key": "gen_ai.agent.id", "value": {"stringValue": "copilot.unit-test-generator"}},
                {"key": "gen_ai.system_instructions", "value": {"stringValue": "private-system-content"}},
                {"key": "gen_ai.tool.call.arguments", "value": {"stringValue": "private-tool-arguments"}},
            ],
            "events": [{"name": "private-event-content"}],
            "status": {"code": "STATUS_CODE_OK", "message": "private-status-message"},
        }]}],
    }]}


class ExternalAgentTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "traces.jsonl"
        policy_file = Path(self.directory.name) / "test.agent.md"
        policy_file.write_text("---\nname: test\n---\n\n" + POLICY + "\n", encoding="utf-8")
        self.policy = read_policy(policy_file)

    def save_payload(self, payload):
        self.path.write_text(json.dumps(payload), encoding="utf-8")

    def test_allowlist_removes_content_but_preserves_native_identity_and_time(self):
        clean = sanitize_otlp(otlp_payload())
        encoded = json.dumps(clean)
        self.assertNotIn("private-", encoded)
        span = clean["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        self.assertEqual(span["traceId"], TRACE_ID)
        self.assertEqual(span["spanId"], ROOT_ID)
        self.assertEqual(span["startTimeUnixNano"], "1700000000000000000")
        self.assertEqual(span["name"], "invoke_agent")
        self.assertEqual(span["kind"], 1)
        self.assertEqual(span["status"], {"code": 1})
        clean = sanitize_otlp(content_payload())
        self.assertNotIn("gen_ai.input.messages", json.dumps(clean))
        self.assertNotIn(POLICY, json.dumps(clean))

    def test_content_survives_filter_reload_and_span_construction_without_internal_prompts(self):
        clean = sanitize_otlp(content_payload(), self.policy)
        self.assertNotIn("private-", json.dumps(clean))
        self.assertEqual(clean, sanitize_otlp(clean, self.policy))
        self.save_payload(clean)
        _, entries = load_trace(self.path, TRACE_ID, self.policy)
        record = preview(self.path, TRACE_ID, "unit-test-generator", self.policy, require_complete=True)
        self.assertTrue(record["completeness"]["complete"])
        self.assertEqual(record["completeness"]["policy"]["provenance"], "captured-policy-excerpt")
        self.assertEqual(record["completeness"]["tool_call_count"], 1)
        self.assertEqual(record["completeness"]["tool_result_count"], 1)
        self.assertEqual(record["completeness"]["tool_span_count"], 1)
        self.assertNotIn(POLICY, json.dumps(record))
        self.assertNotIn("2 tests passed", json.dumps(record))
        # Exercise the adapter without requiring the optional Azure/OTel packages.
        modules = {
            "opentelemetry.sdk.resources": Namespace(Resource=lambda attrs: Namespace(attributes=attrs)),
            "opentelemetry.sdk.trace": Namespace(ReadableSpan=lambda **kwargs: Namespace(**kwargs)),
            "opentelemetry.sdk.util.instrumentation": Namespace(InstrumentationScope=lambda name: name),
            "opentelemetry.trace": Namespace(
                SpanContext=lambda trace_id, span_id, remote, flags: Namespace(
                    trace_id=trace_id, span_id=span_id,
                ),
                SpanKind=int, Status=lambda code: code, TraceFlags=int,
                StatusCode=Namespace(UNSET=0, OK=1, ERROR=2),
            ),
        }
        with patch.dict("sys.modules", modules):
            spans = readable_spans(entries)
        values = spans[0].attributes
        self.assertEqual(json.loads(values["gen_ai.input.messages"])[0], text_message("system", POLICY))
        self.assertEqual(json.loads(values["gen_ai.output.messages"]), [
            text_message("assistant", "Added tests under tests/."),
        ])
        self.assertEqual(json.loads(values["gen_ai.tool.definitions"])[0]["name"], "execute")
        self.assertEqual(spans[0].context.trace_id, int(TRACE_ID, 16))
        self.assertEqual(spans[1].parent.span_id, int(ROOT_ID, 16))
        self.assertEqual(json.loads(spans[1].attributes["gen_ai.tool.call.arguments"]),
                         {"command": "python3 -m unittest"})
        self.assertEqual(json.loads(spans[1].attributes["gen_ai.tool.call.result"]), "2 tests passed")

    def test_large_internal_prompt_is_filtered_before_retained_attribute_limit(self):
        payload = content_payload()
        root = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        set_content(root, "gen_ai.system_instructions", [
            {"type": "text", "content": "private-" * 2000 + "\n" + POLICY},
        ])
        self.save_payload(sanitize_otlp(payload, self.policy))
        record = preview(self.path, TRACE_ID, "unit-test-generator", self.policy, require_complete=True)
        self.assertTrue(record["completeness"]["complete"])
        self.assertNotIn("private-", self.path.read_text(encoding="utf-8"))

    def test_retained_content_limit_is_exact_and_measured_in_utf8_bytes(self):
        overhead = len(json.dumps([text_message("assistant", "")], ensure_ascii=False).encode("utf-8"))
        for content, accepted in (
            ("x" * (8192 - overhead), True),
            ("x" * (8193 - overhead), False),
            ("\u4e2d" * ((8192 - overhead) // 3 + 1), False),
        ):
            with self.subTest(accepted=accepted, bytes=len(content.encode("utf-8"))):
                payload = content_payload()
                root = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
                set_content(root, "gen_ai.output.messages", [text_message("assistant", content)])
                if accepted:
                    clean = sanitize_otlp(payload, self.policy)
                    root = clean["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
                    value = attribute_values(root["attributes"])["gen_ai.output.messages"]
                    self.assertEqual(len(value.encode("utf-8")), 8192)
                    self.assertEqual(json.loads(value)[0]["parts"][0]["content"], content)
                else:
                    with self.assertRaisesRegex(ValueError, "content was not truncated"):
                        sanitize_otlp(payload, self.policy)

    def test_policy_file_is_a_reference_unless_its_body_occurs_in_captured_instructions(self):
        payload = content_payload()
        root = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        set_content(root, "gen_ai.system_instructions", [
            {"type": "text", "content": "An unrelated internal system prompt"},
        ])
        self.save_payload(payload)
        record = preview(self.path, TRACE_ID, "unit-test-generator", self.policy)
        self.assertFalse(record["completeness"]["complete"])
        self.assertEqual(record["completeness"]["policy"]["provenance"], "reference-only")
        self.assertIn("approved_policy_not_observed_on_root", record["completeness"]["missing"])
        _, entries = load_trace(self.path, TRACE_ID, self.policy)
        self.assertNotIn(POLICY, json.dumps(entries))
        set_content(root, "gen_ai.input.messages", [
            text_message("system", "Internal prompt before\n" + POLICY + "\nInternal prompt after"),
            text_message("user", "Add a test."),
        ])
        self.save_payload(payload)
        _, entries = load_trace(self.path, TRACE_ID, self.policy)
        self.assertTrue(completeness(entries, self.policy)["policy"]["observed_on_root"])
        self.assertNotIn("Internal prompt", json.dumps(entries))
        self.assertNotIn("name: test", json.dumps(entries))

    def test_metadata_only_captures_cannot_be_reconstructed_from_a_policy_file(self):
        self.save_payload(sanitize_otlp(content_payload()))
        record = preview(self.path, TRACE_ID, "unit-test-generator", self.policy)
        self.assertFalse(record["completeness"]["complete"])
        self.assertEqual(record["completeness"]["policy"]["provenance"], "reference-only")
        self.assertIn("root_user_task_missing", record["completeness"]["missing"])
        self.assertIn("root_final_assistant_response_missing", record["completeness"]["missing"])
        with self.assertRaisesRegex(ValueError, "content is incomplete"):
            preview(self.path, TRACE_ID, "unit-test-generator", self.policy, require_complete=True)

    def test_content_validation_rejects_malformed_unsupported_and_oversized_values_without_echo(self):
        for key, value in (
            ("gen_ai.input.messages", "[private-invalid-json"),
            ("gen_ai.input.messages", "{}"),
            ("gen_ai.input.messages", json.dumps([{"role": "user", "content": "private-message"}])),
            ("gen_ai.input.messages", json.dumps([{"role": "user", "parts": [
                {"type": "text", "content": "x" * 8192},
            ]}])),
            ("gen_ai.output.messages", json.dumps([{"role": "assistant", "parts": [
                {"type": "text", "content": "private-value", "extra": float("nan")},
                {"type": "tool_call", "arguments": {"amount": float("nan")}},
            ]}])),
            ("gen_ai.tool.definitions", json.dumps([{"type": "function", "name": "execute", "parameters": []}])),
        ):
            with self.subTest(key=key, length=len(value)):
                payload = content_payload()
                root = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
                root["attributes"] = [item for item in root["attributes"] if item["key"] != key]
                root["attributes"].append(string_attribute(key, value))
                with self.assertRaises(ValueError) as error:
                    sanitize_otlp(payload, self.policy)
                self.assertNotIn("private-", str(error.exception))

    def test_completeness_checks_root_task_final_answer_and_exact_tool_linkage(self):
        base = content_payload()
        root = base["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        inputs = json.loads(attribute_values(root["attributes"])["gen_ai.input.messages"])
        variants = [
            ("root_user_task_missing", "gen_ai.input.messages", inputs[1:]),
            ("tool_results_missing", "gen_ai.input.messages", inputs[:-1]),
            ("tool_calls_missing", "gen_ai.input.messages", [inputs[0], inputs[2]]),
            ("root_final_assistant_response_missing", "gen_ai.output.messages", []),
            ("root_final_assistant_response_missing", "gen_ai.output.messages", [
                text_message("assistant", "Calling the tool now"),
                inputs[1],
            ]),
        ]
        broken = deepcopy(inputs)
        broken[2]["parts"][0]["id"] = "different-call"
        variants.append(("tool_results_missing", "gen_ai.input.messages", broken))
        broken = deepcopy(inputs)
        del broken[1]["parts"][0]["arguments"]
        variants.append(("tool_name_or_arguments_missing", "gen_ai.input.messages", broken))
        broken = deepcopy(inputs)
        del broken[2]["parts"][0]["id"]
        variants.append(("tool_call_id_missing", "gen_ai.input.messages", broken))
        for expected, key, value in variants:
            with self.subTest(expected=expected, key=key):
                payload = deepcopy(base)
                set_content(payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0], key, value)
                self.save_payload(payload)
                record = preview(self.path, TRACE_ID, "unit-test-generator", self.policy)
                self.assertFalse(record["completeness"]["complete"])
                self.assertIn(expected, record["completeness"]["missing"])

    def test_child_messages_do_not_substitute_for_missing_root_evidence(self):
        payload = content_payload()
        root, child = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        child["attributes"] += [
            item for item in root["attributes"]
            if item["key"] in ("gen_ai.input.messages", "gen_ai.output.messages")
        ]
        root["attributes"] = [
            item for item in root["attributes"]
            if item["key"] not in ("gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.conversation.id")
        ]
        self.save_payload(payload)
        report = preview(self.path, TRACE_ID, "unit-test-generator", self.policy)["completeness"]
        self.assertFalse(report["complete"])
        self.assertIn("root_user_task_missing", report["missing"])
        self.assertIn("root_conversation_id_missing", report["missing"])
        self.assertIn("tool_span_evidence_missing_on_root", report["missing"])

    def test_tool_span_content_and_name_must_match_root_evidence(self):
        for key, value, expected in (
            ("gen_ai.tool.call.arguments", {"command": "different-command"}, "tool_span_content_mismatch"),
            ("gen_ai.tool.call.result", "different-result", "tool_span_content_mismatch"),
            ("gen_ai.tool.name", "different-name", "tool_span_name_mismatch"),
        ):
            with self.subTest(key=key):
                payload = content_payload()
                child = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][1]
                if key == "gen_ai.tool.name":
                    child["attributes"] = [item for item in child["attributes"] if item["key"] != key]
                    child["attributes"].append(string_attribute(key, value))
                else:
                    set_content(child, key, value)
                self.save_payload(payload)
                report = preview(self.path, TRACE_ID, "unit-test-generator", self.policy)["completeness"]
                self.assertFalse(report["complete"])
                self.assertIn(expected, report["missing"])

    def test_local_content_authorization_does_not_authorize_cloud_upload(self):
        resource_id = "/subscriptions/demo/resourceGroups/rg/providers/Microsoft.Insights/components/appi"
        policy_file = Path(self.directory.name) / self.policy.filename
        with patch("sys.argv", [
            "external_agent", "upload", "--trace-id", TRACE_ID,
            "--application-insights-resource-id", resource_id, "--allow-upload",
            "--allow-content", "--policy-file", str(policy_file),
        ]), patch("scripts.external_agent.get_cloud_client") as client, redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as error:
                main()
            self.assertEqual(error.exception.code, 2)
            client.assert_not_called()
        args = Namespace(allow_upload=True, allow_upload_content=False)
        with patch("scripts.external_agent.get_cloud_client") as client:
            with self.assertRaisesRegex(ValueError, "allow-upload-content"):
                upload(args, self.policy)
            client.assert_not_called()

    def test_cli_rejects_partial_content_options_before_authentication(self):
        resource_id = "/subscriptions/demo/resourceGroups/rg/providers/Microsoft.Insights/components/appi"
        variants = [
            ["prepare", "--trace-id", TRACE_ID, "--allow-content"],
            ["prepare", "--trace-id", TRACE_ID, "--policy-file", "test.agent.md"],
            ["prepare", "--trace-id", TRACE_ID, "--require-complete"],
            ["upload", "--trace-id", TRACE_ID, "--application-insights-resource-id", resource_id,
             "--allow-upload", "--allow-upload-content"],
        ]
        for argv in variants:
            with self.subTest(argv=argv), patch("sys.argv", ["external_agent"] + argv), \
                    patch("scripts.external_agent.get_cloud_client") as client, redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit) as error:
                    main()
                self.assertEqual(error.exception.code, 2)
                client.assert_not_called()
    def test_incomplete_content_is_rejected_before_cloud_authentication(self):
        self.save_payload(sanitize_otlp(content_payload()))
        args = Namespace(
            allow_upload=True, allow_upload_content=True, require_complete=True,
            input=self.path, trace_id=TRACE_ID, agent_name="unit-test-generator",
        )
        with patch("scripts.external_agent.get_cloud_client") as client:
            with self.assertRaisesRegex(ValueError, "content is incomplete"):
                upload(args, self.policy)
            client.assert_not_called()

    def test_mocked_upload_preserves_authorized_content_and_strips_it_by_default(self):
        self.save_payload(sanitize_otlp(content_payload(), self.policy))
        resource_id = "/subscriptions/demo/resourceGroups/rg/providers/Microsoft.Insights/components/appi"
        for policy in (None, self.policy):
            with self.subTest(content=policy is not None):
                args = Namespace(
                    allow_upload=True, allow_upload_content=policy is not None,
                    require_complete=policy is not None, input=self.path, trace_id=TRACE_ID,
                    agent_name="unit-test-generator", application_insights_resource_id=resource_id,
                    output=Path(self.directory.name) / "upload.json",
                )
                factory = MagicMock()
                factory.return_value.export.return_value = "success"
                modules = {
                    "azure.monitor.opentelemetry.exporter": Namespace(AzureMonitorTraceExporter=factory),
                    "opentelemetry.sdk.trace": Namespace(TracerProvider=MagicMock()),
                    "opentelemetry.sdk.trace.export": Namespace(
                        SpanExportResult=Namespace(SUCCESS="success"),
                    ),
                }
                with patch.dict("sys.modules", modules), \
                        patch.dict(os.environ, {"AZURE_AI_PROJECT_ENDPOINT": "https://demo/api/projects/test"}), \
                        patch("scripts.external_agent.get_cloud_client", return_value=(MagicMock(), MagicMock())), \
                        patch("scripts.external_agent.require_connection"), \
                        patch("scripts.external_agent.ensure_registration"), \
                        patch("scripts.external_agent.subprocess.run") as query, \
                        patch("scripts.external_agent.readable_spans", return_value=["root", "child"]) as adapter:
                    query.return_value.stdout = "dummy-connection-string"
                    upload(args, policy)
                    entries = adapter.call_args.args[0]
                    values = attribute_values(entries[0][0]["attributes"])
                    self.assertEqual("gen_ai.input.messages" in values, policy is not None)
                    if policy is not None:
                        self.assertEqual(json.loads(values["gen_ai.input.messages"])[0],
                                         text_message("system", POLICY))
                    self.assertNotIn("private-", json.dumps(entries))
                    factory.return_value.export.assert_called_once_with(["root", "child"])
                    factory.return_value.shutdown.assert_called_once()
                    self.assertTrue(factory.call_args.kwargs["disable_offline_storage"])
                    record = json.loads(args.output.read_text(encoding="utf-8"))
                    self.assertTrue(record["uploaded"])
                    self.assertFalse(record["ingestion_verified"])
                    self.assertNotIn(POLICY, json.dumps(record))

    def test_content_receiver_persists_reviewed_messages_with_private_file_permissions(self):
        output = Path(self.directory.name) / "received.jsonl"
        output.write_text("", encoding="utf-8")
        output.chmod(0o644)
        with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(output, self.policy)) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/v1/traces"
                request = Request(url, json.dumps(content_payload()).encode(),
                                  {"Content-Type": "application/json"})
                with urlopen(request, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                self.assertNotIn("private-", output.read_text(encoding="utf-8"))
                record = preview(output, TRACE_ID, "unit-test-generator", self.policy, require_complete=True)
                self.assertTrue(record["completeness"]["complete"])
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)
                payload = content_payload()
                set_content(payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0],
                            "gen_ai.input.messages", {})
                request = Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
                before = output.read_text(encoding="utf-8")
                with self.assertRaises(HTTPError) as error:
                    urlopen(request, timeout=5)
                self.assertEqual(error.exception.code, 400)
                self.assertEqual(output.read_text(encoding="utf-8"), before)
            finally:
                server.shutdown()
                thread.join(timeout=5)

    def test_rejects_unknown_formats_and_invalid_spans(self):
        with self.assertRaises(ValueError):
            sanitize_otlp({"type": "span", "span": {}})
        for field, value in (
            ("traceId", "0" * 32), ("spanId", "not-an-id"),
            ("endTimeUnixNano", "1"), ("parentSpanId", "invalid"),
        ):
            with self.subTest(field=field):
                payload = otlp_payload()
                payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0][field] = value
                with self.assertRaises(ValueError):
                    sanitize_otlp(payload)

    def test_trace_selection_requires_real_root_id_and_complete_parentage(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "traces.jsonl"
            payload = otlp_payload()
            path.write_text(json.dumps(payload) + "\n" + json.dumps(payload), encoding="utf-8")
            record = preview(path, TRACE_ID, "unit-test-generator")
            self.assertEqual(record["definition"], {
                "kind": "external", "otel_agent_id": "copilot.unit-test-generator",
            })
            self.assertEqual(record["span_count"], 1)
            self.assertFalse(record["uploaded"])
            with self.assertRaises(ValueError):
                load_trace(path, "c" * 32)
            root = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
            root["attributes"][1]["value"]["stringValue"] = "github.copilot.default"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Generic Copilot ID"):
                load_trace(path, TRACE_ID)
            root["attributes"][1]["value"]["stringValue"] = "copilot.unit-test-generator"
            child = {
                **root, "spanId": "d" * 16, "parentSpanId": "e" * 16,
                "attributes": [{"key": "gen_ai.operation.name", "value": {"stringValue": "chat"}}],
            }
            payload["resourceSpans"][0]["scopeSpans"][0]["spans"].append(child)
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "incomplete"):
                load_trace(path, TRACE_ID)
            root["attributes"] = []
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_trace(path, TRACE_ID)

    def test_trace_id_mode_accepts_missing_agent_id_without_inventing_identity(self):
        payload = content_payload()
        root = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        root["attributes"] = [item for item in root["attributes"] if item["key"] != "gen_ai.agent.id"]
        self.save_payload(payload)
        with self.assertRaisesRegex(ValueError, "no gen_ai.agent.id"):
            load_trace(self.path, TRACE_ID, self.policy)
        record = preview(self.path, TRACE_ID, "unit-test-generator", self.policy, True, trace_only=True)
        self.assertTrue(record["completeness"]["complete"])
        self.assertIsNone(record["definition"])
        self.assertFalse(record["external_agent_linkable"])
        _, entries = load_trace(self.path, TRACE_ID, self.policy, require_agent_id=False)
        self.assertNotIn("gen_ai.agent.id", attribute_values(entries[0][0]["attributes"]))

    def test_connection_must_match_selected_component(self):
        resource_id = "/subscriptions/demo/resourceGroups/rg/providers/Microsoft.Insights/components/appi"
        project = MagicMock()
        connection = MagicMock()
        connection.target = resource_id
        project.connections.list.return_value = [connection]
        require_connection(project, resource_id)
        project.connections.list.return_value = []
        with self.assertRaisesRegex(ValueError, "not connected"):
            require_connection(project, resource_id)
        with self.assertRaises(ValueError):
            require_connection(project, "https://unrelated.example")

    def test_cloud_commands_require_explicit_confirmation_before_authentication(self):
        resource_id = "/subscriptions/demo/resourceGroups/rg/providers/Microsoft.Insights/components/appi"
        for command in ("register", "upload"):
            with self.subTest(command=command), \
                    patch("sys.argv", ["external_agent", command, "--trace-id", TRACE_ID,
                                       "--application-insights-resource-id", resource_id]), \
                    patch("scripts.external_agent.get_cloud_client") as client:
                with self.assertRaises(SystemExit) as error:
                    main()
                self.assertEqual(error.exception.code, 2)
                client.assert_not_called()

    def test_receiver_persists_only_sanitized_traces_and_rejects_protobuf(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "traces.jsonl"
            with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(output)) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    url = f"http://127.0.0.1:{server.server_port}/v1/traces"
                    request = Request(url, json.dumps(otlp_payload()).encode(),
                                      {"Content-Type": "application/json"})
                    with urlopen(request, timeout=5) as response:
                        self.assertEqual(response.status, 200)
                    self.assertNotIn("private-", output.read_text())
                    request = Request(url, b"protobuf", {"Content-Type": "application/x-protobuf"})
                    with self.assertRaises(HTTPError) as error:
                        urlopen(request, timeout=5)
                    self.assertEqual(error.exception.code, 415)
                finally:
                    server.shutdown()
                    thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
