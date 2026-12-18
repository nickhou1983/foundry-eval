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

from scripts.eval_dashboard import Dashboard, FoundryHistory
from scripts.evaluate import ROOT, equal_json, fetch_results, get_cloud_client
from scripts.evaluate_trace import evaluation_payload, verify_ingestion
from scripts.external_agent import (
    MIN_BEARER_TOKEN_LEN, attribute_values, ensure_registration, flatten, hex_id, load_trace,
    make_handler, require_connection, upload,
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


class RateLimitedEvalError(AutomationError):
    """A cloud evaluation run hit transient model token rate limits (HTTP 429)."""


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


def main_agent_name(config):
    return config.get("main_agent_name") or AGENT


def child_agent_name(config):
    return config.get("child_agent_name") or main_agent_name(config)


def route_policy(config, route="main"):
    if route == "child" and config.get("child_policy_file"):
        return read_policy(config["child_policy_file"])
    return read_policy(config["policy_file"])


def all_policies(config):
    primary = route_policy(config, "main")
    secondary = route_policy(config, "child")
    return (primary,) if primary.sha256 == secondary.sha256 else (primary, secondary)


def target_policies_by_agent(config):
    return {
        main_agent_name(config): route_policy(config, "main"),
        child_agent_name(config): route_policy(config, "child"),
    }


def authorized(config):
    if not all(config.get(key) is True for key in ("allow_content", "allow_upload_content", "allow_evaluate")):
        raise AutomationError(
            "Content capture, content upload and billable evaluation must all be enabled and authorized"
        )
    if read_policy(config["policy_file"]).sha256 != config["policy_sha256"]:
        raise AutomationError("Policy changed; configure and authorize again")
    if "child_policy_file" in config or "child_policy_sha256" in config:
        if not config.get("child_policy_file") or not config.get("child_policy_sha256"):
            raise AutomationError("Child policy configuration incomplete")
        if read_policy(config["child_policy_file"]).sha256 != config["child_policy_sha256"]:
            raise AutomationError("Child policy changed; configure and authorize again")
    if config["version"] != digest({key: value for key, value in config.items() if key != "version"}):
        raise AutomationError("Configuration changed without explicit reconfiguration")
    if os.environ.get("AZURE_AI_PROJECT_ENDPOINT") != config["endpoint"]:
        raise AutomationError("Worker project endpoint differs from the authorized project")
    if config.get("upload_transport", "sdk") not in ("sdk", "collector"):
        raise AutomationError("Unknown upload transport")
    if config.get("upload_transport") == "collector" and not isinstance(config.get("collector"), dict):
        raise AutomationError("Collector transport configuration missing")
    if config.get("evaluation_mode", "trace") not in ("trace", "jsonl_dual_track"):
        raise AutomationError("Unknown evaluation mode")
    if not isinstance(config.get("allow_authenticated_sessions", False), bool):
        raise AutomationError("Invalid allow_authenticated_sessions setting")
    return config


def _is_loopback_host(host):
    return host in ("127.0.0.1", "::1", "localhost")


def load_bearer_token(token_file=None, env_name="FOUNDRY_EVAL_SERVER_TOKEN"):
    raw = None
    if token_file is not None:
        raw = Path(token_file).read_text(encoding="utf-8").strip()
    elif os.environ.get(env_name):
        raw = os.environ[env_name].strip()
    if raw is None:
        return None
    if len(raw) < MIN_BEARER_TOKEN_LEN or any(ch.isspace() for ch in raw):
        raise AutomationError(
            f"Bearer token must be at least {MIN_BEARER_TOKEN_LEN} non-whitespace characters"
        )
    return raw


def evaluation_mode(config):
    return config.get("evaluation_mode", "trace")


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


def sanitize_hook_metadata(event, payload, traceparent=None):
    if event not in EVENTS:
        raise AutomationError("Unsupported hook event")
    if not isinstance(payload, dict):
        raise AutomationError("Invalid lifecycle event metadata")
    clean = {key: payload[key] for key in EVENT_FIELDS if key in payload}
    if (not isinstance(clean.get("sessionId"), str)
            or type(clean.get("timestamp")) is not int
            or any(not isinstance(value, str) or len(value) > 1024
                   for key, value in clean.items() if key != "timestamp")):
        raise AutomationError("Invalid lifecycle event metadata")
    try:
        if str(UUID(clean["sessionId"])) != clean["sessionId"]:
            raise AutomationError("sessionId must be a canonical UUID")
    except ValueError as error:
        raise AutomationError("sessionId must be a canonical UUID") from error
    # Never retain arbitrary environment values, prompts, responses or transcript paths.
    if traceparent:
        trace_context(traceparent)
        clean["traceparent"] = traceparent
    return clean


def enqueue(state, event, payload, traceparent=None):
    if event not in EVENTS:
        raise AutomationError("Unsupported hook event")
    config_path = state / "config.json"
    if not config_path.exists():
        return
    config = configuration(state)
    clean = sanitize_hook_metadata(event, payload, traceparent)
    if (not config.get("allow_authenticated_sessions", False)
            and clean["sessionId"] not in config["sessions"]):
        return
    event_id = digest({"event": event, **clean})
    now = time.time()
    with database(state) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO events VALUES (?,?,?,?)",
            (event_id, event, json.dumps(clean), now),
        )
        if event in ("agentStop", "subagentStop"):
            target_child = child_agent_name(config)
            reported_agent = clean.get("agentType") or clean.get("agentName")
            subagent_internal_stop = (
                event == "agentStop" and bool(clean.get("agentId")) and clean.get("agentId") == clean["sessionId"]
            )
            non_target_subagent = (
                event == "subagentStop"
                and reported_agent != target_child
                and clean.get("agentName") != target_child
            )
            ignored = subagent_internal_stop or non_target_subagent
            ignore_reason = (
                "subagent_internal_stop" if subagent_internal_stop
                else ("non_target_agent" if non_target_subagent else None)
            )
            connection.execute(
                "INSERT OR IGNORE INTO tasks(id,event_id,session_id,status,created,updated,reason) "
                "VALUES (?,?,?,?,?,?,?)",
                (event_id, event_id, clean["sessionId"], "ignored" if ignored else "waiting_trace",
                 now, now, ignore_reason),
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


def _is_descendant_span(span, ancestor_id, indexed):
    current, visited = span, set()
    while current.get("parentSpanId"):
        if current["spanId"] in visited:
            raise AutomationError("Cyclic native span ancestry")
        visited.add(current["spanId"])
        parent_id = current.get("parentSpanId")
        if parent_id == ancestor_id:
            return True
        if parent_id not in indexed:
            return False
        current = indexed[parent_id][0]
    return False


def _parent_task_agent_type(span, indexed):
    parent_id = span.get("parentSpanId")
    visited = set()
    while parent_id and parent_id in indexed and parent_id not in visited:
        visited.add(parent_id)
        parent = indexed[parent_id][0]
        meta = attribute_values(parent["attributes"])
        if meta.get("gen_ai.operation.name") == "invoke_agent":
            break
        if meta.get("gen_ai.operation.name") == "execute_tool" and "gen_ai.tool.call.arguments" in meta:
            try:
                raw_args = json.loads(meta["gen_ai.tool.call.arguments"])
                if isinstance(raw_args, str):
                    raw_args = json.loads(raw_args)
                if isinstance(raw_args, dict) and isinstance(raw_args.get("agent_type"), str):
                    return raw_args["agent_type"]
            except ValueError:
                pass
        parent_id = parent.get("parentSpanId")
    return None


def resolve(event, entries, main_agent=AGENT, child_agent=None):
    payload = event["payload"]
    trace_id, context_id = trace_context(payload.get("traceparent"))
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
    target = (child_agent or main_agent) if child else main_agent
    if child and not current.get("parentSpanId"):
        reported = payload.get("agentType") or payload.get("agentName")
        if reported and reported != target and payload.get("agentName") != target:
            return {"ignored": True}
        candidates = []
        for span, _, _ in entries:
            if not span.get("parentSpanId"):
                continue
            meta = attribute_values(span["attributes"])
            if meta.get("gen_ai.operation.name") != "invoke_agent":
                continue
            if not _is_descendant_span(span, current["spanId"], indexed):
                continue
            if meta.get("gen_ai.agent.name") == target or _parent_task_agent_type(span, indexed) == target:
                candidates.append(span)
        if not candidates:
            return None
        hook_ts = payload.get("timestamp")
        if isinstance(hook_ts, int) and hook_ts >= 1_000_000_000_000:
            windowed = [
                span for span in candidates
                if (int(span["startTimeUnixNano"]) / 1_000_000 - 10_000
                    <= hook_ts
                    <= int(span["endTimeUnixNano"]) / 1_000_000 + 30_000)
                and abs(int(span["endTimeUnixNano"]) / 1_000_000 - hook_ts) <= 30_000
            ]
            if not windowed:
                return None
            selected_span = min(
                windowed,
                key=lambda span: (abs(int(span["endTimeUnixNano"]) / 1_000_000 - hook_ts), span["spanId"]),
            )
        else:
            selected_span = min(
                candidates,
                key=lambda span: (abs(int(span["endTimeUnixNano"]) - int(hook_ts or 0)), span["spanId"]),
            )
        return {"trace_id": trace_id, "span_id": selected_span["spanId"], "route": "child"}
    if child != bool(current.get("parentSpanId")):
        raise AutomationError("Hook context does not identify the expected main/child invocation")
    if values.get("gen_ai.agent.name") != target and not (
        child and _parent_task_agent_type(current, indexed) == target
    ):
        if values.get("gen_ai.agent.name"):
            return {"ignored": True}
        raise AutomationError("Native invocation does not identify the target agent")
    # The native hook context is the association proof, not a guessed equality
    # between sessionId, conversation ID and the agent's OTel ID.
    return {"trace_id": trace_id, "span_id": current["spanId"], "route": "child" if child else "main"}


DATASET_EVALUATOR_SPECS = (
    ("task_adherence", "builtin.task_adherence", ("query", "response", "tool_definitions")),
    ("task_completion", "builtin.task_completion", ("query", "response", "tool_definitions")),
    ("intent_resolution", "builtin.intent_resolution", ("query", "response", "tool_definitions")),
    ("tool_use_quality", "builtin.tool_use_quality", ("query", "response", "tool_definitions")),
    ("tool_call_accuracy", "builtin.tool_call_accuracy", ("query", "response", "tool_definitions")),
    ("tool_selection", "builtin.tool_selection", ("query", "response", "tool_definitions")),
    ("tool_input_accuracy", "builtin.tool_input_accuracy", ("query", "response", "tool_definitions")),
    ("tool_call_success", "builtin.tool_call_success", ("response", "tool_definitions")),
    ("tool_output_utilization", "builtin.tool_output_utilization", ("query", "response", "tool_definitions")),
)
CORE_DATASET_EVALUATORS = frozenset({"task_adherence", "task_completion", "intent_resolution"})


def dataset_evaluation_payload(name, model):
    return {
        "name": name,
        "data_source_config": {"type": "custom", "item_schema": {
            "type": "object",
            "properties": {
                **{key: {"type": "array", "items": {"type": "object"}}
                   for key in ("query", "response", "tool_definitions")},
                "trace_id": {"type": "string"}, "span_id": {"type": "string"},
            },
            "required": ["query", "response", "tool_definitions", "trace_id", "span_id"],
        }},
        "testing_criteria": [
            {
                "type": "azure_ai_evaluator",
                "name": criterion_name,
                "evaluator_name": evaluator_name,
                "initialization_parameters": {"deployment_name": model},
                "data_mapping": {key: "{{item." + key + "}}" for key in mapped_keys},
            }
            for criterion_name, evaluator_name, mapped_keys in DATASET_EVALUATOR_SPECS
        ],
    }


def main_dataset_evaluation_payload(model, agent_name=AGENT):
    return dataset_evaluation_payload(f"{agent_name}-main-agentic-suite", model)


def child_evaluation_payload(model, agent_name=AGENT):
    return dataset_evaluation_payload(f"{agent_name}-child-agentic-suite", model)


def check_group(client, eval_id, route, model, mode="trace"):
    if route == "child":
        expected = child_evaluation_payload(model)
    elif mode == "jsonl_dual_track":
        expected = main_dataset_evaluation_payload(model)
    else:
        expected = evaluation_payload(model)
    actual = client.evals.retrieve(eval_id=eval_id).model_dump(mode="json")
    source = actual.get("data_source_config")
    if expected["data_source_config"]["type"] == "custom" and isinstance(source, dict):
        schemas = [source[key] for key in ("schema", "schema_") if source.get(key) is not None]
        if schemas:
            schema = schemas[0]
            if (not isinstance(schema, dict) or not isinstance(schema.get("item"), dict)
                    or any(not equal_json(schema, other) for other in schemas[1:])
                    or (source.get("item_schema")
                        and not equal_json(source["item_schema"], schema["item"]))):
                raise AutomationError("Remote evaluation group has conflicting custom schemas")
            actual = {**actual, "data_source_config": {**source, "item_schema": schema["item"]}}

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
        "sessions": sorted(set(args.session_id or [])),
        "allow_content": args.allow_content, "allow_upload_content": args.allow_upload_content,
        "allow_evaluate": args.allow_evaluate,
    }
    if args.allow_authenticated_sessions:
        config["allow_authenticated_sessions"] = True
    if any(str(UUID(session)) != session for session in config["sessions"]):
        raise AutomationError("Session IDs must be canonical UUIDs")
    if not config["sessions"] and not config.get("allow_authenticated_sessions", False):
        raise AutomationError(
            "Authorize explicit CLI session UUIDs or pass --allow-authenticated-sessions for a token-gated server"
        )
    config["version"] = digest(config)
    save(args.state / "config.json", config)
    print("Local configuration saved. No Azure request made; use configure-child for a new dataset eval group.")


