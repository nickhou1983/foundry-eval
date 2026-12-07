from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import MagicMock, patch
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen

from scripts import auto_evaluate as auto
from scripts.external_agent import flatten, make_handler, sanitize_otlp
from scripts.trace_content import completeness, invocation_sample, read_policy
from test_external_agent import content_payload, set_content, string_attribute, text_message


TRACE = "a" * 32
MAIN = "b" * 16
CHILD = "e" * 16
SESSION = "12345678-1234-4234-8234-123456789abc"
ENDPOINT = "https://demo.services.ai.azure.com/api/projects/test"
RESOURCE = "/subscriptions/demo/resourceGroups/rg/providers/Microsoft.Insights/components/appi"


class AutomaticEvaluationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / "state"
        self.policy_file = Path(directory.name) / "test.agent.md"
        self.policy_file.write_text("Only edit tests/. Do not call Azure or read credentials.", encoding="utf-8")
        self.policy = read_policy(self.policy_file)
        self.config = {
            "endpoint": ENDPOINT, "model": "judge", "main_eval_id": "eval-main",
            "child_eval_id": "eval-child", "application_insights_resource_id": RESOURCE,
            "policy_file": str(self.policy_file), "policy_sha256": self.policy.sha256,
            "sessions": [SESSION], "allow_content": True,
            "allow_upload_content": True, "allow_evaluate": True,
        }
        self.config["version"] = auto.digest(self.config)
        auto.save(self.state / "config.json", self.config)
        environment = patch.dict(os.environ, {"AZURE_AI_PROJECT_ENDPOINT": ENDPOINT})
        environment.start()
        self.addCleanup(environment.stop)

    def payload(self, nested=False):
        payload = content_payload()
        spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        spans[0]["attributes"].append(string_attribute("gen_ai.agent.name", auto.AGENT))
        if nested:
            child, tool = deepcopy(spans[0]), deepcopy(spans[-1])
            child.update(spanId=CHILD, parentSpanId=MAIN)
            set_content(child, "gen_ai.input.messages", [
                text_message("user", "CHILD TASK ONLY"),
                {"role": "assistant", "parts": [
                    {"type": "tool_call", "id": "call-1", "name": "execute",
                     "arguments": {"command": "python3 -m unittest"}},
                ]},
                {"role": "tool", "parts": [
                    {"type": "tool_call_response", "id": "call-1", "response": "2 tests passed"},
                ]},
            ])
            tool.update(spanId="f" * 16, parentSpanId=CHILD)
            spans.extend([child, tool])
        return sanitize_otlp(payload, self.policy)

    def enqueue(self, event="agentStop", span_id=MAIN, timestamp=1):
        payload = {"sessionId": SESSION, "timestamp": timestamp}
        if event == "subagentStop":
            payload.update(agentName=auto.AGENT, agentId="native-hook-agent-not-an-otel-id")
        auto.enqueue(self.state, event, payload, f"00-{TRACE}-{span_id}-01")

    def tasks(self):
        with auto.database(self.state) as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM tasks ORDER BY created")]

    def tick(self):
        return auto.tick(self.state, self.config)

    def cloud(self, route):
        project, client = MagicMock(), MagicMock()
        project.get_openai_client.return_value.__enter__.return_value = client
        expected = auto.evaluation_payload("judge") if route == "main" else auto.child_evaluation_payload("judge")
        client.evals.retrieve.return_value.model_dump.return_value = expected
        client.evals.runs.create.return_value = Namespace(id="run-1", status="queued")
        return project, client

    def test_hook_strips_content_is_idempotent_and_does_not_authenticate(self):
        secret = "PRIVATE-NOT-TO-BE-RETAINED"
        payload = {
            "sessionId": SESSION, "timestamp": 1, "prompt": secret,
            "response": secret, "transcriptPath": secret, "error": {"message": secret},
        }
        with patch("scripts.auto_evaluate.get_cloud_client") as auth:
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda _: auto.enqueue(self.state, "agentStop", payload), range(8)))
            auth.assert_not_called()
        self.assertEqual(len(self.tasks()), 1)
        with auto.database(self.state) as connection:
            stored = connection.execute("SELECT payload FROM events").fetchone()["payload"]
        self.assertNotIn(secret, stored)
        self.assertEqual(json.loads(stored), {"sessionId": SESSION, "timestamp": 1})
        self.assertEqual((self.state / "queue.sqlite3").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)

    def test_unconfigured_hook_and_unapproved_session_have_no_side_effects(self):
        path = self.state / "absent"
        auto.enqueue(path, "agentStop", {"sessionId": SESSION, "timestamp": 1})
        self.assertFalse(path.exists())
        auto.enqueue(self.state, "agentStop", {"sessionId": "other", "timestamp": 1})
        self.assertEqual(self.tasks(), [])

    def test_missing_native_context_and_non_target_child_never_upload(self):
        auto.enqueue(self.state, "agentStop", {"sessionId": SESSION, "timestamp": 1})
        auto.enqueue(self.state, "subagentStop", {
            "sessionId": SESSION, "timestamp": 2, "agentName": "other",
        })
        with patch("scripts.auto_evaluate.upload") as upload:
            self.tick()
            upload.assert_not_called()
        self.assertEqual([task["status"] for task in self.tasks()], ["unscorable", "ignored"])

    def test_late_otlp_and_two_main_turns_are_separate_and_duplicates_merge(self):
        self.enqueue()
        self.tick()
        self.assertEqual(self.tasks()[0]["status"], "waiting_trace")
        auto.ingest(self.state, self.payload())
        auto.update(self.state, self.tasks()[0]["id"], "waiting_trace", next_at=0)
        self.tick()
        self.assertEqual(self.tasks()[0]["status"], "ready")
        self.enqueue(timestamp=2)
        # A second event for the same native invocation is not a new task to score.
        with auto.database(self.state) as connection:
            connection.execute("UPDATE tasks SET next_at=9999999999 WHERE status='ready'")
        self.tick()
        self.assertEqual(self.tasks()[1]["reason"], "duplicate_invocation")
        second = self.payload()
        for span, _, _ in flatten(second):
            span["traceId"] = "c" * 32
        auto.ingest(self.state, second)
        auto.enqueue(self.state, "agentStop", {"sessionId": SESSION, "timestamp": 3},
                     f"00-{'c' * 32}-{MAIN}-01")
        self.tick()
        self.assertEqual(self.tasks()[2]["status"], "ready")
        self.assertNotEqual(self.tasks()[0]["invocation_key"], self.tasks()[2]["invocation_key"])

    def test_child_sample_excludes_parent_and_sibling_content_without_relabeling(self):
        payload = self.payload(nested=True)
        entries = list(flatten(payload))
        parent = entries[0][0]
        set_content(parent, "gen_ai.output.messages", [text_message("assistant", "PRIVATE PARENT ANSWER")])
        self.assertTrue(completeness(entries, self.policy, MAIN)["complete"])
        self.assertTrue(completeness(entries, self.policy, CHILD)["complete"])
        sample = invocation_sample(entries, CHILD, self.policy)
        self.assertIn("CHILD TASK ONLY", json.dumps(sample))
        self.assertNotIn("PRIVATE PARENT ANSWER", json.dumps(sample))
        self.assertNotIn("Add unit tests", json.dumps(sample))
        call = sample["response"][0]["content"][0]["tool_call"]
        self.assertEqual(call["id"], "call-1")
        self.assertEqual(call["function"]["arguments"], {"command": "python3 -m unittest"})
        self.assertEqual(sample["response"][1]["tool_call_id"], "call-1")
        auto.ingest(self.state, payload)
        self.enqueue("subagentStop", CHILD)
        self.tick()
        task = self.tasks()[0]
        self.assertEqual((task["trace_id"], task["span_id"], task["route"]), (TRACE, CHILD, "child"))
        captured = auto.entries_for_snapshot(self.state / "tasks" / task["id"])
        self.assertEqual(next(span for span, _, _ in captured if span["spanId"] == CHILD)["parentSpanId"], MAIN)

    def test_nested_context_cannot_masquerade_as_main_and_names_must_match(self):
        entries = list(flatten(self.payload(nested=True)))
        event = {"event": "agentStop", "payload": {"traceparent": f"00-{TRACE}-{CHILD}-01"}}
        with self.assertRaisesRegex(ValueError, "main/child"):
            auto.resolve(event, entries)
        event["event"] = "subagentStop"
        event["payload"]["traceparent"] = f"00-{TRACE}-{'f' * 16}-01"
        self.assertEqual(auto.resolve(event, entries)["span_id"], CHILD)
        root = next(span for span, _, _ in entries if span["spanId"] == CHILD)
        root["attributes"] = [item for item in root["attributes"] if item["key"] != "gen_ai.agent.name"]
        with self.assertRaisesRegex(ValueError, "target agent"):
            auto.resolve(event, entries)

    def test_parallel_same_name_children_are_not_merged_or_mixed(self):
        payload = self.payload(nested=True)
        spans = [span for span, _, _ in flatten(payload)]
        child = deepcopy(next(span for span in spans if span["spanId"] == CHILD))
        child.update(spanId="1" * 16)
        values = {item["key"]: item["value"]["stringValue"] for item in child["attributes"]}
        messages = json.loads(values["gen_ai.input.messages"])
        next(message for message in messages if message["role"] == "user")["parts"][0]["content"] = "SIBLING TASK"
        set_content(child, "gen_ai.input.messages", messages)
        tool = deepcopy(next(span for span in spans if span["spanId"] == "f" * 16))
        tool.update(spanId="2" * 16, parentSpanId="1" * 16)
        payload["resourceSpans"][0]["scopeSpans"][0]["spans"].extend([child, tool])
        auto.ingest(self.state, payload)
        self.enqueue("subagentStop", CHILD)
        self.enqueue("subagentStop", "1" * 16, timestamp=2)
        for task in self.tasks():
            auto.process_task(self.state, task, self.config)
        tasks = self.tasks()
        self.assertEqual([task["status"] for task in tasks], ["ready", "ready"])
        self.assertNotEqual(tasks[0]["invocation_key"], tasks[1]["invocation_key"])
        sample = invocation_sample(list(flatten(payload)), CHILD, self.policy)
        self.assertNotIn("SIBLING TASK", json.dumps(sample))

    def test_current_invocation_does_not_require_spans_for_previous_turn_history(self):
        entries = list(flatten(self.payload()))
        root = entries[0][0]
        attributes = {item["key"]: item["value"]["stringValue"] for item in root["attributes"]}
        current = json.loads(attributes["gen_ai.input.messages"])
        history = [
            {"role": "assistant", "parts": [
                {"type": "tool_call", "id": "old-call", "name": "old", "arguments": {}},
            ]},
            {"role": "tool", "parts": [
                {"type": "tool_call_response", "id": "old-call", "response": "old result"},
            ]},
        ]
        set_content(root, "gen_ai.input.messages", [current[0], *history, *current[1:]])
        self.assertTrue(completeness(entries, self.policy, MAIN)["complete"])
        self.assertIn("tool_spans_missing", completeness(entries[:1], self.policy, MAIN)["missing"])

    def test_approval_and_remote_group_mismatch_precede_submission(self):
        for key in ("allow_content", "allow_upload_content", "allow_evaluate"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "authorized"):
                auto.authorized({**self.config, key: False})
        with self.assertRaisesRegex(ValueError, "Configuration changed"):
            auto.authorized({**self.config, "model": "another-judge"})
        self.policy_file.write_text("Changed policy", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Policy changed"):
            auto.authorized(self.config)
        client = MagicMock()
        client.evals.retrieve.return_value.model_dump.return_value = auto.evaluation_payload("wrong")
        with self.assertRaisesRegex(ValueError, "Remote evaluation"):
            auto.check_group(client, "eval", "main", "judge")
        client.evals.runs.create.assert_not_called()

    def test_child_submission_is_single_inline_sample_and_never_uploads_parent_trace(self):
        auto.ingest(self.state, self.payload(nested=True))
        self.enqueue("subagentStop", CHILD)
        self.tick()
        project, client = self.cloud("child")
        with patch("scripts.auto_evaluate.get_cloud_client", return_value=(MagicMock(), project)), \
                patch("scripts.auto_evaluate.upload") as upload:
            self.tick()
        upload.assert_not_called()
        task = self.tasks()[0]
        self.assertEqual(task["status"], "submitted")
        submitted = client.evals.runs.create.call_args.kwargs
        self.assertEqual(submitted["eval_id"], "eval-child")
        samples = submitted["data_source"]["source"]["content"]
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]["item"]["span_id"], CHILD)
        self.assertNotIn("Add unit tests", json.dumps(samples))

    def test_main_upload_is_verified_before_native_trace_submission(self):
        auto.ingest(self.state, self.payload())
        self.enqueue()
        self.tick()
        project, client = self.cloud("main")
        with patch("scripts.auto_evaluate.upload") as export, \
                patch("scripts.auto_evaluate.get_cloud_client", return_value=(MagicMock(), project)), \
                patch("scripts.auto_evaluate.require_connection"), \
                patch("scripts.auto_evaluate.verify_ingestion", side_effect=[(False, 0), (True, 2)]):
            self.tick()
            export.assert_called_once()
            self.assertTrue(export.call_args.args[0].invocation_scope)
            self.assertEqual(self.tasks()[0]["status"], "waiting_ingestion")
            for expected in ("waiting_ingestion", "submitted"):
                with auto.database(self.state) as connection:
                    connection.execute("UPDATE tasks SET next_at=0")
                self.tick()
                self.assertEqual(self.tasks()[0]["status"], expected)
        self.assertEqual(client.evals.runs.create.call_args.kwargs["data_source"], {
            "type": "azure_ai_traces", "trace_ids": [TRACE], "lookback_hours": 24,
        })

    def test_uncertain_submission_is_not_retried_and_can_reconcile_by_saved_request_name(self):
        auto.ingest(self.state, self.payload(nested=True))
        self.enqueue("subagentStop", CHILD)
        self.tick()
        project, client = self.cloud("child")
        client.evals.runs.create.side_effect = TimeoutError("PRIVATE CLOUD RESPONSE")
        with patch("scripts.auto_evaluate.get_cloud_client", return_value=(MagicMock(), project)), \
                redirect_stderr(StringIO()) as errors:
            self.tick()
            self.assertFalse(self.tick())
            task = self.tasks()[0]
            self.assertEqual(task["status"], "needs_reconciliation")
            with self.assertRaisesRegex(ValueError, "Only failed"):
                auto.retry(self.state, task["id"])
            client.evals.runs.list.return_value = [
                Namespace(id="recovered", name="copilot-auto-" + task["id"], status="queued"),
            ]
            auto.reconcile(self.state, task["id"])
        self.assertNotIn("PRIVATE", errors.getvalue())
        client.evals.runs.create.assert_called_once()
        self.assertEqual(self.tasks()[0]["status"], "submitted")

    def test_completed_cloud_run_is_not_automatically_a_pass(self):
        task = {"trace_id": TRACE, "span_id": CHILD, "route": "child"}
        report = {"run": {"status": "completed"}, "items": [{
            "datasource_item": {"trace_id": TRACE, "span_id": CHILD},
            "results": [{"name": "task_adherence", "passed": False}],
        }]}
        self.assertEqual(auto.result_verdict(report, task, 2), "not_passed")
        report["items"][0]["datasource_item"].pop("span_id")
        with self.assertRaisesRegex(auto.UnscorableError, "attribution"):
            auto.result_verdict(report, task, 2)
        task.update(route="main", span_id=MAIN)
        self.assertEqual(auto.result_verdict(report, task, 1), "not_passed")
        with self.assertRaisesRegex(auto.UnscorableError, "attribution"):
            auto.result_verdict(report, task, 2)
        report["run"]["result_counts"] = {"errored": 1}
        with self.assertRaisesRegex(auto.UnscorableError, "evaluator_returned_errors"):
            auto.result_verdict(report, task, 1)

    def test_polling_after_restart_only_reads_existing_run(self):
        auto.ingest(self.state, self.payload(nested=True))
        self.enqueue("subagentStop", CHILD)
        self.tick()
        task = self.tasks()[0]
        directory = self.state / "tasks" / task["id"]
        auto.save(directory / "run.json", {
            "endpoint": ENDPOINT, "eval_id": "eval-child", "run_id": "existing",
        })
        auto.update(self.state, task["id"], "submitted")

        def fetched(record, destination, write_record):
            self.assertEqual(json.loads(record.read_text())["run_id"], "existing")
            write_record(destination, {"run": {"status": "completed"}, "items": [{
                "datasource_item": {"trace_id": TRACE, "span_id": CHILD},
                "results": [{"name": "task_adherence", "passed": True}],
            }]})
            return 0

        with patch("scripts.auto_evaluate.fetch_results", side_effect=fetched), \
                patch("scripts.auto_evaluate.get_cloud_client") as auth:
            self.tick()
        auth.assert_not_called()
        self.assertEqual(self.tasks()[0]["verdict"], "passed")

    def test_read_retries_are_bounded_and_do_not_create_new_runs(self):
        auto.ingest(self.state, self.payload(nested=True))
        self.enqueue("subagentStop", CHILD)
        self.tick()
        task = self.tasks()[0]
        auto.update(self.state, task["id"], "submitted")
        auto.save(self.state / "tasks" / task["id"] / "run.json", {
            "endpoint": ENDPOINT, "eval_id": "eval-child", "run_id": "existing",
        })
        with patch("scripts.auto_evaluate.fetch_results", side_effect=OSError("PRIVATE")), \
                patch("scripts.auto_evaluate.get_cloud_client") as auth, redirect_stderr(StringIO()):
            for attempt in range(3):
                with auto.database(self.state) as connection:
                    connection.execute("UPDATE tasks SET next_at=0")
                self.tick()
                current = self.tasks()[0]
                self.assertEqual(current["attempts"], attempt + 1)
                self.assertEqual(current["status"], "submitted" if attempt < 2 else "failed")
        auth.assert_not_called()
        with self.assertRaisesRegex(ValueError, "three attempts"):
            auto.retry(self.state, task["id"])

    def test_uncertain_upload_reconciles_only_after_storage_confirmation(self):
        auto.ingest(self.state, self.payload())
        self.enqueue()
        self.tick()
        task = self.tasks()[0]
        auto.update(self.state, task["id"], "needs_reconciliation")
        auto.save(self.state / "tasks" / task["id"] / "upload.json", {
            "project_endpoint": ENDPOINT, "trace_id": TRACE, "uploaded": False,
            "application_insights_resource_id": RESOURCE,
        })
        with patch("scripts.auto_evaluate.get_cloud_client", return_value=(MagicMock(), MagicMock())), \
                patch("scripts.auto_evaluate.require_connection"), \
                patch("scripts.auto_evaluate.verify_ingestion", side_effect=[(False, 1), (True, 2)]), \
                patch("scripts.auto_evaluate.upload") as upload:
            with self.assertRaisesRegex(ValueError, "not fully confirmed"):
                auto.reconcile(self.state, task["id"])
            self.assertEqual(self.tasks()[0]["status"], "needs_reconciliation")
            auto.reconcile(self.state, task["id"])
        upload.assert_not_called()
        self.assertEqual(self.tasks()[0]["status"], "waiting_ingestion")

    def test_changed_task_snapshot_prevents_upload(self):
        auto.ingest(self.state, self.payload())
        self.enqueue()
        self.tick()
        changed = {**self.config, "sessions": [SESSION, "87654321-4321-4321-8321-cba987654321"]}
        changed["version"] = auto.digest({key: value for key, value in changed.items() if key != "version"})
        with patch("scripts.auto_evaluate.upload") as upload, redirect_stderr(StringIO()):
            auto.tick(self.state, changed)
        upload.assert_not_called()
        self.assertEqual(self.tasks()[0]["status"], "failed")

    def test_concurrent_worker_is_rejected_and_capture_conflicts_are_explicit(self):
        with auto.worker_lock(self.state):
            with self.assertRaisesRegex(ValueError, "Another worker"):
                with auto.worker_lock(self.state):
                    self.fail("Second worker acquired lock")
        payload = self.payload()
        auto.ingest(self.state, payload)
        for span, _, _ in flatten(payload):
            span["endTimeUnixNano"] = str(int(span["endTimeUnixNano"]) + 1)
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            auto.ingest(self.state, payload)

    def test_real_hook_subprocess_uses_opt_in_state_without_cloud_dependencies(self):
        environment = {**os.environ, "FOUNDRY_EVAL_STATE": str(self.state),
                       "COPILOT_TRACEPARENT": f"00-{TRACE}-{MAIN}-01"}
        process = subprocess.run(
            [sys.executable, "-m", "scripts.auto_evaluate", "hook", "agentStop"],
            input=json.dumps({"sessionId": SESSION, "timestamp": 100, "response": "PRIVATE" * 20000}),
            text=True, capture_output=True, check=True, env=environment,
        )
        self.assertEqual(process.stdout.strip(), "{}")
        self.assertNotIn("PRIVATE", process.stdout + process.stderr)
        self.assertEqual(self.tasks()[0]["status"], "waiting_trace")

    def test_configuration_defaults_enable_content_upload_and_billable_evaluation_with_opt_outs(self):
        config = Path(self.state.parent) / "main.json"
        auto.save(config, {
            "endpoint": ENDPOINT, "agent_name": auto.AGENT, "eval_id": "eval-main",
            "model": "judge", "application_insights_resource_id": RESOURCE,
        })
        cases = (
            ([], (True, True, True)),
            (["--allow-evaluate"], (True, True, True)),
            (["--no-allow-evaluate"], (True, True, False)),
            (["--no-allow-upload-content"], (True, False, True)),
            (["--no-allow-content", "--no-allow-upload-content"], (False, False, True)),
            (["--no-allow-content", "--no-allow-upload-content", "--no-allow-evaluate"],
             (False, False, False)),
            (["--allow-content", "--allow-upload-content", "--allow-evaluate"], (True, True, True)),
        )
        for index, (flags, expected) in enumerate(cases):
            with self.subTest(flags=flags):
                state = self.state.parent / f"new-{index}"
                with patch("scripts.auto_evaluate.get_cloud_client") as auth, redirect_stdout(StringIO()):
                    auto.main([
                        "--state", str(state), "configure",
                        "--main-config", str(config), "--policy-file", str(self.policy_file),
                        "--session-id", SESSION, *flags,
                    ])
                auth.assert_not_called()
                stored = auto.configuration(state)
                self.assertEqual(
                    tuple(stored[key] for key in ("allow_content", "allow_upload_content", "allow_evaluate")),
                    expected,
                )
                if all(expected):
                    self.assertEqual(auto.authorized(stored), stored)
                else:
                    with self.assertRaisesRegex(ValueError, "authorized"):
                        auto.authorized(stored)

        rejected = self.state.parent / "invalid"
        with patch("scripts.auto_evaluate.get_cloud_client") as auth:
            with self.assertRaisesRegex(ValueError, "upload requires content capture"):
                auto.main([
                    "--state", str(rejected), "configure",
                    "--main-config", str(config), "--policy-file", str(self.policy_file),
                    "--session-id", SESSION, "--no-allow-content",
                ])
            auth.assert_not_called()
        self.assertFalse((rejected / "config.json").exists())

    @unittest.skipUnless(shutil.which("openssl"), "Local TLS smoke test requires openssl")
    def test_https_receiver_doctor_and_queue_integration(self):
        cert, key = self.state / "cert.pem", self.state / "key.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost",
             "-addext", "subjectAltName=IP:127.0.0.1"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        handler = make_handler(
            self.state / "capture.jsonl", self.policy,
            on_trace=lambda payload: auto.ingest(self.state, payload),
            on_error=lambda code: auto.diagnostic(self.state, code),
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            server.socket = context.wrap_socket(server.socket, server_side=True)
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                args = Namespace(state=self.state, port=server.server_port, ca=cert)
                with redirect_stdout(StringIO()) as output:
                    auto.doctor(args)
                self.assertIn("HTTPS receiver checked", output.getvalue())
                request = Request(
                    f"https://127.0.0.1:{server.server_port}/v1/traces",
                    data=json.dumps(self.payload()).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with urlopen(request, context=ssl.create_default_context(cafile=str(cert))) as response:
                    self.assertEqual(response.status, 200)
                self.enqueue()
                self.tick()
                self.assertEqual(self.tasks()[0]["status"], "ready")
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
