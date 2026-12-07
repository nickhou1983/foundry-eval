import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from scripts.evaluate import (
    cloud_payloads, equal_json, fetch_results, load_samples, score_sample, submit,
)


class EvaluationTests(unittest.TestCase):
    def test_exact_json_shape_and_types(self):
        sample = {"expected_json": {"result": 6}, "response": '{"result":6.0}'}
        self.assertTrue(score_sample(sample)["passed"])
        for response in (
            '```json\n{"result":6}\n```',
            '{"result":6,"extra":true}',
            '{"result":"6"}',
        ):
            with self.subTest(response=response):
                self.assertFalse(score_sample({**sample, "response": response})["passed"])
        self.assertFalse(equal_json({"flag": 0}, {"flag": False}))
        self.assertFalse(equal_json({"count": True}, {"count": 1}))

    def test_demo_has_intentional_failures(self):
        root = Path(__file__).resolve().parents[1]
        samples = load_samples(root / "data/cases.jsonl", root / "data/demo-responses.jsonl")
        passed = [(row["case_id"], row["client"]) for row in samples if score_sample(row)["passed"]]
        self.assertEqual(passed, [
            ("even-sum", "cli"), ("empty-average", "app"), ("telemetry-unit", "cli"),
        ])

    def test_invalid_and_duplicate_inputs_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            cases = Path(directory) / "cases.jsonl"
            responses = Path(directory) / "responses.jsonl"
            cases.write_text(json.dumps({
                "case_id": "a", "query": "q", "ground_truth": "g",
                "expected_behavior": "e", "expected_json": {"result": 1},
            }) + "\n", encoding="utf-8")
            row = {"case_id": "a", "client": "cli", "response": "{}", "synthetic": False}
            for content in (
                "", "{broken",
                json.dumps({**row, "case_id": "unknown"}),
                json.dumps({**row, "synthetic": "false"}),
                json.dumps(row) + "\n" + json.dumps(row),
            ):
                with self.subTest(content=content):
                    responses.write_text(content, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_samples(cases, responses)

    def test_cloud_mappings_and_inline_item_wrapper(self):
        sample = {
            "case_id": "a", "client": "cli", "synthetic": False,
            "query": "q", "response": "r", "ground_truth": "g",
            "expected_behavior": "e", "expected_json": {"result": 1},
        }
        evaluation, run = cloud_payloads([sample], "judge-deployment")
        self.assertEqual(run["data_source"]["source"]["content"], [
            {"item": {key: value for key, value in sample.items() if key != "expected_json"}},
        ])
        for criterion in evaluation["testing_criteria"]:
            self.assertEqual(criterion["initialization_parameters"], {"model": "judge-deployment"})
            self.assertEqual(criterion["data_mapping"]["response"], "{{item.response}}")

    def test_submission_persists_remote_ids(self):
        endpoint = "https://example.services.ai.azure.com/api/projects/demo"
        credential, project, client = MagicMock(), MagicMock(), MagicMock()
        project.get_openai_client.return_value.__enter__.return_value = client
        client.evals.create.return_value.id = "eval_1"
        client.evals.runs.create.return_value.id = "run_1"
        client.evals.runs.create.return_value.status = "queued"
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "record.json"
            with patch.dict("os.environ", {"AZURE_AI_PROJECT_ENDPOINT": endpoint}), \
                    patch("scripts.evaluate.get_cloud_client", return_value=(credential, project)):
                submit([], "judge", output)
            self.assertEqual(json.loads(output.read_text()), {
                "endpoint": endpoint, "eval_id": "eval_1",
                "run_id": "run_1", "status": "queued",
            })

    def test_results_do_not_treat_pending_or_failed_runs_as_success(self):
        endpoint = "https://example.services.ai.azure.com/api/projects/demo"
        credential, project, client = MagicMock(), MagicMock(), MagicMock()
        project.get_openai_client.return_value.__enter__.return_value = client
        run = client.evals.runs.retrieve.return_value
        with tempfile.TemporaryDirectory() as directory:
            record = Path(directory) / "record.json"
            output = Path(directory) / "results.json"
            record.write_text(json.dumps({
                "endpoint": endpoint, "eval_id": "eval_1", "run_id": "run_1",
            }))
            with patch.dict("os.environ", {"AZURE_AI_PROJECT_ENDPOINT": endpoint}), \
                    patch("scripts.evaluate.get_cloud_client", return_value=(credential, project)):
                run.status = "queued"
                run.model_dump.return_value = {"status": "queued"}
                self.assertEqual(fetch_results(record, output), 2)
                client.evals.runs.output_items.list.assert_not_called()
                run.status = "failed"
                run.model_dump.return_value = {"status": "failed"}
                with self.assertRaises(RuntimeError):
                    fetch_results(record, output)
                self.assertEqual(json.loads(output.read_text())["run"]["status"], "failed")
                run.status = "completed"
                run.model_dump.return_value = {"status": "completed"}
                item = MagicMock()
                item.model_dump.return_value = {"id": "item_1"}
                client.evals.runs.output_items.list.return_value = iter([item])
                self.assertEqual(fetch_results(record, output), 0)
                self.assertEqual(json.loads(output.read_text())["items"], [{"id": "item_1"}])


if __name__ == "__main__":
    unittest.main()