def configure_server_access(state, allow_authenticated_sessions):
    with worker_lock(state):
        config = authorized(configuration(state))
        if not allow_authenticated_sessions and not config.get("sessions"):
            raise AutomationError("Cannot disable allow_authenticated_sessions when sessions list is empty")
        config["allow_authenticated_sessions"] = bool(allow_authenticated_sessions)
        config["version"] = digest({key: value for key, value in config.items() if key != "version"})
        save(state / "config.json", config)
    print(f"Server session access updated (allow_authenticated_sessions={bool(allow_authenticated_sessions)}).")


def refresh_policies(state):
    config = configuration(state)
    if config["version"] != digest({key: value for key, value in config.items() if key != "version"}):
        raise AutomationError("Configuration changed without explicit reconfiguration")
    if not all(config.get(key) is True for key in ("allow_content", "allow_upload_content", "allow_evaluate")):
        raise AutomationError(
            "Content capture, content upload and billable evaluation must all be enabled and authorized"
        )
    main_pol = read_policy(config["policy_file"])
    config["policy_sha256"] = main_pol.sha256
    if config.get("child_policy_file"):
        child_pol = read_policy(config["child_policy_file"])
        config["child_policy_sha256"] = child_pol.sha256
    config["version"] = digest({key: value for key, value in config.items() if key != "version"})
    save(state / "config.json", config)
    print(
        f"Policies refreshed (main_sha256={config['policy_sha256'][:12]}, "
        f"child_sha256={(config.get('child_policy_sha256') or 'none')[:12]})."
    )


