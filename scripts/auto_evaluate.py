"""Opt-in, external CLI hooks and a durable, foreground evaluation worker."""

import argparse
from contextlib import contextmanager
import hashlib
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import sys
from threading import Thread
import time
from types import SimpleNamespace
from uuid import UUID

from scripts.evaluate import ROOT, fetch_results, get_cloud_client
from scripts.evaluate_trace import evaluation_payload, verify_ingestion
from scripts.external_agent import (
    attribute_values, flatten, hex_id, load_trace, make_handler, require_connection, upload,
)
from scripts.trace_content import completeness, invocation_sample, read_policy


STATE = Path(os.environ.get("FOUNDRY_EVAL_STATE", str(ROOT / "results/auto-eval")))
AGENT = "unit-test-generator"
EVENTS = (
    "sessionStart", "userPromptSubmitted", "subagentStart", "agentStop",
    "subagentStop", "sessionEnd", "errorOccurred",
)
TERMINAL = ("completed", "failed", "unscorable", "ignored", "needs_reconciliation")
EVENT_FIELDS = ("sessionId", "timestamp", "agentId", "agentType", "agentName", "reason", "stopReason")


class AutomationError(ValueError):
    """A safe, actionable diagnostic authored by this module, never a payload."""


class UnscorableError(AutomationError):
    """A completed evaluation cannot be attributed or interpreted safely."""


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def private_directory(path):
    if path.resolve() in (Path("/"), Path.home(), ROOT, ROOT.parent):
        raise AutomationError("State must use a dedicated subdirectory")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)


def save(path, value, compact=False):
    private_directory(path.parent)
    temporary = path.with_suffix(path.suffix + ".tmp")
    descriptor = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=None if compact else 2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def configuration(state):
    return json.loads((state / "config.json").read_text(encoding="utf-8"))


def authorized(config):
    if not all(config.get(key) is True for key in ("allow_content", "allow_upload_content", "allow_evaluate")):
        raise AutomationError(
            "Content capture, content upload and billable evaluation must all be enabled and authorized"
        )
    if read_policy(config["policy_file"]).sha256 != config["policy_sha256"]:
        raise AutomationError("Policy changed; configure and authorize again")
    if config["version"] != digest({key: value for key, value in config.items() if key != "version"}):
        raise AutomationError("Configuration changed without explicit reconfiguration")
    if os.environ.get("AZURE_AI_PROJECT_ENDPOINT") != config["endpoint"]:
        raise AutomationError("Worker project endpoint differs from the authorized project")
    return config


