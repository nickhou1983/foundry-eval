"""Read-only, authenticated dashboard for the ACA evaluation worker."""

from collections import Counter
from contextlib import closing
import hmac
import http.client
import json
import math
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import parse_qs, urlsplit


PAGE_SIZE = 30
MAX_REPORT_BYTES = 8 * 1024 * 1024
ANALYSIS_LIMIT = 12
ANALYSIS_REPORT_BYTES = 1024 * 1024
ASSETS = {
    "/dashboard": ("index.html", "text/html"),
    "/dashboard/": ("index.html", "text/html"),
    "/dashboard/dashboard.css": ("dashboard.css", "text/css"),
    "/dashboard/dashboard.js": ("dashboard.js", "text/javascript"),
}
STATIC = Path(__file__).with_name("dashboard_assets")
TASK_ID = re.compile(r"[0-9a-f]{64}")
EVAL_ID = re.compile(r"eval_[a-zA-Z0-9]+")
RUN_ID = re.compile(r"evalrun_[a-zA-Z0-9]+")
TERMINAL_ISSUES = ("failed", "unscorable", "needs_reconciliation")
BUCKET_SQL = """
    CASE WHEN status = 'completed' AND verdict IN ('passed', 'not_passed') THEN verdict
         WHEN status = 'completed' THEN 'unscorable'
         WHEN status IN ('failed', 'unscorable', 'needs_reconciliation', 'ignored') THEN status
         ELSE 'pending' END
"""
BUCKETS = ("passed", "not_passed", *TERMINAL_ISSUES, "ignored", "pending")
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                               "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def _text(value, limit=4000):
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    return value if len(value) <= limit else value[:limit] + "..."


def _number(value):
    return value if type(value) in (int, float) and abs(value) <= 1e100 and math.isfinite(value) else None


def _metrics(report, task):
    items = report.get("items")
    if not isinstance(items, list):
        return "invalid", []
    matched = []
    for item in items:
        if not isinstance(item, dict):
            continue
        source = item.get("datasource_item")
        if isinstance(source, dict):
            source = source.get("item", source)
        if not isinstance(source, dict) or not task["trace_id"] or source.get("trace_id") != task["trace_id"]:
            continue
        span_id = source.get("span_id")
        if (span_id and span_id == task["span_id"]) or (
            not span_id and task["route"] == "main" and task["status"] == "completed"
        ):
            matched.append(item)
    if len(matched) != 1:
        return "not_attributed", []
    return _metric_rows(matched[0].get("results"))


def _metric_rows(results):
    if not isinstance(results, list):
        return "invalid", []
    metrics = []
    for result in results:
        if not isinstance(result, dict) or not _text(result.get("name"), 120):
            return "invalid", []
        name = _text(result["name"], 120)
        metric = _text(result.get("metric"), 120) or name
        passed = result.get("passed")
        sample = result.get("sample")
        if result.get("error") or result.get("status") in ("error", "failed") or (
            isinstance(sample, dict) and sample.get("error")
        ):
            outcome = "error"
        else:
            outcome = "passed" if passed is True else "not_passed" if passed is False else "not_scored"
        metrics.append({
            "name": name, "metric": metric, "primary": name == metric, "outcome": outcome,
            "score": _number(result.get("score")), "threshold": _number(result.get("threshold")),
            "reason": _text(result.get("reason")),
        })
    order = {"not_passed": 0, "error": 1, "not_scored": 2, "passed": 3}
    metrics.sort(key=lambda result: (not result["primary"], order[result["outcome"]]))
    return "available", metrics


class HistoryUnavailable(Exception):
    """The historical report service could not provide a verified response."""