def _remote_ssl_context(settings):
    ca_file = (settings.get("ca_file") or "").strip()
    context = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def configure_remote_client(args):
    remote_url = args.remote_url.strip().rstrip("/")
    if not remote_url.startswith("https://"):
        raise AutomationError("Remote evaluation endpoint must use https://")
    ca_value = ""
    if getattr(args, "ca", None) is not None:
        ca_path = args.ca.resolve()
        if not ca_path.is_file():
            raise AutomationError("CA certificate file does not exist")
        ssl.create_default_context(cafile=str(ca_path))
        ca_value = str(ca_path)
    else:
        ssl.create_default_context()
    token_path = args.token_file.resolve()
    if not token_path.is_file():
        raise AutomationError("Token file does not exist")
    load_bearer_token(token_path)
    record = {
        "remote_url": remote_url,
        "ca_file": ca_value,
        "token_file": str(token_path),
    }
    save(args.state / "remote-client.json", record)
    print(f"Remote client configuration saved -> {args.state / 'remote-client.json'}")


def remote_client_settings(state):
    env_url = os.environ.get("FOUNDRY_EVAL_REMOTE_URL", "").strip()
    client_file = state / "remote-client.json"
    if not env_url and not client_file.exists():
        return None
    stored = json.loads(client_file.read_text(encoding="utf-8")) if client_file.exists() else {}
    remote_url = (env_url or stored.get("remote_url", "")).strip().rstrip("/")
    if not remote_url.startswith("https://"):
        raise AutomationError("Remote evaluation endpoint must use https://")
    ca_file = (
        os.environ.get("FOUNDRY_EVAL_CA_FILE")
        or os.environ.get("OTEL_EXPORTER_OTLP_CERTIFICATE")
        or stored.get("ca_file")
        or ""
    ).strip()
    if ca_file and not Path(ca_file).is_file():
        raise AutomationError("Remote client requires a valid CA certificate path")
    token_file = os.environ.get("FOUNDRY_EVAL_TOKEN_FILE") or stored.get("token_file")
    token = load_bearer_token(
        token_file=token_file if token_file and not os.environ.get("FOUNDRY_EVAL_BEARER_TOKEN") else None,
        env_name="FOUNDRY_EVAL_BEARER_TOKEN",
    )
    if token is None:
        raise AutomationError("Remote client requires FOUNDRY_EVAL_BEARER_TOKEN or token_file")
    return {"remote_url": remote_url, "ca_file": ca_file, "bearer_token": token}


def forward_remote_hook(settings, event, payload, traceparent=None, timeout=5):
    from urllib.request import Request, urlopen

    clean = sanitize_hook_metadata(event, payload, traceparent)
    envelope = {"event": event, "payload": clean}
    if "traceparent" in clean:
        envelope["traceparent"] = clean.pop("traceparent")
    body = json.dumps(envelope, ensure_ascii=False, allow_nan=False).encode("utf-8")
    context = _remote_ssl_context(settings)
    request = Request(
        settings["remote_url"] + "/v1/hooks",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {settings['bearer_token']}",
        },
    )
    with urlopen(request, context=context, timeout=timeout) as response:
        if response.status != 200:
            raise AutomationError(f"Remote hook receiver returned HTTP {response.status}")


def expire_stale_waiting_tasks(state, now=None):
    cutoff = (time.time() if now is None else now) - 600
    with database(state) as connection:
        stale = connection.execute(
            "SELECT id FROM tasks WHERE status='waiting_trace' AND created<=?",
            (cutoff,),
        ).fetchall()
    for row in stale:
        update(state, row["id"], "unscorable", "trace_or_native_context_not_received")
    return len(stale)


def require_idle_tasks(state):
    with database(state) as connection:
        if connection.execute(
            "SELECT 1 FROM tasks WHERE status NOT IN ('completed','unscorable','ignored') LIMIT 1",
        ).fetchone():
            raise AutomationError("Resolve unfinished tasks before reconfiguring evaluation")


def configure_dual_track(state, allow_write, adopt_id=None):
    if not allow_write:
        raise AutomationError("Configuring dual-track evaluation requires --allow-write")
    with worker_lock(state):
        config = authorized(configuration(state))
        if evaluation_mode(config) == "jsonl_dual_track":
            raise AutomationError("Dual-track evaluation already configured; no configuration overwritten")
        if config.get("dual_track_creation") and not adopt_id:
            raise AutomationError("Dual-track creation needs reconciliation; pass --adopt-id")
        expire_stale_waiting_tasks(state)
        require_idle_tasks(state)
        backup = state / "config-before-dual-track.json"
        if not backup.exists():
            save(backup, config)
        credential, project = get_cloud_client()
        with credential, project, project.get_openai_client() as client:
            require_connection(project, config["application_insights_resource_id"])
            if config.get("child_eval_id"):
                check_group(client, config["child_eval_id"], "child", config["model"], mode="jsonl_dual_track")
            config["dual_track_creation"] = "creating"
            config["version"] = digest({key: value for key, value in config.items() if key != "version"})
            save(state / "config.json", config)
            if adopt_id:
                main_id = adopt_id
            else:
                evaluation = client.evals.create(**main_dataset_evaluation_payload(config["model"]))
                main_id = evaluation.id
            config["main_candidate_id"] = main_id
            config["version"] = digest({key: value for key, value in config.items() if key != "version"})
            save(state / "config.json", config)
            check_group(client, main_id, "main", config["model"], mode="jsonl_dual_track")
        config.pop("main_candidate_id", None)
        config.update(
            legacy_trace_eval_id=config["main_eval_id"],
            main_eval_id=main_id,
            evaluation_mode="jsonl_dual_track",
            dual_track_creation="created",
        )
        config["version"] = digest({key: value for key, value in config.items() if key != "version"})
        save(state / "config.json", config)
    print(f"Dual-track evaluation configured (main_eval_id={main_id}); previous config backed up. No agent invoked.")


def _group_matches_current_suite(client, eval_id, route, model, mode):
    try:
        check_group(client, eval_id, route, model, mode=mode)
        return True
    except AutomationError as error:
        if "does not match the authorized schema, evaluator and model" in str(error):
            return False
        raise


