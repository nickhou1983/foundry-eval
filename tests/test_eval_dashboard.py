import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from scripts.auto_evaluate import database, save
from scripts.eval_dashboard import Dashboard, FoundryHistory, PAGE_SIZE
from scripts.external_agent import make_handler


class DashboardTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "state"
        self.dashboard = Dashboard(self.state, "dashboard-test-token")
        self.task("a", "completed", "not_passed")
        self.task("b", "completed", "passed", route="child")
        self.task("c", "unscorable", reason="cloud_invocation_attribution_unverified")
        self.task("d", "ignored")
        self.report("a", [
            {"datasource_item": {"trace_id": "trace", "span_id": "different"}, "results": [
                {"name": "unrelated", "reason": "do not reveal"},
            ]},
            {"datasource_item": {"item": {"trace_id": "trace", "span_id": "span", "query": "private input"}},
             "results": [
                 {"name": "task_adherence", "passed": False, "score": 2, "threshold": 3,
                  "reason": "Did not verify the requirement.", "sample": {"output": "private output"}},
                 {"name": "tool_use_quality", "metric": "tool_selection", "passed": False},
                 {"name": "task_completion", "passed": True, "score": 4},
             ]},
        ])

    def task(self, digit, status, verdict=None, *, route="main", reason=None, updated=1):
        task_id = digit * 64 if len(digit) == 1 else digit
        with database(self.state) as db:
            db.execute(
                "INSERT INTO tasks (id,event_id,session_id,status,route,trace_id,span_id,created,updated,verdict,reason) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, task_id, "private session", status, route, "trace", "span", 1, updated, verdict, reason),
            )
        return task_id

    def report(self, digit, items):
        save(self.state / "tasks" / (digit * 64) / "results.json", {"items": items})

    def test_summary_separates_quality_from_execution_and_bounds_pagination(self):
        for i in range(PAGE_SIZE + 1):
            self.task(f"{i:064x}", "waiting_trace", updated=i + 2)
        overview = self.dashboard.overview("main", "", 0)
        self.assertEqual(overview["counts"], {
            "passed": 0, "not_passed": 1, "failed": 0, "unscorable": 1,
            "needs_reconciliation": 0, "ignored": 1, "pending": PAGE_SIZE + 1,
        })
        self.assertEqual(len(overview["tasks"]), PAGE_SIZE)
        self.assertTrue(overview["has_more"])
        self.assertEqual(len(self.dashboard.overview("main", "", 1)["tasks"]), 4)
        filtered = self.dashboard.overview("main", "not_passed", 0)
        self.assertEqual([task["id"] for task in filtered["tasks"]], ["a" * 64])
        self.assertEqual(filtered["analysis"], {
            "sampled": 1, "analyzed": 1, "metrics": [{"name": "task_adherence", "count": 1}],
        })

    def test_detail_only_returns_attributed_evaluator_evidence(self):
        data = self.dashboard.detail("a" * 64)
        self.assertEqual(data["evidence"], "available")
        self.assertEqual(data["metrics"][0], {
            "name": "task_adherence", "metric": "task_adherence", "primary": True,
            "outcome": "not_passed", "score": 2, "threshold": 3, "reason": "Did not verify the requirement.",
        })
        self.assertFalse(data["metrics"][-1]["primary"])
        self.assertNotIn("private", json.dumps(data))
        self.assertEqual(self.dashboard.detail("b" * 64)["evidence"], "missing")
        source = {"trace_id": "trace"}
        self.report("b", [{"datasource_item": source, "results": []}])
        self.assertEqual(self.dashboard.detail("b" * 64)["evidence"], "not_attributed")
        source["span_id"] = "span"
        item = {"datasource_item": source, "results": []}
        self.report("b", [item, item])
        self.assertEqual(self.dashboard.detail("b" * 64)["metrics"], [])
        self.assertEqual(self.dashboard.detail("b" * 64)["evidence"], "not_attributed")

    def test_dashboard_token_does_not_grant_worker_access(self):
        worker_token = "worker-token-for-test-only-00000"
        handler = make_handler(
            self.state / "capture.jsonl", bearer_token=worker_token,
            on_status=lambda: {"worker": True}, dashboard=self.dashboard,
        )
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            client = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)

            def request(path, token=None):
                client.request("GET", path, headers={"Authorization": f"Bearer {token}"} if token else {})
                response = client.getresponse()
                return response.status, response.read(), dict(response.getheaders())

            try:
                status, page, headers = request("/dashboard")
                self.assertEqual(status, 200)
                self.assertNotIn(b"dashboard-test-token", page)
                self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
                self.assertEqual(request("/healthz")[0], 200)
                self.assertEqual(request("/dashboard/api/tasks")[0], 401)
                self.assertEqual(request("/dashboard/api/tasks", worker_token)[0], 401)
                self.assertEqual(request("/v1/status", "dashboard-test-token")[0], 401)
                self.assertEqual(request("/v1/status", worker_token)[0], 200)
                status, body, headers = request("/dashboard/api/tasks?route=main", "dashboard-test-token")
                self.assertEqual(status, 200)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(json.loads(body)["counts"]["not_passed"], 1)
                self.assertEqual(request("/dashboard/api/tasks?page=-1", "dashboard-test-token")[0], 400)
                self.assertEqual(request("/dashboard/api/tasks/%2e%2e", "dashboard-test-token")[0], 404)
            finally:
                client.close()
                server.shutdown()
                thread.join()

    def test_historical_detail_is_limited_to_verified_run_references(self):
        run = {"run_id": "evalrun_HISTORICAL", "route": "child", "outcome": "not_passed", "updated": 42}
        history = FoundryHistory(
            "https://example.services.ai.azure.com/api/projects/sample",
            "eval_MAIN", "eval_CHILD", json.dumps([run]),
        )
        self.dashboard.history = history
        self.assertEqual(self.dashboard.overview("main", "", 0)["history"], [])
        self.assertEqual(self.dashboard.overview("child", "", 0)["history"][0]["id"], run["run_id"])
        report = {"data": [{
            "run_id": run["run_id"], "eval_id": "eval_CHILD", "datasource_item": {"query": "private input"},
            "results": [{"name": "task_adherence", "passed": False, "reason": "A verified historical reason"}],
        }]}
        with patch.object(history, "_output_items", return_value=report) as query:
            self.assertIsNone(history.detail("evalrun_OTHER"))
            query.assert_not_called()
            detail = history.detail(run["run_id"])
            query.assert_called_once_with("eval_CHILD", run["run_id"])
            self.assertEqual(detail["evidence"], "available")
            self.assertTrue(detail["historical"])
            self.assertEqual(detail["metrics"][0]["reason"], "A verified historical reason")
            self.assertNotIn("private input", json.dumps(detail))
            report["data"][0]["eval_id"] = "eval_MAIN"
            self.assertEqual(history.detail(run["run_id"])["evidence"], "not_attributed")