class FoundryHistory:
    def __init__(self, endpoint, main_eval_id, child_eval_id, manifest):
        project = urlsplit(endpoint)
        if (project.scheme != "https"
                or not re.fullmatch(r"[a-z0-9-]+\.services\.ai\.azure\.com", project.netloc)
                or not re.fullmatch(r"/api/projects/[a-zA-Z0-9_-]+/?", project.path)
                or project.query or project.fragment):
            raise ValueError("Invalid Foundry dashboard history endpoint")
        self.host = project.hostname
        self.base_path = project.path.rstrip("/") + "/openai/v1"
        self.groups = {"main": main_eval_id, "child": child_eval_id}
        if any(not isinstance(value, str) or not EVAL_ID.fullmatch(value) for value in self.groups.values()):
            raise ValueError("Invalid Foundry dashboard history evaluation IDs")
        records = json.loads(manifest)
        if not isinstance(records, list) or not 1 <= len(records) <= 50:
            raise ValueError("Expected 1 to 50 Foundry dashboard history records")
        self.records = {}
        for record in records:
            if not isinstance(record, dict):
                raise ValueError("Invalid Foundry dashboard history record")
            run_id, route, outcome, updated = (record.get(field) for field in ("run_id", "route", "outcome", "updated"))
            if (not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id) or run_id in self.records
                    or route not in ("main", "child") or outcome not in ("passed", "not_passed")
                    or _number(updated) is None or not 0 <= updated <= 253402300799):
                raise ValueError("Invalid Foundry dashboard history record")
            self.records[run_id] = {"id": run_id, "route": route, "outcome": outcome, "updated": updated}

    def _output_items(self, eval_id, run_id):
        from azure.core.exceptions import AzureError
        from azure.identity import ManagedIdentityCredential

        conn = http.client.HTTPSConnection(self.host, timeout=12)
        try:
            with ManagedIdentityCredential() as credential:
                token = credential.get_token("https://ai.azure.com/.default").token
            conn.request(
                "GET", f"{self.base_path}/evals/{eval_id}/runs/{run_id}/output_items?limit=2",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
            response = conn.getresponse()
            if response.status != 200:
                raise HistoryUnavailable(f"Foundry returned HTTP {response.status}")
            data = response.read(MAX_REPORT_BYTES + 1)
            if len(data) > MAX_REPORT_BYTES:
                raise HistoryUnavailable("Foundry history report exceeds the size limit")
            return json.loads(data)
        except (AzureError, OSError, http.client.HTTPException, ValueError, RecursionError) as error:
            raise HistoryUnavailable(type(error).__name__) from None
        finally:
            conn.close()

    def detail(self, run_id):
        task = self.records.get(run_id)
        if task is None:
            return None
        eval_id = self.groups[task["route"]]
        page = self._output_items(eval_id, run_id)
        items = page.get("data") if isinstance(page, dict) else None
        if not isinstance(items, list) or len(items) != 1 or page.get("has_more"):
            return {"task": task, "evidence": "not_attributed", "metrics": [], "historical": True}
        item = items[0]
        if not isinstance(item, dict) or item.get("eval_id") != eval_id or item.get("run_id") != run_id:
            return {"task": task, "evidence": "not_attributed", "metrics": [], "historical": True}
        evidence, metrics = _metric_rows(item.get("results"))
        return {"task": task, "evidence": evidence, "metrics": metrics, "historical": True}


class Dashboard:
    def __init__(self, state, token, history=None):
        self.state = Path(state).resolve()
        self.token = token.encode("utf-8")
        self.history = history

    def _connect(self):
        connection = sqlite3.connect((self.state / "queue.sqlite3").as_uri() + "?mode=ro", uri=True, timeout=2)
        connection.row_factory = sqlite3.Row
        return connection

    def _read_metrics(self, task, max_bytes=MAX_REPORT_BYTES):
        if not TASK_ID.fullmatch(task["id"]):
            return "invalid", []
        try:
            with (self.state / "tasks" / task["id"] / "results.json").open("rb") as stream:
                data = stream.read(max_bytes + 1)
        except FileNotFoundError:
            return "missing", []
        if len(data) > max_bytes:
            return "too_large", []
        try:
            report = json.loads(data)
        except (ValueError, RecursionError):
            return "invalid", []
        return _metrics(report, task) if isinstance(report, dict) else ("invalid", [])

    def overview(self, route, bucket, page):
        route_sql = " WHERE route = ?" if route else ""
        route_args = (route,) if route else ()
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            counts = dict.fromkeys(BUCKETS, 0)
            counts.update(db.execute(
                f"SELECT {BUCKET_SQL} AS outcome, COUNT(*) FROM tasks{route_sql} GROUP BY outcome", route_args,
            ))
            conditions = ["route = ?"] if route else []
            if bucket:
                conditions.append(f"({BUCKET_SQL}) = ?")
            where = " WHERE " + " AND ".join(conditions) if conditions else ""
            params = route_args + ((bucket,) if bucket else ())
            rows = db.execute(
                f"SELECT id, route, status, verdict, updated, {BUCKET_SQL} AS outcome FROM tasks{where} "
                "ORDER BY updated DESC, id DESC LIMIT ? OFFSET ?", (*params, PAGE_SIZE + 1, page * PAGE_SIZE),
            ).fetchall()
            issue_where = " AND route = ?" if route else ""
            issues = db.execute(
                "SELECT reason, COUNT(*) AS count FROM tasks WHERE "
                "status IN ('failed', 'unscorable', 'needs_reconciliation') AND reason IS NOT NULL"
                f"{issue_where} GROUP BY reason ORDER BY count DESC, reason LIMIT 5", route_args,
            ).fetchall()
            recent = db.execute(
                "SELECT id, route, status, trace_id, span_id FROM tasks "
                "WHERE status = 'completed' AND verdict = 'not_passed'"
                f"{issue_where} ORDER BY updated DESC, id DESC LIMIT ?", (*route_args, ANALYSIS_LIMIT),
            ).fetchall()
        missed = Counter()
        analyzed = 0
        for task in recent:
            evidence, metrics = self._read_metrics(task, ANALYSIS_REPORT_BYTES)
            if evidence == "available" and metrics:
                analyzed += 1
                missed.update({metric["name"] for metric in metrics
                               if metric["primary"] and metric["outcome"] == "not_passed"})
        return {
            "counts": counts, "tasks": [dict(row) for row in rows[:PAGE_SIZE]], "has_more": len(rows) > PAGE_SIZE,
            "issues": [{"reason": _text(row["reason"], 320), "count": row["count"]} for row in issues],
            "analysis": {"sampled": len(recent), "analyzed": analyzed, "metrics": [
                {"name": name, "count": count} for name, count in sorted(missed.items(), key=lambda pair: (-pair[1], pair[0]))[:5]
            ]},
            "history": [record for record in self.history.records.values() if not route or record["route"] == route]
            if self.history is not None else [],
        }

    def detail(self, task_id):
        with closing(self._connect()) as db:
            row = db.execute(
                f"SELECT id, route, status, verdict, updated, reason, attempts, trace_id, span_id, "
                f"{BUCKET_SQL} AS outcome FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
        if row is None:
            return None
        task = dict(row)
        task["reason"] = _text(task["reason"])
        evidence, metrics = self._read_metrics(task)
        task.pop("trace_id")
        task.pop("span_id")
        return {"task": task, "evidence": evidence, "metrics": metrics}

    def handle(self, request, path, query):
        def send(status, value, mime="application/json", headers=None):
            body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode() if mime == "application/json" else value
            request.send_response(status)
            request.send_header("Content-Type", mime + "; charset=utf-8")
            request.send_header("Content-Length", str(len(body)))
            for name, value in (HEADERS | (headers or {})).items():
                request.send_header(name, value)
            request.end_headers()
            request.wfile.write(body)

        if path in ASSETS:
            filename, mime = ASSETS[path]
            try:
                body = (STATIC / filename).read_bytes()
            except OSError as error:
                print(f"dashboard: asset unavailable ({type(error).__name__})", file=sys.stderr)
                send(500, {"error": "dashboard_asset_unavailable"})
            else:
                send(200, body, mime)
            return
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer ") or not hmac.compare_digest(header[7:].encode(), self.token):
            send(401, {"error": "unauthorized"}, headers={"WWW-Authenticate": "Bearer"})
            return
        try:
            if path == "/dashboard/api/tasks":
                try:
                    filters = parse_qs(query, keep_blank_values=True, max_num_fields=3)
                    if any(len(values) != 1 or key not in {"route", "outcome", "page"}
                           for key, values in filters.items()):
                        raise ValueError
                    route = filters.get("route", [""])[0]
                    bucket = filters.get("outcome", [""])[0]
                    page = int(filters.get("page", ["0"])[0])
                    if route not in ("", "main", "child") or bucket not in ("", *BUCKETS) or not 0 <= page <= 10000:
                        raise ValueError
                except ValueError:
                    send(400, {"error": "invalid_filters"})
                    return
                send(200, self.overview(route, bucket, page))
                return
            task_id = path.removeprefix("/dashboard/api/tasks/")
            if path.startswith("/dashboard/api/tasks/") and TASK_ID.fullmatch(task_id):
                result = self.detail(task_id)
                if result is not None:
                    send(200, result)
                    return
            run_id = path.removeprefix("/dashboard/api/history/")
            if self.history is not None and path.startswith("/dashboard/api/history/") and RUN_ID.fullmatch(run_id):
                result = self.history.detail(run_id)
                if result is not None:
                    send(200, result)
                    return
        except HistoryUnavailable as error:
            print(f"dashboard: history unavailable ({error})", file=sys.stderr)
            send(502, {"error": "foundry_history_unavailable"})
            return
        except (OSError, sqlite3.Error) as error:
            print(f"dashboard: state unavailable ({type(error).__name__})", file=sys.stderr)
            send(503, {"error": "evaluation_state_unavailable"})
            return
        send(404, {"error": "not_found"})