def configure_evaluators(state, allow_write, adopt_main_id=None, adopt_child_id=None):
    if not allow_write:
        raise AutomationError("Upgrading evaluation groups requires --allow-write")
    with worker_lock(state):
        config = authorized(configuration(state))
        mode = evaluation_mode(config)
        if mode != "jsonl_dual_track":
            raise AutomationError("Run configure-dual-track --allow-write first before upgrading dataset evaluators")
        if config.get("evaluator_suite_creation") == "creating" and not (adopt_main_id or adopt_child_id):
            raise AutomationError("Evaluator suite upgrade needs reconciliation; pass --adopt-main-id/--adopt-child-id")
        expire_stale_waiting_tasks(state)
        require_idle_tasks(state)
        credential, project = get_cloud_client()
        with credential, project, project.get_openai_client() as client:
            require_connection(project, config["application_insights_resource_id"])
            main_matches = (
                False if adopt_main_id
                else _group_matches_current_suite(client, config["main_eval_id"], "main", config["model"], mode)
            )
            has_child = bool(config.get("child_eval_id"))
            child_matches = (
                (False if adopt_child_id
                 else _group_matches_current_suite(client, config["child_eval_id"], "child", config["model"], mode))
                if has_child else True
            )
            if main_matches and child_matches:
                raise AutomationError("Evaluation groups already match current evaluator suite; no configuration overwritten")
            backup = state / "config-before-evaluator-suite.json"
            if not backup.exists():
                save(backup, config)
            old_main_id = config["main_eval_id"]
            old_child_id = config.get("child_eval_id")
            config["evaluator_suite_creation"] = "creating"
            config["version"] = digest({key: value for key, value in config.items() if key != "version"})
            save(state / "config.json", config)
            main_id = old_main_id
            if not main_matches:
                main_id = adopt_main_id or client.evals.create(
                    **main_dataset_evaluation_payload(config["model"], main_agent_name(config))
                ).id
                config["main_suite_candidate_id"] = main_id
                config["version"] = digest({key: value for key, value in config.items() if key != "version"})
                save(state / "config.json", config)
                check_group(client, main_id, "main", config["model"], mode=mode)
            child_id = old_child_id
            if has_child and not child_matches:
                child_id = adopt_child_id or client.evals.create(
                    **child_evaluation_payload(config["model"], child_agent_name(config))
                ).id
                config["child_suite_candidate_id"] = child_id
                config["version"] = digest({key: value for key, value in config.items() if key != "version"})
                save(state / "config.json", config)
                check_group(client, child_id, "child", config["model"], mode=mode)
        config.pop("main_suite_candidate_id", None)
        config.pop("child_suite_candidate_id", None)
        if main_id != old_main_id:
            config["previous_main_eval_id"] = old_main_id
            config["main_eval_id"] = main_id
        if has_child and child_id != old_child_id:
            config["previous_child_eval_id"] = old_child_id
            config["child_eval_id"] = child_id
        config["evaluator_suite_creation"] = "created"
        config["version"] = digest({key: value for key, value in config.items() if key != "version"})
        save(state / "config.json", config)
    print(
        f"Evaluator suite configured ({len(DATASET_EVALUATOR_SPECS)} evaluators; "
        f"main_eval_id={main_id}, child_eval_id={child_id}). No agent invoked."
    )


def configure_multi_agent(args):
    if not args.allow_write:
        raise AutomationError("Configuring multi-agent evaluation requires --allow-write")
    main_pol = read_policy(args.main_policy_file)
    child_pol = read_policy(args.child_policy_file)
    for label, name in (("main", args.main_agent), ("child", args.child_agent)):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name):
            raise AutomationError(f"Invalid {label} agent name: {name}")
    with worker_lock(args.state):
        config = authorized(configuration(args.state))
        mode = evaluation_mode(config)
        if mode != "jsonl_dual_track":
            raise AutomationError("Run configure-dual-track --allow-write before configure-multi-agent")
        expire_stale_waiting_tasks(args.state)
        require_idle_tasks(args.state)
        backup = args.state / "config-before-multi-agent.json"
        if not backup.exists():
            save(backup, config)
        credential, project = get_cloud_client()
        with credential, project, project.get_openai_client() as client:
            require_connection(project, config["application_insights_resource_id"])
            ensure_registration(project, args.main_agent, args.main_agent, create=True)
            ensure_registration(project, args.child_agent, args.child_agent, create=True)
            main_id = args.adopt_main_id or client.evals.create(
                **main_dataset_evaluation_payload(config["model"], args.main_agent)
            ).id
            check_group(client, main_id, "main", config["model"], mode=mode)
            child_id = args.adopt_child_id or client.evals.create(
                **child_evaluation_payload(config["model"], args.child_agent)
            ).id
            check_group(client, child_id, "child", config["model"], mode=mode)
        config["previous_main_eval_id"] = config["main_eval_id"]
        if config.get("child_eval_id"):
            config["previous_child_eval_id"] = config["child_eval_id"]
        config.update(
            main_agent_name=args.main_agent,
            child_agent_name=args.child_agent,
            policy_file=str(args.main_policy_file.resolve()),
            policy_sha256=main_pol.sha256,
            child_policy_file=str(args.child_policy_file.resolve()),
            child_policy_sha256=child_pol.sha256,
            main_eval_id=main_id,
            child_eval_id=child_id,
            multi_agent_creation="created",
        )
        config["version"] = digest({key: value for key, value in config.items() if key != "version"})
        save(args.state / "config.json", config)
    print(
        f"Multi-agent evaluation configured (main={args.main_agent} -> {main_id}, "
        f"child={args.child_agent} -> {child_id}). No agent invoked."
    )


def configure_child(state, allow_write, adopt_id=None):
    if not allow_write:
        raise AutomationError("Creating a child evaluation group requires --allow-write")
    with worker_lock(state):
        config = authorized(configuration(state))
        require_idle_tasks(state)
        if config.get("child_eval_id") or (config.get("child_creation") and not adopt_id):
            raise AutomationError("Child group already configured or creation needs reconciliation")
        credential, project = get_cloud_client()
        with credential, project, project.get_openai_client() as client:
            require_connection(project, config["application_insights_resource_id"])
            config["child_creation"] = "creating"
            config["version"] = digest({key: value for key, value in config.items() if key != "version"})
            save(state / "config.json", config)
            if adopt_id:
                child_id = adopt_id
            else:
                evaluation = client.evals.create(**child_evaluation_payload(config["model"]))
                child_id = evaluation.id
            config["child_candidate_id"] = child_id
            config["version"] = digest({key: value for key, value in config.items() if key != "version"})
            save(state / "config.json", config)
            check_group(client, child_id, "child", config["model"])
        config.pop("child_candidate_id")
        config.update(child_eval_id=child_id, child_creation="created")
        config["version"] = digest({key: value for key, value in config.items() if key != "version"})
        save(state / "config.json", config)
    print("Child evaluation group saved; no agent invoked.")


def configure_collector(args):
    from scripts.collector import ENDPOINT, client_context

    settings = {
        "endpoint": ENDPOINT, "ca_file": str(args.ca.resolve()),
        "client_cert": str(args.client_cert.resolve()), "client_key": str(args.client_key.resolve()),
    }
    client_context(settings)
    with worker_lock(args.state):
        config = authorized(configuration(args.state))
        if config.get("upload_transport") == "collector":
            raise AutomationError("Collector already configured; no configuration overwritten")
        require_idle_tasks(args.state)
        backup = args.state / "config-before-collector.json"
        if backup.exists():
            raise AutomationError("Collector migration backup exists; no configuration overwritten")
        save(backup, config)
        config.update(upload_transport="collector", collector=settings)
        config["version"] = digest({key: value for key, value in config.items() if key != "version"})
        save(args.state / "config.json", config)
    print("Collector upload transport configured; previous configuration backed up. No trace replayed.")


