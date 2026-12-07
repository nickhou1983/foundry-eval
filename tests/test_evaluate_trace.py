from argparse import Namespace
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from scripts.evaluate_trace import configure, run_evaluation, verify_ingestion


ENDPOINT = "https://demo.services.ai.azure.com/api/projects/test"
RESOURCE = "/subscriptions/demo/resourceGroups/rg/providers/Microsoft.Insights/components/appi"
TRACE_ID = "a" * 32


class TraceEvaluationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_configuration_creates_pending_registration_and_trace_evaluator_and_saves_ids(self):
        args = Namespace(
            allow_write=True, output=self.root / "config.json",
            application_insights_resource_id=RESOURCE, agent_name="unit-test-generator",
            otel_agent_id="unit-test-generator", model="judge",
        )
        project, client = MagicMock(), MagicMock()
        project.get_openai_client.return_value.__enter__.return_value = client
        client.evals.create.return_value.id = "eval-test"
        agent = Namespace(id="registration-1", definition=Namespace(otel_agent_id="unit-test-generator"))
        with patch.dict(os.environ, {"AZURE_AI_PROJECT_ENDPOINT": ENDPOINT}), \
                patch("scripts.evaluate_trace.get_cloud_client", return_value=(MagicMock(), project)), \
                patch("scripts.evaluate_trace.require_connection"), \
                patch("scripts.evaluate_trace.ensure_registration", return_value=agent), \
                redirect_stdout(StringIO()):
            configure(args)
        record = json.loads(args.output.read_text(encoding="utf-8"))
        self.assertEqual(record["eval_id"], "eval-test")
        self.assertEqual(record["association_status"], "pending-native-agent-id")
        payload = client.evals.create.call_args.kwargs
        self.assertEqual(payload["data_source_config"], {"type": "azure_ai_source", "scenario": "traces"})
        criterion = payload["testing_criteria"][0]
        self.assertEqual(criterion["evaluator_name"], "builtin.task_adherence")
        self.assertEqual(criterion["initialization_parameters"], {"deployment_name": "judge"})
        self.assertEqual(criterion["data_mapping"]["query"], "{{item.query}}")
        with patch("scripts.evaluate_trace.get_cloud_client") as auth:
            with self.assertRaisesRegex(ValueError, "already exists"):
                configure(args)
            auth.assert_not_called()

    def test_write_and_evaluation_guards_precede_authentication(self):
        with patch("scripts.evaluate_trace.get_cloud_client") as auth:
            for operation, args in (
                (configure, Namespace(allow_write=False)),
                (run_evaluation, Namespace(allow_evaluate=False)),
            ):
                with self.assertRaisesRegex(ValueError, "requires"):
                    operation(args)
            auth.assert_not_called()

    def test_ingestion_verification_requires_every_native_span_and_root_content(self):
        credential = MagicMock()
        credential.get_token.return_value.token = "dummy-token"
        columns = [{"name": key} for key in ("span_id", "operation", "input_present", "output_present")]
        for rows, expected in (
            ([["b" * 16, "invoke_agent", True, True]], False),
            ([["b" * 16, "invoke_agent", False, True], ["c" * 16, "chat", True, True]], False),
            ([["b" * 16, "invoke_agent", True, True], ["c" * 16, "chat", True, True]], True),
        ):
            with self.subTest(expected=expected):
                result = {"tables": [{"columns": columns, "rows": rows}]}
                response = BytesIO(json.dumps(result).encode())
                with patch("urllib.request.urlopen", return_value=response) as request:
                    stored, count = verify_ingestion(
                        credential, RESOURCE, TRACE_ID, {"b" * 16, "c" * 16},
                    )
                self.assertEqual(stored, expected)
                self.assertEqual(count, len(rows))
                query = json.loads(request.call_args.args[0].data)["query"]
                self.assertIn(TRACE_ID, query)
                self.assertIn("project span_id", query)

    def test_run_uses_one_verified_native_trace_and_refuses_duplicate_submission(self):
        config = self.root / "config.json"
        upload = self.root / "upload.json"
        config.write_text(json.dumps({
            "endpoint": ENDPOINT, "eval_id": "eval-test", "agent_name": "unit-test-generator",
            "application_insights_resource_id": RESOURCE,
        }), encoding="utf-8")
        upload.write_text(json.dumps({
            "project_endpoint": ENDPOINT, "trace_id": TRACE_ID,
            "uploaded": True, "content_capture": "reviewed-content",
        }), encoding="utf-8")
        args = Namespace(
            allow_evaluate=True, config=config, upload_record=upload,
            output=self.root / "run.json", policy_file=self.root / "test.agent.md",
            input=self.root / "traces.jsonl", ingestion_timeout=0,
        )
        project, client = MagicMock(), MagicMock()
        project.get_openai_client.return_value.__enter__.return_value = client
        client.evals.runs.create.return_value = Namespace(id="run-1", status="queued")
        with patch.dict(os.environ, {"AZURE_AI_PROJECT_ENDPOINT": ENDPOINT}), \
                patch("scripts.evaluate_trace.get_cloud_client", return_value=(MagicMock(), project)), \
                patch("scripts.evaluate_trace.require_connection"), \
                patch("scripts.evaluate_trace.read_policy"), \
                patch("scripts.evaluate_trace.load_trace", return_value=(None, [({"spanId": "b" * 16}, {}, {})])), \
                patch("scripts.evaluate_trace.trace_record"), \
                patch("scripts.evaluate_trace.verify_ingestion", side_effect=[(False, 0), (True, 1)]), \
                redirect_stdout(StringIO()):
            with self.assertRaisesRegex(TimeoutError, "no evaluation run submitted"):
                run_evaluation(args)
            client.evals.runs.create.assert_not_called()
            run_evaluation(args)
        payload = client.evals.runs.create.call_args.kwargs
        self.assertEqual(payload["data_source"], {
            "type": "azure_ai_traces", "trace_ids": [TRACE_ID], "lookback_hours": 24,
        })
        self.assertTrue(json.loads(upload.read_text(encoding="utf-8"))["ingestion_verified"])
        self.assertEqual(json.loads(args.output.read_text(encoding="utf-8"))["run_id"], "run-1")
        with patch("scripts.evaluate_trace.get_cloud_client") as auth:
            with self.assertRaisesRegex(ValueError, "already exists"):
                run_evaluation(args)
            auth.assert_not_called()


if __name__ == "__main__":
    unittest.main()