@contextmanager
def database(state):
    private_directory(state)
    path = state / "queue.sqlite3"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(descriptor)
    path.chmod(0o600)
    connection = sqlite3.connect(path, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, event TEXT NOT NULL, payload TEXT NOT NULL,
                received REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS spans (
                trace_id TEXT NOT NULL, span_id TEXT NOT NULL, entry TEXT NOT NULL,
                PRIMARY KEY (trace_id, span_id)
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, event_id TEXT UNIQUE NOT NULL, session_id TEXT NOT NULL,
                status TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
                invocation_key TEXT UNIQUE, trace_id TEXT, span_id TEXT, route TEXT,
                reason TEXT, attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
                verdict TEXT
            );
            CREATE TABLE IF NOT EXISTS diagnostics (
                id INTEGER PRIMARY KEY, recorded REAL NOT NULL, code TEXT NOT NULL
            );
        """)
        yield connection
        connection.commit()
    finally:
        connection.close()


def update(state, task_id, status, reason=None, **fields):
    allowed = {"trace_id", "span_id", "route", "invocation_key", "attempts", "next_at", "verdict"}
    if fields.keys() - allowed:
        raise AutomationError("Unsupported task update")
    values = {"status": status, "reason": reason, "updated": time.time(), **fields}
    with database(state) as connection:
        connection.execute(
            "UPDATE tasks SET " + ", ".join(f"{key}=?" for key in values) + " WHERE id=?",
            [*values.values(), task_id],
        )


def diagnostic(state, code):
    with database(state) as connection:
        connection.execute("INSERT INTO diagnostics(recorded,code) VALUES (?,?)", (time.time(), code))


def trace_context(value):
    if not isinstance(value, str) or not re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}", value):
        raise AutomationError("Native hook trace context missing or unsupported")
    _, trace_id, span_id, _ = value.split("-")
    return hex_id(trace_id, 32, "traceId"), hex_id(span_id, 16, "spanId")


def enqueue(state, event, payload, traceparent=None):
    if event not in EVENTS:
        raise AutomationError("Unsupported hook event")
    config_path = state / "config.json"
    if not config_path.exists():
        return
    config = configuration(state)
    clean = {key: payload[key] for key in EVENT_FIELDS if key in payload}
    if (not isinstance(clean.get("sessionId"), str)
            or type(clean.get("timestamp")) is not int
            or any(not isinstance(value, str) or len(value) > 1024
                   for key, value in clean.items() if key != "timestamp")):
        raise AutomationError("Invalid lifecycle event metadata")
    if clean["sessionId"] not in config["sessions"]:
        return
    # Never retain arbitrary environment values, prompts, responses or transcript paths.
    if traceparent:
        trace_context(traceparent)
        clean["traceparent"] = traceparent
    event_id = digest({"event": event, **clean})
    now = time.time()
    with database(state) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO events VALUES (?,?,?,?)",
            (event_id, event, json.dumps(clean), now),
        )
        if event in ("agentStop", "subagentStop"):
            ignored = event == "subagentStop" and clean.get("agentName") != AGENT
            connection.execute(
                "INSERT OR IGNORE INTO tasks(id,event_id,session_id,status,created,updated,reason) "
                "VALUES (?,?,?,?,?,?,?)",
                (event_id, event_id, clean["sessionId"], "ignored" if ignored else "waiting_trace",
                 now, now, "non_target_agent" if ignored else None),
            )
        elif event in ("sessionEnd", "errorOccurred"):
            connection.execute(
                "INSERT INTO diagnostics(recorded,code) VALUES (?,?)",
                (now, event + ":" + clean.get("reason", "observed")),
            )


def ingest(state, payload):
    with database(state) as connection:
        for span, resource, scope in flatten(payload):
            entry = json.dumps([span, resource, scope], sort_keys=True)
            old = connection.execute(
                "SELECT entry FROM spans WHERE trace_id=? AND span_id=?",
                (span["traceId"], span["spanId"]),
            ).fetchone()
            if old and old["entry"] != entry:
                raise AutomationError("Conflicting native span")
            connection.execute(
                "INSERT OR IGNORE INTO spans VALUES (?,?,?)",
                (span["traceId"], span["spanId"], entry),
            )


def entries_for(state, trace_id):
    with database(state) as connection:
        return [json.loads(row["entry"]) for row in connection.execute(
            "SELECT entry FROM spans WHERE trace_id=? ORDER BY span_id", (trace_id,),
        )]


def resolve(event, entries):
    trace_id, context_id = trace_context(event["payload"].get("traceparent"))
    indexed = {entry[0]["spanId"]: entry for entry in entries}
    if context_id not in indexed:
        return None
    current, visited = indexed[context_id][0], set()
    while True:
        if current["spanId"] in visited:
            raise AutomationError("Cyclic native span ancestry")
        visited.add(current["spanId"])
        values = attribute_values(current["attributes"])
        if values.get("gen_ai.operation.name") == "invoke_agent":
            break
        parent = current.get("parentSpanId")
        if parent not in indexed:
            return None
        current = indexed[parent][0]
    child = event["event"] == "subagentStop"
    if child != bool(current.get("parentSpanId")):
        raise AutomationError("Hook context does not identify the expected main/child invocation")
    if values.get("gen_ai.agent.name") != AGENT:
        if not child and values.get("gen_ai.agent.name"):
            return {"ignored": True}
        raise AutomationError("Native invocation does not identify the target agent")
    # The native hook context is the association proof, not a guessed equality
    # between sessionId, conversation ID and the agent's OTel ID.
    return {"trace_id": trace_id, "span_id": current["spanId"], "route": "child" if child else "main"}


def child_evaluation_payload(model):
    return {
        "name": "unit-test-generator-child-task-adherence",
        "data_source_config": {"type": "custom", "item_schema": {
            "type": "object",
            "properties": {
                **{key: {"type": "array", "items": {"type": "object"}}
                   for key in ("query", "response", "tool_definitions")},
                "trace_id": {"type": "string"}, "span_id": {"type": "string"},
            },
            "required": ["query", "response", "tool_definitions", "trace_id", "span_id"],
        }},
        "testing_criteria": [{
            "type": "azure_ai_evaluator", "name": "task_adherence",
            "evaluator_name": "builtin.task_adherence",
            "initialization_parameters": {"deployment_name": model},
            "data_mapping": {key: "{{item." + key + "}}"
                             for key in ("query", "response", "tool_definitions")},
        }],
    }


def check_group(client, eval_id, route, model):
    expected = evaluation_payload(model) if route == "main" else child_evaluation_payload(model)
    actual = client.evals.retrieve(eval_id=eval_id).model_dump(mode="json")

    def contains(value, required):
        if isinstance(required, dict):
            return isinstance(value, dict) and all(
                key in value and contains(value[key], item) for key, item in required.items()
            )
        if isinstance(required, list):
            return isinstance(value, list) and len(value) == len(required) and all(
                contains(item, needed) for item, needed in zip(value, required)
            )
        return value == required

    if not all(contains(actual.get(key), expected[key]) for key in ("data_source_config", "testing_criteria")):
        raise AutomationError("Remote evaluation group does not match the authorized schema, evaluator and model")


def configure(args):
    if args.state.joinpath("config.json").exists():
        raise AutomationError("Configuration exists; use a different --state directory for a new authorization")
    policy = read_policy(args.policy_file)
    main = json.loads(args.main_config.read_text(encoding="utf-8"))
    if main["agent_name"] != AGENT:
        raise AutomationError("Main evaluation configuration must target unit-test-generator")
    for key in ("endpoint", "eval_id", "model", "application_insights_resource_id"):
        if not isinstance(main.get(key), str) or not main[key].strip():
            raise AutomationError("Main evaluation configuration missing " + key)
    if args.allow_upload_content and not args.allow_content:
        raise AutomationError("Content upload requires content capture; disable both or enable capture")
    config = {
        **{key: main[key] for key in ("endpoint", "model", "application_insights_resource_id")},
        "main_eval_id": main["eval_id"], "child_eval_id": args.child_eval_id,
        "policy_file": str(args.policy_file.resolve()), "policy_sha256": policy.sha256,
        "sessions": sorted(set(args.session_id)),
        "allow_content": args.allow_content, "allow_upload_content": args.allow_upload_content,
        "allow_evaluate": args.allow_evaluate,
    }
    if not config["sessions"] or any(str(UUID(session)) != session for session in config["sessions"]):
        raise AutomationError("Authorize explicit CLI session UUIDs, then launch copilot --session-id <UUID>")
    config["version"] = digest(config)
    save(args.state / "config.json", config)
    print("Local configuration saved. No Azure request made; use configure-child for a new dataset eval group.")


def configure_child(state, allow_write, adopt_id=None):
    config = authorized(configuration(state))
    if not allow_write:
        raise AutomationError("Creating a child evaluation group requires --allow-write")
    if config.get("child_eval_id") or (config.get("child_creation") and not adopt_id):
        raise AutomationError("Child group already configured or creation needs reconciliation")
    config["child_creation"] = "creating"
    config["version"] = digest({key: value for key, value in config.items() if key != "version"})
    save(state / "config.json", config)
    credential, project = get_cloud_client()
    with credential, project, project.get_openai_client() as client:
        if adopt_id:
            check_group(client, adopt_id, "child", config["model"])
            child_id = adopt_id
        else:
            evaluation = client.evals.create(**child_evaluation_payload(config["model"]))
            child_id = evaluation.id
    config.update(child_eval_id=child_id, child_creation="created")
    config["version"] = digest({key: value for key, value in config.items() if key != "version"})
    save(state / "config.json", config)
    print("Child evaluation group saved; no agent invoked.")


def snapshot(state, task, entries):
    directory = state / "tasks" / task["id"]
    private_directory(directory)
    payload = {"resourceSpans": [
        {"resource": resource, "scopeSpans": [{"scope": scope, "spans": [span]}]}
        for span, resource, scope in entries
    ]}
    save(directory / "trace.jsonl", payload, compact=True)
    return directory


def result_verdict(report, task, invocation_count):
    if report["run"]["status"] != "completed":
        raise AutomationError("Evaluation has not completed")
    if (report["run"].get("result_counts") or {}).get("errored", 0):
        raise UnscorableError("evaluator_returned_errors")
    matches = []
    for item in report.get("items", []):
        source = item.get("datasource_item") or {}
        if not isinstance(source, dict):
            raise UnscorableError("unsupported_cloud_source_shape")
        if "item" in source:
            source = source["item"]
        if not isinstance(source, dict):
            raise UnscorableError("unsupported_cloud_source_shape")
        if source.get("trace_id") != task["trace_id"]:
            continue
        if source.get("span_id") != task["span_id"]:
            if task["route"] != "main" or invocation_count != 1 or source.get("span_id"):
                continue
        matches.append(item)
    if len(matches) != 1:
        raise UnscorableError("cloud_invocation_attribution_unverified")
    results = [result for result in matches[0].get("results", [])
               if result.get("name") == "task_adherence"]
    if (len(results) != 1 or type(results[0].get("passed")) is not bool
            or results[0].get("error") or results[0].get("status") in ("error", "failed")):
        raise UnscorableError("task_adherence_verdict_missing_or_errored")
    return "passed" if results[0]["passed"] else "not_passed"


def process_task(state, task, config):
    authorized(config)
    policy = read_policy(config["policy_file"])
    now = time.time()
    if task["status"] == "waiting_trace":
        with database(state) as connection:
            row = connection.execute("SELECT event,payload FROM events WHERE id=?", (task["event_id"],)).fetchone()
        event = {"event": row["event"], "payload": json.loads(row["payload"])}
        try:
            trace_id, _ = trace_context(event["payload"].get("traceparent"))
            entries = entries_for(state, trace_id)
            selected = resolve(event, entries)
        except ValueError as error:
            update(state, task["id"], "unscorable", str(error))
            return
        if selected and selected.get("ignored"):
            update(state, task["id"], "ignored", "non_target_agent")
            return
        if selected:
            report = completeness(entries, policy, selected["span_id"])
            if report["complete"]:
                key = digest([config["endpoint"], config["version"], *selected.values()])
                with database(state) as connection:
                    old = connection.execute(
                        "SELECT id FROM tasks WHERE invocation_key=?", (key,),
                    ).fetchone()
                if old and old["id"] != task["id"]:
                    update(state, task["id"], "ignored", "duplicate_invocation")
                    return
                directory = snapshot(state, task, entries)
                save(directory / "evidence.json", report)
                save(directory / "config.json", config)
                update(state, task["id"], "ready", invocation_key=key, **selected)
                return
        if now - task["created"] >= 600:
            reason = "trace_or_native_context_not_received" if not selected else ",".join(report["missing"])
            update(state, task["id"], "unscorable", reason)
        else:
            update(state, task["id"], "waiting_trace", next_at=now + 5)
        return
    directory = state / "tasks" / task["id"]
    if json.loads((directory / "config.json").read_text(encoding="utf-8")) != config:
        raise AutomationError("Task authorization snapshot differs; no automatic upload or submission")
    record_path = directory / "run.json"
    if task["status"] == "ready":
        if task["route"] == "main":
            # Validate the frozen snapshot before any upload, including its whole tree.
            _, entries = load_trace(directory / "trace.jsonl", task["trace_id"], policy, require_agent_id=False)
            for span, _, _ in entries:
                metadata = attribute_values(span["attributes"])
                if (metadata.get("gen_ai.operation.name") == "invoke_agent"
                        and metadata.get("gen_ai.agent.name") == AGENT):
                    report = completeness(entries, policy, span["spanId"])
                    if not report["complete"]:
                        raise UnscorableError("Nested invocation content is incomplete; main trace not uploaded")
            credential, project = get_cloud_client()
            with credential, project, project.get_openai_client() as client:
                check_group(client, config["main_eval_id"], "main", config["model"])
            update(state, task["id"], "uploading")
            upload(SimpleNamespace(
                allow_upload=True, allow_upload_content=True, trace_only=True,
                input=directory / "trace.jsonl", trace_id=task["trace_id"],
                agent_name=AGENT, require_complete=True, invocation_scope=True,
                application_insights_resource_id=config["application_insights_resource_id"],
                output=directory / "upload.json", write_record=save,
            ), policy)
            update(state, task["id"], "waiting_ingestion", next_at=now + 5)
            return
        entries = entries_for_snapshot(directory)
        sample = invocation_sample(entries, task["span_id"], policy)
        save(directory / "sample.json", {**sample, "trace_id": task["trace_id"], "span_id": task["span_id"]})
        if not config.get("child_eval_id"):
            raise AutomationError("Child evaluation group missing; run configure-child or provide --child-eval-id")
    elif task["status"] == "waiting_ingestion":
        entries = entries_for_snapshot(directory)
        credential, project = get_cloud_client()
        with credential, project:
            require_connection(project, config["application_insights_resource_id"])
            stored, _ = verify_ingestion(
                credential, config["application_insights_resource_id"], task["trace_id"],
                {span["spanId"] for span, _, _ in entries},
            )
        if not stored:
            if now - task["updated"] >= 600:
                raise TimeoutError("Ingestion verification timed out")
            # Preserve updated as the start of this stage for its deadline.
            with database(state) as connection:
                connection.execute("UPDATE tasks SET next_at=? WHERE id=?", (now + 30, task["id"]))
            return
    elif task["status"] == "submitted":
        if now - task["updated"] >= 900:
            raise TimeoutError("Result polling timed out; resume the existing run with retry")
        pending = fetch_results(record_path, directory / "results.json", write_record=save)
        if pending:
            with database(state) as connection:
                connection.execute("UPDATE tasks SET next_at=? WHERE id=?", (now + 30, task["id"]))
            return
        report = json.loads((directory / "results.json").read_text(encoding="utf-8"))
        count = sum(
            attribute_values(span["attributes"]).get("gen_ai.operation.name") == "invoke_agent"
            for span, _, _ in entries_for_snapshot(directory)
        )
        verdict = result_verdict(report, task, count)
        update(state, task["id"], "completed", verdict=verdict)
        return
    else:
        raise AutomationError("Unexpected evaluation stage")
    eval_id = config["main_eval_id"] if task["route"] == "main" else config["child_eval_id"]
    if task["route"] == "main":
        source = {"type": "azure_ai_traces", "trace_ids": [task["trace_id"]], "lookback_hours": 24}
    else:
        sample = json.loads((directory / "sample.json").read_text(encoding="utf-8"))
        source = {"type": "jsonl", "source": {"type": "file_content", "content": [{"item": sample}]}}
    credential, project = get_cloud_client()
    with credential, project, project.get_openai_client() as client:
        check_group(client, eval_id, task["route"], config["model"])
        record = {"endpoint": config["endpoint"], "eval_id": eval_id,
                  "trace_id": task["trace_id"], "span_id": task["span_id"],
                  "route": task["route"], "config_version": config["version"]}
        save(record_path, record)
        update(state, task["id"], "submitting")
        run = client.evals.runs.create(
            eval_id=eval_id, name="copilot-auto-" + task["id"], data_source=source,
        )
        save(record_path, {**record, "run_id": run.id, "status": run.status})
    update(state, task["id"], "submitted", next_at=now + 5)


def entries_for_snapshot(directory):
    payload = json.loads((directory / "trace.jsonl").read_text(encoding="utf-8"))
    return list(flatten(payload))


def handle_failure(state, task_id, error_type, reason=None):
    with database(state) as connection:
        task = connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    status = "needs_reconciliation" if task["status"] in ("uploading", "submitting") else "failed"
    reason = reason or error_type
    update(state, task_id, status, reason, attempts=task["attempts"] + 1)
    print(f"task={task_id} status={status} reason={reason}", file=sys.stderr)


def tick(state, config, cloud_errors=(), transient_errors=()):
    with database(state) as connection:
        task = connection.execute(
            "SELECT * FROM tasks WHERE status NOT IN (?,?,?,?,?) AND next_at<=? "
            "ORDER BY next_at,created LIMIT 1", (*TERMINAL, time.time()),
        ).fetchone()
    if task is None:
        return False
    try:
        process_task(state, dict(task), config)
    except UnscorableError as error:
        update(state, task["id"], "unscorable", str(error))
    except ((ValueError, OSError, RuntimeError, KeyError, TypeError) + cloud_errors) as error:
        code = getattr(error, "status_code", None)
        transient = isinstance(error, (OSError,) + transient_errors) or (
            type(code) is int and (code == 429 or code >= 500)
        )
        if (task["status"] in ("waiting_ingestion", "submitted") and transient
                and task["attempts"] < 2):
            attempts = task["attempts"] + 1
            with database(state) as connection:
                connection.execute(
                    "UPDATE tasks SET reason=?,attempts=?,next_at=? WHERE id=?",
                    (type(error).__name__, attempts, time.time() + 30 * 2 ** (attempts - 1), task["id"]),
                )
            print(f"task={task['id']} read_retry={attempts} error_type={type(error).__name__}", file=sys.stderr)
        else:
            handle_failure(
                state, task["id"], type(error).__name__,
                str(error) if isinstance(error, AutomationError) else None,
            )
    return True


@contextmanager
def worker_lock(state):
    import fcntl

    private_directory(state)
    with (state / "worker.lock").open("a", encoding="utf-8") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AutomationError("Another worker owns this state directory") from None
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def worker(args):
    config = authorized(configuration(args.state))
    from azure.core.exceptions import AzureError, ServiceRequestError, ServiceResponseError
    from openai import APIError, APIConnectionError

    policy = read_policy(config["policy_file"])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(args.cert, args.key)
    with worker_lock(args.state):
        with database(args.state) as connection:
            connection.execute(
                "UPDATE tasks SET status='needs_reconciliation',reason='worker_interrupted' "
                "WHERE status IN ('uploading','submitting')",
            )
        handler = make_handler(
            args.state / "capture.jsonl", policy,
            on_trace=lambda payload: ingest(args.state, payload),
            on_error=lambda code: diagnostic(args.state, "capture_rejected:" + code),
        )
        with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
            server.socket = context.wrap_socket(server.socket, server_side=True)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            print(f"Authorized collector/worker ready: https://127.0.0.1:{server.server_port}", flush=True)
            try:
                while True:
                    config = authorized(configuration(args.state))
                    tick(
                        args.state, config, cloud_errors=(AzureError, APIError),
                        transient_errors=(ServiceRequestError, ServiceResponseError, APIConnectionError),
                    )
                    time.sleep(1)
            finally:
                server.shutdown()
                thread.join()


def retry(state, task_id):
    with database(state) as connection:
        task = connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not task or task["status"] != "failed" or task["attempts"] >= 3:
            raise AutomationError("Only failed tasks with fewer than three attempts can be retried")
    directory = state / "tasks" / task_id
    if (directory / "run.json").exists():
        record = json.loads((directory / "run.json").read_text(encoding="utf-8"))
        if not record.get("run_id"):
            raise AutomationError("Submission needs reconciliation, not retry")
        stage = "submitted"
    elif (directory / "upload.json").exists():
        exported = json.loads((directory / "upload.json").read_text(encoding="utf-8"))
        if not exported.get("uploaded"):
            raise AutomationError("Partial upload needs reconciliation")
        stage = "waiting_ingestion"
    else:
        stage = "ready" if task["invocation_key"] else "waiting_trace"
    update(state, task_id, stage, next_at=0)


def reconcile(state, task_id):
    config = authorized(configuration(state))
    with database(state) as connection:
        task = connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task or task["status"] != "needs_reconciliation":
        raise AutomationError("Task is not awaiting reconciliation")
    directory = state / "tasks" / task_id
    record_path = directory / "run.json"
    if not record_path.exists():
        upload_path = directory / "upload.json"
        if not upload_path.exists():
            raise AutomationError("Upload outcome uncertain; no record available for safe reconciliation")
        exported = json.loads(upload_path.read_text(encoding="utf-8"))
        if (exported["project_endpoint"] != config["endpoint"]
                or exported["application_insights_resource_id"] != config["application_insights_resource_id"]
                or exported["trace_id"] != task["trace_id"]):
            raise AutomationError("Upload record does not match the authorized task")
        entries = entries_for_snapshot(directory)
        credential, project = get_cloud_client()
        with credential, project:
            require_connection(project, config["application_insights_resource_id"])
            stored, count = verify_ingestion(
                credential, config["application_insights_resource_id"], task["trace_id"],
                {span["spanId"] for span, _, _ in entries},
            )
        if not stored:
            raise AutomationError("Upload not fully confirmed in storage; no spans re-uploaded")
        save(upload_path, {**exported, "uploaded": True, "ingestion_verified": True,
                           "stored_span_count": count})
        update(state, task_id, "waiting_ingestion", next_at=0)
        return
    record = json.loads(record_path.read_text(encoding="utf-8"))
    if record.get("run_id"):
        update(state, task_id, "submitted", next_at=0)
        return
    credential, project = get_cloud_client()
    with credential, project, project.get_openai_client() as client:
        matches = [run for run in client.evals.runs.list(eval_id=record["eval_id"])
                   if run.name == "copilot-auto-" + task_id]
    if len(matches) != 1:
        raise AutomationError("Remote submission outcome is not unique; no request resubmitted")
    save(record_path, {**record, "run_id": matches[0].id, "status": matches[0].status})
    update(state, task_id, "submitted", next_at=0)


def status(state):
    with database(state) as connection:
        tasks = [dict(row) for row in connection.execute(
            "SELECT id,session_id,status,route,trace_id,span_id,verdict,reason,attempts FROM tasks ORDER BY created",
        )]
        diagnostics = [dict(row) for row in connection.execute(
            "SELECT recorded,code FROM diagnostics ORDER BY id DESC LIMIT 20",
        )]
        lifecycle = [
            {"event": row["event"], **json.loads(row["payload"])}
            for row in connection.execute(
                "SELECT event,payload FROM events WHERE event NOT IN ('agentStop','subagentStop') "
                "ORDER BY received DESC LIMIT 100",
            )
        ]
    print(json.dumps({"tasks": tasks, "diagnostics": diagnostics, "lifecycle": lifecycle}, indent=2))


def doctor(args):
    config = configuration(args.state)
    authorized(config)
    hooks = json.loads((ROOT / ".github/hooks/agent-eval.json").read_text(encoding="utf-8"))
    if not {"agentStop", "subagentStop"} <= hooks["hooks"].keys():
        raise AutomationError("Completion hooks missing")
    context = ssl.create_default_context(cafile=str(args.ca))
    from urllib.request import Request, urlopen
    request = Request(
        f"https://127.0.0.1:{args.port}/v1/metrics", data=b"{}",
        headers={"Content-Type": "application/json"},
    )
    with urlopen(request, context=context, timeout=5) as response:
        if response.status != 200:
            raise AutomationError("Collector is not ready")
    print("Configuration, policy, hook file and HTTPS receiver checked. "
          "Verify CLI /env shows enabled hooks; native hook/trace mapping and cloud scoring still require a smoke test.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=STATE)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("configure")
    setup.add_argument("--main-config", type=Path, default=ROOT / "results/trace-evaluation-config.json")
    setup.add_argument("--policy-file", type=Path, default=ROOT / ".github/agents/unit-test-generator.agent.md")
    setup.add_argument("--session-id", action="append", required=True)
    setup.add_argument("--child-eval-id")
    for flag in ("allow-content", "allow-upload-content"):
        setup.add_argument(
            "--" + flag, action=argparse.BooleanOptionalAction, default=True,
            help="Enabled by default; use --no-" + flag + " to disable",
        )
    setup.add_argument(
        "--allow-evaluate", action=argparse.BooleanOptionalAction, default=True,
        help="Billable evaluations are enabled by default; use --no-allow-evaluate to disable",
    )
    child = commands.add_parser("configure-child")
    child.add_argument("--allow-write", action="store_true")
    child.add_argument("--adopt-id", help="Validate and adopt a known group after uncertain creation")
    hook = commands.add_parser("hook")
    hook.add_argument("event", choices=EVENTS)
    work = commands.add_parser("worker")
    work.add_argument("--cert", type=Path, required=True)
    work.add_argument("--key", type=Path, required=True)
    work.add_argument("--port", type=int, default=4318)
    check = commands.add_parser("doctor")
    check.add_argument("--ca", type=Path, required=True)
    check.add_argument("--port", type=int, default=4318)
    commands.add_parser("status")
    for name in ("retry", "reconcile"):
        command = commands.add_parser(name)
        command.add_argument("task_id")
    args = parser.parse_args(argv)
    args.state = args.state.resolve()
    if args.command == "configure":
        configure(args)
    elif args.command in ("configure-child", "reconcile"):
        from azure.core.exceptions import AzureError
        from openai import APIError

        try:
            if args.command == "configure-child":
                configure_child(args.state, args.allow_write, args.adopt_id)
            else:
                reconcile(args.state, args.task_id)
        except (AzureError, APIError) as error:
            raise RuntimeError(type(error).__name__) from None
    elif args.command == "hook":
        if not (args.state / "config.json").exists():
            return 0
        raw = sys.stdin.read(10 * 1024 * 1024 + 1)
        if len(raw.encode("utf-8")) > 10 * 1024 * 1024:
            diagnostic(args.state, "hook_payload_too_large")
            raise AutomationError("Hook payload exceeds 10 MiB; not retained")
        enqueue(args.state, args.event, json.loads(raw), os.environ.get("COPILOT_TRACEPARENT"))
        print("{}")
    elif args.command == "worker":
        worker(args)
    elif args.command == "doctor":
        doctor(args)
    elif args.command == "status":
        status(args.state)
    elif args.command == "retry":
        retry(args.state, args.task_id)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AutomationError as error:
        print(f"auto-eval: {error}", file=sys.stderr)
        raise SystemExit(1)
    except (ValueError, OSError, KeyError, RuntimeError, ImportError, sqlite3.Error) as error:
        print(f"auto-eval error_type={type(error).__name__}; "
              "check configuration, authorization and status (no payload logged)", file=sys.stderr)
        raise SystemExit(1)