def snapshot(state, task, entries):
    directory = state / "tasks" / task["id"]
    private_directory(directory)
    payload = {"resourceSpans": [
        {"resource": resource, "scopeSpans": [{"scope": scope, "spans": [span]}]}
        for span, resource, scope in entries
    ]}
    save(directory / "trace.jsonl", payload, compact=True)
    return directory


def _report_has_rate_limit(report):
    markers = ("ratelimiterror", "rate_limit_exceeded", "too_many_requests", "error code: 429")
    for item in report.get("items", []):
        if not isinstance(item, dict):
            continue
        for result in item.get("results", []):
            if not isinstance(result, dict):
                continue
            blob = json.dumps(
                {"error": result.get("error"), "sample_error": (result.get("sample") or {}).get("error")},
                ensure_ascii=False,
            ).lower()
            if any(marker in blob for marker in markers):
                return True
    return False


def _archive_run_files(directory, suffix):
    for stem in ("run", "results"):
        source = directory / f"{stem}.json"
        if source.exists():
            source.replace(directory / f"{stem}-{suffix}.json")


def result_verdict(report, task, invocation_count, mode="trace"):
    if report["run"]["status"] != "completed":
        raise AutomationError("Evaluation has not completed")
    if _report_has_rate_limit(report):
        raise RateLimitedEvalError("evaluator_rate_limited")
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
    expected = (
        tuple(name for name, _, _ in DATASET_EVALUATOR_SPECS)
        if (task["route"] == "child" or mode == "jsonl_dual_track")
        else ("task_adherence",)
    )
    expected_set = set(expected)
    required_core = tuple(name for name in expected if name in CORE_DATASET_EVALUATORS)
    by_key = {}
    for result in matches[0].get("results", []):
        if not isinstance(result, dict):
            raise UnscorableError("evaluator_verdict_missing_or_errored")
        name = result.get("name")
        metric = result.get("metric") or name
        if name not in expected_set or not isinstance(metric, str) or (name, metric) in by_key:
            raise UnscorableError("evaluator_verdict_missing_or_errored")
        if result.get("error") or result.get("status") in ("error", "failed"):
            raise UnscorableError("evaluator_returned_errors")
        passed = result.get("passed")
        if passed is not None and type(passed) is not bool:
            raise UnscorableError("evaluator_verdict_missing_or_errored")
        by_key[(name, metric)] = result
    for name in required_core:
        primary = by_key.get((name, name))
        if primary is None or type(primary.get("passed")) is not bool:
            raise UnscorableError(f"{name}_verdict_missing_or_errored")
    primary_results = [by_key[(name, name)] for name in expected if (name, name) in by_key]
    applicable = [res["passed"] for res in primary_results if type(res.get("passed")) is bool]
    if not applicable:
        raise UnscorableError("evaluator_verdict_missing_or_errored")
    return "passed" if all(applicable) else "not_passed"


def _subagent_yield_upload_state(entries, config, root_span_id):
    indexed = {entry[0]["spanId"]: entry for entry in entries}
    if root_span_id not in indexed:
        return "waiting"
    top_invocations = [
        span["spanId"] for span, _, _ in entries
        if not span.get("parentSpanId")
        and attribute_values(span["attributes"]).get("gen_ai.operation.name") == "invoke_agent"
    ]
    if top_invocations != [root_span_id]:
        return "not_yield"
    task_tool_spans = []
    nested_invocations = []
    for span, _, _ in entries:
        if span["spanId"] == root_span_id:
            continue
        parent_id = span.get("parentSpanId")
        if not parent_id or parent_id not in indexed:
            return "waiting"
        if not _is_descendant_span(span, root_span_id, indexed):
            return "waiting"
        meta = attribute_values(span["attributes"])
        if parent_id == root_span_id and meta.get("gen_ai.operation.name") == "execute_tool":
            if meta.get("gen_ai.tool.name") == "task":
                task_tool_spans.append(span)
        elif meta.get("gen_ai.operation.name") == "invoke_agent":
            nested_invocations.append((span, meta))
    if not task_tool_spans:
        return "not_yield"
    if len(nested_invocations) < len(task_tool_spans):
        return "waiting"
    policies_by_agent = target_policies_by_agent(config)
    for child_span, child_meta in nested_invocations:
        if int(child_span.get("endTimeUnixNano") or 0) <= 0:
            return "waiting"
        span_agent = child_meta.get("gen_ai.agent.name") or _parent_task_agent_type(child_span, indexed)
        if span_agent in policies_by_agent:
            if not completeness(entries, policies_by_agent[span_agent], child_span["spanId"])["complete"]:
                return "waiting"
    return "ready_yield"


def process_task(state, task, config):
    authorized(config)
    now = time.time()
    if task["status"] == "waiting_trace":
        with database(state) as connection:
            row = connection.execute("SELECT event,payload FROM events WHERE id=?", (task["event_id"],)).fetchone()
        event = {"event": row["event"], "payload": json.loads(row["payload"])}
        try:
            trace_id, _ = trace_context(event["payload"].get("traceparent"))
            entries = entries_for(state, trace_id)
            selected = resolve(event, entries, main_agent_name(config), child_agent_name(config))
        except ValueError as error:
            update(state, task["id"], "unscorable", str(error))
            return
        if selected and selected.get("ignored"):
            update(state, task["id"], "ignored", "non_target_agent")
            return
        if selected:
            policy = route_policy(config, selected["route"])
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
            if (selected["route"] == "main"
                    and report["missing"] == ["root_final_assistant_response_missing"]):
                yield_state = _subagent_yield_upload_state(entries, config, selected["span_id"])
                if yield_state == "ready_yield":
                    key = digest([config["endpoint"], config["version"], *selected.values(), "yield_upload"])
                    with database(state) as connection:
                        old = connection.execute(
                            "SELECT id FROM tasks WHERE invocation_key=?", (key,),
                        ).fetchone()
                    if old and old["id"] != task["id"]:
                        update(state, task["id"], "ignored", "duplicate_invocation")
                        return
                    directory = snapshot(state, task, entries)
                    save(directory / "evidence.json", {**report, "subagent_yield_turn": True})
                    save(directory / "config.json", config)
                    update(state, task["id"], "ready_yield_upload", invocation_key=key, **selected)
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
    policy = route_policy(config, task["route"])
    policies = all_policies(config)
    policies_by_agent = target_policies_by_agent(config)
    record_path = directory / "run.json"
    mode = evaluation_mode(config)
    if task["status"] == "ready_yield_upload":
        _, entries = load_trace(directory / "trace.jsonl", task["trace_id"], policies, require_agent_id=False)
        indexed = {entry[0]["spanId"]: entry for entry in entries}
        for span, _, _ in entries:
            if not span.get("parentSpanId"):
                continue
            metadata = attribute_values(span["attributes"])
            if metadata.get("gen_ai.operation.name") == "invoke_agent":
                span_agent = metadata.get("gen_ai.agent.name") or _parent_task_agent_type(span, indexed)
                if span_agent in policies_by_agent:
                    nested_report = completeness(entries, policies_by_agent[span_agent], span["spanId"])
                    if not nested_report["complete"]:
                        raise UnscorableError("Nested invocation content is incomplete; main trace not uploaded")
        credential, project = get_cloud_client()
        with credential, project:
            require_connection(project, config["application_insights_resource_id"])
        update(state, task["id"], "uploading")
        upload(SimpleNamespace(
            allow_upload=True, allow_upload_content=True, trace_only=True,
            input=directory / "trace.jsonl", trace_id=task["trace_id"],
            agent_name=main_agent_name(config), policies=policies,
            require_complete=False, invocation_scope=True,
            application_insights_resource_id=config["application_insights_resource_id"],
            output=directory / "upload.json", write_record=save,
            collector=config.get("collector") if config.get("upload_transport") == "collector" else None,
        ), policy)
        update(state, task["id"], "ignored", "subagent_yield_uploaded")
        return
    if task["status"] == "ready":
        if task["route"] == "main":
            # Validate the frozen snapshot before any upload, including its whole tree.
            _, entries = load_trace(directory / "trace.jsonl", task["trace_id"], policies, require_agent_id=False)
            indexed = {entry[0]["spanId"]: entry for entry in entries}
            for span, _, _ in entries:
                metadata = attribute_values(span["attributes"])
                if metadata.get("gen_ai.operation.name") == "invoke_agent":
                    span_agent = metadata.get("gen_ai.agent.name") or (
                        _parent_task_agent_type(span, indexed) if span.get("parentSpanId") else None
                    )
                    if span_agent in policies_by_agent:
                        report = completeness(entries, policies_by_agent[span_agent], span["spanId"])
                        if not report["complete"]:
                            raise UnscorableError("Nested invocation content is incomplete; main trace not uploaded")
            if mode == "jsonl_dual_track":
                sample = invocation_sample(entries, task["span_id"], policy)
                save(directory / "sample.json", {
                    **sample, "trace_id": task["trace_id"], "span_id": task["span_id"],
                })
            credential, project = get_cloud_client()
            with credential, project, project.get_openai_client() as client:
                require_connection(project, config["application_insights_resource_id"])
                check_group(client, config["main_eval_id"], "main", config["model"], mode=mode)
            update(state, task["id"], "uploading")
            upload(SimpleNamespace(
                allow_upload=True, allow_upload_content=True, trace_only=True,
                input=directory / "trace.jsonl", trace_id=task["trace_id"],
                agent_name=main_agent_name(config), policies=policies,
                require_complete=True, invocation_scope=True,
                application_insights_resource_id=config["application_insights_resource_id"],
                output=directory / "upload.json", write_record=save,
                collector=config.get("collector") if config.get("upload_transport") == "collector" else None,
            ), policy)
            if mode == "jsonl_dual_track":
                update(state, task["id"], "uploaded", next_at=now)
            else:
                update(state, task["id"], "waiting_ingestion", next_at=now + 5)
            return
        entries = entries_for_snapshot(directory)
        sample = invocation_sample(entries, task["span_id"], policy)
        save(directory / "sample.json", {**sample, "trace_id": task["trace_id"], "span_id": task["span_id"]})
        if not config.get("child_eval_id"):
            raise AutomationError("Child evaluation group missing; run configure-child or provide --child-eval-id")
    elif task["status"] == "uploaded":
        entries = entries_for_snapshot(directory)
        sample = invocation_sample(entries, task["span_id"], policy)
        save(directory / "sample.json", {
            **sample, "trace_id": task["trace_id"], "span_id": task["span_id"],
        })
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
        verdict = result_verdict(report, task, count, mode=mode)
        update(state, task["id"], "completed", verdict=verdict)
        return
    else:
        raise AutomationError("Unexpected evaluation stage")
    with database(state) as connection:
        in_flight = connection.execute(
            "SELECT id FROM tasks WHERE id!=? AND status IN ('submitting','submitted') LIMIT 1",
            (task["id"],),
        ).fetchone()
        recent_done = connection.execute(
            "SELECT MAX(updated) AS last_done FROM tasks "
            "WHERE id!=? AND status IN ('completed','failed','unscorable') AND updated>?",
            (task["id"], now - 35),
        ).fetchone()
    if in_flight is not None:
        with database(state) as connection:
            connection.execute("UPDATE tasks SET next_at=? WHERE id=?", (now + 15, task["id"]))
        return
    if recent_done and recent_done["last_done"]:
        cooldown_until = float(recent_done["last_done"]) + 35
        if cooldown_until > now:
            with database(state) as connection:
                connection.execute("UPDATE tasks SET next_at=? WHERE id=?", (cooldown_until, task["id"]))
            return
    eval_id = config["main_eval_id"] if task["route"] == "main" else config["child_eval_id"]
    if task["route"] == "main" and mode != "jsonl_dual_track":
        source = {"type": "azure_ai_traces", "trace_ids": [task["trace_id"]], "lookback_hours": 24}
    else:
        sample = json.loads((directory / "sample.json").read_text(encoding="utf-8"))
        source = {"type": "jsonl", "source": {"type": "file_content", "content": [{"item": sample}]}}
    credential, project = get_cloud_client()
    with credential, project, project.get_openai_client() as client:
        check_group(client, eval_id, task["route"], config["model"], mode=mode)
        run_name = "copilot-auto-" + task["id"] + (f"-r{task['attempts']}" if task["attempts"] else "")
        record = {"endpoint": config["endpoint"], "eval_id": eval_id, "run_name": run_name,
                  "trace_id": task["trace_id"], "span_id": task["span_id"],
                  "route": task["route"], "config_version": config["version"]}
        save(record_path, record)
        update(state, task["id"], "submitting")
        run = client.evals.runs.create(
            eval_id=eval_id, name=run_name, data_source=source,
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
    except RateLimitedEvalError as error:
        directory = state / "tasks" / task["id"]
        if task["attempts"] < 3:
            attempts = task["attempts"] + 1
            _archive_run_files(directory, f"ratelimited-{attempts}")
            has_upload = (directory / "upload.json").exists()
            resume_stage = (
                ("uploaded" if evaluation_mode(config) == "jsonl_dual_track" else "waiting_ingestion")
                if has_upload else "ready"
            )
            update(
                state, task["id"], resume_stage, "evaluator_rate_limited_retrying",
                attempts=attempts, next_at=time.time() + 65,
            )
            print(f"task={task['id']} eval_rate_limited_retry={attempts}", file=sys.stderr)
        else:
            handle_failure(state, task["id"], type(error).__name__, str(error))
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


def _authorized_with_sync_retry(state):
    try:
        return authorized(configuration(state))
    except AutomationError as error:
        if "Policy changed" not in str(error) and "Child policy changed" not in str(error):
            raise
        time.sleep(0.25)
        return authorized(configuration(state))


def worker(args):
    bind_host = getattr(args, "bind_host", "127.0.0.1")
    behind_tls_proxy = bool(getattr(args, "behind_tls_proxy", False))
    token_file = getattr(args, "token_file", None)
    bearer_token = load_bearer_token(token_file)
    dashboard_token = load_bearer_token(env_name="FOUNDRY_EVAL_DASHBOARD_TOKEN")
    if dashboard_token is not None and (bearer_token is None or dashboard_token == bearer_token):
        raise AutomationError("The dashboard requires a token distinct from the worker bearer token")
    if behind_tls_proxy and bearer_token is None:
        raise AutomationError(
            "Running worker with --behind-tls-proxy requires --token-file or FOUNDRY_EVAL_SERVER_TOKEN"
        )
    if not _is_loopback_host(bind_host) and bearer_token is None:
        raise AutomationError(
            "Binding worker to a non-loopback address requires --token-file or FOUNDRY_EVAL_SERVER_TOKEN"
        )
    if not behind_tls_proxy and (getattr(args, "cert", None) is None or getattr(args, "key", None) is None):
        raise AutomationError("--cert and --key are required unless --behind-tls-proxy is specified")
    config = authorized(configuration(args.state))
    history = None
    history_manifest = os.environ.get("FOUNDRY_EVAL_DASHBOARD_HISTORY")
    if dashboard_token is not None and history_manifest:
        history = FoundryHistory(config["endpoint"], config["main_eval_id"], config["child_eval_id"], history_manifest)
    from azure.core.exceptions import AzureError, ServiceRequestError, ServiceResponseError
    from openai import APIError, APIConnectionError

    if config.get("upload_transport") == "collector":
        from scripts.collector import check

        check(config["collector"])
    all_policies(config)
    context = None
    if not behind_tls_proxy:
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
            args.state / "capture.jsonl",
            policy=lambda: all_policies(_authorized_with_sync_retry(args.state)),
            on_trace=lambda payload: ingest(args.state, payload),
            on_error=lambda code: diagnostic(args.state, "capture_rejected:" + code),
            on_hook=lambda event, payload, traceparent: enqueue(args.state, event, payload, traceparent),
            bearer_token=bearer_token,
            on_status=lambda: status_summary(args.state),
            dashboard=Dashboard(args.state, dashboard_token, history) if dashboard_token is not None else None,
        )
        with ThreadingHTTPServer((bind_host, args.port), handler) as server:
            if context is not None:
                server.socket = context.wrap_socket(server.socket, server_side=True)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            scheme_note = (
                f"http://{bind_host}:{server.server_port} (behind TLS ingress)"
                if behind_tls_proxy
                else f"https://{bind_host}:{server.server_port}"
            )
            print(f"Authorized collector/worker ready: {scheme_note}", flush=True)
            try:
                while True:
                    config = _authorized_with_sync_retry(args.state)
                    tick(
                        args.state, config, cloud_errors=(AzureError, APIError),
                        transient_errors=(ServiceRequestError, ServiceResponseError, APIConnectionError),
                    )
                    time.sleep(1)
            finally:
                server.shutdown()
                thread.join()


def retry(state, task_id, allow_unscorable=False):
    allowed_statuses = ("failed", "unscorable") if allow_unscorable else ("failed",)
    with database(state) as connection:
        task = connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not task or task["status"] not in allowed_statuses or task["attempts"] >= 3:
            raise AutomationError("Only eligible failed tasks with fewer than three attempts can be retried")
    directory = state / "tasks" / task_id
    archived_run = False
    if (directory / "run.json").exists() and allow_unscorable and (directory / "results.json").exists():
        completed_res = json.loads((directory / "results.json").read_text(encoding="utf-8"))
        if (completed_res.get("run") or {}).get("status") == "completed":
            _archive_run_files(directory, f"retry-{int(time.time())}")
            archived_run = True
    if (directory / "run.json").exists():
        record = json.loads((directory / "run.json").read_text(encoding="utf-8"))
        if not record.get("run_id"):
            raise AutomationError("Submission needs reconciliation, not retry")
        stage = "submitted"
    elif (directory / "upload.json").exists():
        config = configuration(state)
        exported = json.loads((directory / "upload.json").read_text(encoding="utf-8"))
        upload_confirmed = exported.get("uploaded") and (
            config.get("upload_transport") != "collector" or exported.get("collector_accepted")
        )
        if not upload_confirmed:
            raise AutomationError("Partial upload needs reconciliation")
        stage = "uploaded" if evaluation_mode(config) == "jsonl_dual_track" else "waiting_ingestion"
    else:
        stage = "ready" if task["invocation_key"] else "waiting_trace"
    if allow_unscorable and stage == "waiting_trace":
        with database(state) as connection:
            connection.execute("UPDATE tasks SET created=? WHERE id=?", (time.time(), task_id))
    extra = {"attempts": task["attempts"] + 1} if archived_run else {}
    update(state, task_id, stage, next_at=0, **extra)


def reconcile(state, task_id):
    config = authorized(configuration(state))
    mode = evaluation_mode(config)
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
        if mode == "jsonl_dual_track" and exported.get("uploaded") and (
            config.get("upload_transport") != "collector" or exported.get("collector_accepted")
        ):
            update(state, task_id, "uploaded", next_at=0)
            return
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
        update(state, task_id, "uploaded" if mode == "jsonl_dual_track" else "waiting_ingestion", next_at=0)
        return
    record = json.loads(record_path.read_text(encoding="utf-8"))
    if record.get("run_id"):
        update(state, task_id, "submitted", next_at=0)
        return
    expected_name = record.get("run_name", "copilot-auto-" + task_id)
    credential, project = get_cloud_client()
    with credential, project, project.get_openai_client() as client:
        matches = [run for run in client.evals.runs.list(eval_id=record["eval_id"])
                   if run.name == expected_name]
    if len(matches) != 1:
        raise AutomationError("Remote submission outcome is not unique; no request resubmitted")
    save(record_path, {**record, "run_id": matches[0].id, "status": matches[0].status})
    update(state, task_id, "submitted", next_at=0)


def status_summary(state):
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
    for item in tasks:
        run_path = state / "tasks" / item["id"] / "run.json"
        if run_path.is_file():
            try:
                run_meta = json.loads(run_path.read_text(encoding="utf-8"))
                if isinstance(run_meta.get("eval_id"), str):
                    item["eval_id"] = run_meta["eval_id"]
                if isinstance(run_meta.get("run_id"), str):
                    item["run_id"] = run_meta["run_id"]
            except (OSError, ValueError):
                pass
    return {"tasks": tasks, "diagnostics": diagnostics, "lifecycle": lifecycle}


def status(state, remote_client=False):
    if remote_client:
        from urllib.request import Request, urlopen

        settings = remote_client_settings(state)
        if settings is None:
            raise AutomationError("Remote client is not configured; run configure-remote-client first")
        context = _remote_ssl_context(settings)
        request = Request(
            settings["remote_url"] + "/v1/status",
            headers={"Authorization": f"Bearer {settings['bearer_token']}"},
        )
        with urlopen(request, context=context, timeout=10) as response:
            if response.status != 200:
                raise AutomationError(f"Remote status check returned HTTP {response.status}")
            payload = json.loads(response.read(4 * 1024 * 1024))
        print(json.dumps(payload, indent=2))
        return
    print(json.dumps(status_summary(state), indent=2))


def doctor(args):
    from urllib.request import Request, urlopen

    hooks = json.loads((ROOT / ".github/hooks/agent-eval.json").read_text(encoding="utf-8"))
    if not {"agentStop", "subagentStop"} <= hooks["hooks"].keys():
        raise AutomationError("Completion hooks missing")
    if getattr(args, "remote_client", False):
        settings = remote_client_settings(args.state)
        if settings is None:
            raise AutomationError("Remote client is not configured; run configure-remote-client first")
        context = _remote_ssl_context(settings)
        with urlopen(Request(settings["remote_url"] + "/healthz"), context=context, timeout=10) as health:
            if health.status != 200:
                raise AutomationError("Remote server /healthz check failed")
        probe = Request(
            settings["remote_url"] + "/v1/metrics",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {settings['bearer_token']}",
            },
        )
        with urlopen(probe, context=context, timeout=10) as response:
            if response.status != 200:
                raise AutomationError("Remote server authenticated OTLP check failed")
        print(f"Remote client verified against {settings['remote_url']} (/healthz + Bearer OTLP ready).")
        return
    config = configuration(args.state)
    authorized(config)
    scheme = getattr(args, "scheme", "https")
    context = None
    if scheme == "https":
        context = ssl.create_default_context(cafile=str(args.ca))
        context.minimum_version = ssl.TLSVersion.TLSv1_2
    headers = {"Content-Type": "application/json"}
    bearer_token = load_bearer_token(getattr(args, "token_file", None))
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
    target_host = getattr(args, "host", "127.0.0.1")
    request = Request(
        f"{scheme}://{target_host}:{args.port}/v1/metrics", data=b"{}",
        headers=headers,
    )
    open_kwargs = {"timeout": 5}
    if context is not None:
        open_kwargs["context"] = context
    with urlopen(request, **open_kwargs) as response:
        if response.status != 200:
            raise AutomationError("Collector is not ready")
    if config.get("upload_transport") == "collector":
        from scripts.collector import check

        check(config["collector"])
    print("Configuration, policy, hook file and HTTPS receiver checked. "
          "Verify CLI /env shows enabled hooks; native hook/trace mapping and cloud scoring still require a smoke test.")


def main(argv=None):
    from urllib.error import URLError

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=STATE)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("configure")
    setup.add_argument("--main-config", type=Path, default=ROOT / "results/trace-evaluation-config.json")
    setup.add_argument("--policy-file", type=Path, default=ROOT / ".github/agents/unit-test-generator.agent.md")
    setup.add_argument("--session-id", action="append", default=[])
    setup.add_argument("--allow-authenticated-sessions", action="store_true")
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
    server_access = commands.add_parser("configure-server-access")
    server_access.add_argument(
        "--allow-authenticated-sessions", action=argparse.BooleanOptionalAction, required=True,
    )
    commands.add_parser("refresh-policies")
    remote_cli = commands.add_parser("configure-remote-client")
    remote_cli.add_argument("--remote-url", required=True)
    remote_cli.add_argument("--ca", type=Path, help="Optional custom CA bundle; omit for publicly trusted HTTPS")
    remote_cli.add_argument("--token-file", type=Path, required=True)
    child = commands.add_parser("configure-child")
    child.add_argument("--allow-write", action="store_true")
    child.add_argument("--adopt-id", help="Validate and adopt a known group after uncertain creation")
    dual = commands.add_parser("configure-dual-track")
    dual.add_argument("--allow-write", action="store_true")
    dual.add_argument("--adopt-id", help="Validate and adopt a known main dataset eval group")
    suite = commands.add_parser("configure-evaluators")
    suite.add_argument("--allow-write", action="store_true")
    suite.add_argument("--adopt-main-id", help="Validate and adopt a known main dataset eval group")
    suite.add_argument("--adopt-child-id", help="Validate and adopt a known child dataset eval group")
    multi = commands.add_parser("configure-multi-agent")
    multi.add_argument("--main-agent", default="spec-planner")
    multi.add_argument("--main-policy-file", type=Path, default=ROOT / ".github/agents/spec-planner.agent.md")
    multi.add_argument("--child-agent", default="code-implementer")
    multi.add_argument("--child-policy-file", type=Path, default=ROOT / ".github/agents/code-implementer.agent.md")
    multi.add_argument("--allow-write", action="store_true")
    multi.add_argument("--adopt-main-id", help="Validate and adopt a known main dataset eval group")
    multi.add_argument("--adopt-child-id", help="Validate and adopt a known child dataset eval group")
    transport = commands.add_parser("configure-collector")
    transport.add_argument("--ca", type=Path, required=True)
    transport.add_argument("--client-cert", type=Path, required=True)
    transport.add_argument("--client-key", type=Path, required=True)
    hook = commands.add_parser("hook")
    hook.add_argument("event", choices=EVENTS)
    work = commands.add_parser("worker")
    work.add_argument("--cert", type=Path)
    work.add_argument("--key", type=Path)
    work.add_argument("--behind-tls-proxy", action="store_true")
    work.add_argument("--bind-host", default="127.0.0.1")
    work.add_argument("--port", type=int, default=4318)
    work.add_argument("--token-file", type=Path)
    check = commands.add_parser("doctor")
    check.add_argument("--ca", type=Path)
    check.add_argument("--scheme", choices=("https", "http"), default="https")
    check.add_argument("--host", default="127.0.0.1")
    check.add_argument("--port", type=int, default=4318)
    check.add_argument("--token-file", type=Path)
    check.add_argument("--remote-client", action="store_true")
    status_cmd = commands.add_parser("status")
    status_cmd.add_argument("--remote-client", action="store_true")
    retry_cmd = commands.add_parser("retry")
    retry_cmd.add_argument("task_id")
    retry_cmd.add_argument("--allow-unscorable", action="store_true")
    reconcile_cmd = commands.add_parser("reconcile")
    reconcile_cmd.add_argument("task_id")
    args = parser.parse_args(argv)
    args.state = args.state.resolve()
    if args.command == "configure":
        configure(args)
    elif args.command == "configure-server-access":
        configure_server_access(args.state, args.allow_authenticated_sessions)
    elif args.command == "refresh-policies":
        refresh_policies(args.state)
    elif args.command == "configure-remote-client":
        configure_remote_client(args)
    elif args.command == "configure-collector":
        configure_collector(args)
    elif args.command in (
        "configure-child", "configure-dual-track", "configure-evaluators",
        "configure-multi-agent", "reconcile",
    ):
        from azure.core.exceptions import AzureError
        from openai import APIError

        try:
            if args.command == "configure-child":
                configure_child(args.state, args.allow_write, args.adopt_id)
            elif args.command == "configure-dual-track":
                configure_dual_track(args.state, args.allow_write, args.adopt_id)
            elif args.command == "configure-evaluators":
                configure_evaluators(
                    args.state, args.allow_write, args.adopt_main_id, args.adopt_child_id,
                )
            elif args.command == "configure-multi-agent":
                configure_multi_agent(args)
            else:
                reconcile(args.state, args.task_id)
        except (AzureError, APIError) as error:
            raise RuntimeError(type(error).__name__) from None
    elif args.command == "hook":
        remote = remote_client_settings(args.state)
        if remote is None and not (args.state / "config.json").exists():
            return 0
        raw = sys.stdin.read(10 * 1024 * 1024 + 1)
        if len(raw.encode("utf-8")) > 10 * 1024 * 1024:
            if (args.state / "config.json").exists():
                diagnostic(args.state, "hook_payload_too_large")
            raise AutomationError("Hook payload exceeds 10 MiB; not retained")
        payload = json.loads(raw)
        traceparent = os.environ.get("COPILOT_TRACEPARENT")
        if remote is not None:
            try:
                forward_remote_hook(remote, args.event, payload, traceparent)
            except (URLError, OSError, TimeoutError) as error:
                print(
                    f"auto-eval remote hook warning: {type(error).__name__} (CLI not blocked)",
                    file=sys.stderr,
                )
        else:
            enqueue(args.state, args.event, payload, traceparent)
        print("{}")
    elif args.command == "worker":
        worker(args)
    elif args.command == "doctor":
        if not args.remote_client and args.scheme == "https" and args.ca is None:
            raise AutomationError("Local HTTPS doctor requires --ca <ca.pem> (or pass --remote-client)")
        doctor(args)
    elif args.command == "status":
        status(args.state, remote_client=args.remote_client)
    elif args.command == "retry":
        retry(args.state, args.task_id, allow_unscorable=args.allow_unscorable)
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
