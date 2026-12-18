"""Receive controlled OTLP/JSON traces and link Copilot to Foundry."""

import argparse
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
from threading import Lock

from scripts.evaluate import ROOT, get_cloud_client, read_jsonl, write_json
from scripts.trace_content import completeness, content_attributes, observability_entries, read_policy


MAX_BODY = 4 * 1024 * 1024
MAX_HOOK_BODY = 64 * 1024
MIN_BEARER_TOKEN_LEN = 32
SPAN_ATTRIBUTES = {
    "gen_ai.operation.name", "gen_ai.agent.id", "gen_ai.agent.name",
    "gen_ai.agent.version", "gen_ai.conversation.id", "gen_ai.provider.name",
    "gen_ai.request.model", "gen_ai.response.model", "gen_ai.tool.name", "gen_ai.tool.call.id",
    "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens",
    "gen_ai.usage.cache_read.input_tokens", "gen_ai.usage.cache_write.input_tokens",
    "gen_ai.usage.reasoning.output_tokens", "github.copilot.turn_count",
    "github.copilot.cost", "github.copilot.nano_aiu",
}


def hex_id(value, digits, field):
    if not isinstance(value, str) or not re.fullmatch(f"[0-9a-fA-F]{{{digits}}}", value):
        raise ValueError(f"{field} must be a {digits}-digit hexadecimal ID")
    if int(value, 16) == 0:
        raise ValueError(f"{field} must not be zero")
    return value.lower()


def attributes(items, allowed):
    if not isinstance(items, list):
        raise ValueError("OTLP attributes must be an array")
    result = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Each OTLP attribute must be an object")
        if item.get("key") in allowed:
            value = item.get("value", {})
            if not isinstance(value, dict) or len(value) != 1:
                raise ValueError("Invalid OTLP attribute value")
            kind, scalar = next(iter(value.items()))
            if kind == "stringValue" and isinstance(scalar, str):
                result.append({"key": item["key"], "value": {kind: scalar}})
            elif kind == "intValue" and type(scalar) in (str, int):
                result.append({"key": item["key"], "value": {kind: str(int(scalar))}})
            elif kind == "doubleValue" and type(scalar) in (int, float):
                if not math.isfinite(scalar):
                    raise ValueError("Non-finite metadata value")
                result.append({"key": item["key"], "value": {kind: scalar}})
            else:
                raise ValueError(f"Unsupported value for metadata attribute {item['key']}")
    return result


def attribute_values(items):
    return {item["key"]: next(iter(item["value"].values())) for item in items}


def enum_value(value, names):
    if isinstance(value, str) and value in names:
        return names.index(value)
    return int(value)


def sanitize_otlp(payload, policy=None):
    """Allowlist metadata, with reviewed message content only when opted in."""
    if not isinstance(payload, dict) or not isinstance(payload.get("resourceSpans"), list):
        raise ValueError("Expected OTLP/JSON resourceSpans; native file-exporter JSONL is not supported")
    result = {"resourceSpans": []}
    for resource in payload["resourceSpans"]:
        clean_resource = {
            "resource": {
                "attributes": attributes(
                    resource.get("resource", {}).get("attributes", []),
                    {"service.name", "service.version", "service.namespace"},
                )
            },
            "scopeSpans": [],
        }
        for scope in resource.get("scopeSpans", []):
            clean_scope = {"scope": {"name": "github.copilot"}, "spans": []}
            for span in scope.get("spans", []):
                start, end = int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"])
                if start <= 0 or end < start:
                    raise ValueError("Invalid span timestamps")
                clean_attributes = attributes(span.get("attributes", []), SPAN_ATTRIBUTES)
                if policy is not None:
                    clean_attributes.extend(content_attributes(span.get("attributes", []), policy))
                values = attribute_values(clean_attributes)
                operation = values.get("gen_ai.operation.name", "otel")
                if operation not in ("invoke_agent", "chat", "execute_tool", "plan", "invoke_workflow"):
                    operation = "otel"
                # Native span names and status messages can themselves contain content.
                clean = {
                    "traceId": hex_id(span.get("traceId"), 32, "traceId"),
                    "spanId": hex_id(span.get("spanId"), 16, "spanId"),
                    "name": operation,
                    "kind": enum_value(span.get("kind", 1), [
                        "SPAN_KIND_UNSPECIFIED", "SPAN_KIND_INTERNAL", "SPAN_KIND_SERVER",
                        "SPAN_KIND_CLIENT", "SPAN_KIND_PRODUCER", "SPAN_KIND_CONSUMER",
                    ]),
                    "startTimeUnixNano": str(start),
                    "endTimeUnixNano": str(end),
                    "attributes": clean_attributes,
                    "status": {"code": enum_value(span.get("status", {}).get("code", 0), [
                        "STATUS_CODE_UNSET", "STATUS_CODE_OK", "STATUS_CODE_ERROR",
                    ])},
                }
                if clean["kind"] not in range(1, 6) or clean["status"]["code"] not in range(3):
                    raise ValueError("Invalid OTLP span kind or status")
                parent = span.get("parentSpanId", "")
                if parent and int(parent, 16) != 0:
                    clean["parentSpanId"] = hex_id(parent, 16, "parentSpanId")
                clean_scope["spans"].append(clean)
            clean_resource["scopeSpans"].append(clean_scope)
        result["resourceSpans"].append(clean_resource)
    return result


def flatten(payload):
    for resource in payload["resourceSpans"]:
        for scope in resource["scopeSpans"]:
            for span in scope["spans"]:
                yield span, resource["resource"], scope["scope"]


def load_trace(path, trace_id, policy=None, require_agent_id=True):
    trace_id = hex_id(trace_id, 32, "traceId")
    spans = {}
    for row in read_jsonl(path):
        for span, resource, scope in flatten(sanitize_otlp(row, policy)):
            if span["traceId"] != trace_id:
                continue
            key = span["spanId"]
            entry = (span, resource, scope)
            if key in spans and spans[key] != entry:
                raise ValueError(f"Conflicting duplicate span: {key}")
            spans[key] = entry
    if not spans:
        raise ValueError(f"No spans found for trace {trace_id}")
    if len(spans) > 2000:
        raise ValueError("This teaching bridge supports at most 2000 spans per trace")
    roots = [
        entry for entry in spans.values()
        if not entry[0].get("parentSpanId")
        and attribute_values(entry[0]["attributes"]).get("gen_ai.operation.name") == "invoke_agent"
    ]
    if len(roots) != 1:
        raise ValueError("Require exactly one top-level invoke_agent span; capture the complete trace")
    agent_id = attribute_values(roots[0][0]["attributes"]).get("gen_ai.agent.id")
    if require_agent_id and (not isinstance(agent_id, str) or not agent_id.strip()):
        raise ValueError("Top-level invoke_agent span has no gen_ai.agent.id")
    if require_agent_id and agent_id == "github.copilot.default":
        raise ValueError("Generic Copilot ID cannot uniquely identify this Custom Agent; do not relabel the trace")
    for span, _, _ in spans.values():
        if span.get("parentSpanId") and span["parentSpanId"] not in spans:
            raise ValueError(f"Trace is incomplete: missing parent for {span['spanId']}")
        visited = set()
        current = span
        while current.get("parentSpanId"):
            if current["spanId"] in visited:
                raise ValueError("Trace contains a cyclic parent chain")
            if current["parentSpanId"] not in spans:
                raise ValueError(f"Trace is incomplete: missing parent for {current['spanId']}")
            visited.add(current["spanId"])
            current = spans[current["parentSpanId"]][0]
        if current["spanId"] != roots[0][0]["spanId"]:
            raise ValueError("Trace contains spans disconnected from the Agent root")
    return agent_id, list(spans.values())


def preview(path, trace_id, agent_name, policy=None, require_complete=False, trace_only=False):
    agent_id, spans = load_trace(path, trace_id, policy, require_agent_id=not trace_only)
    return trace_record(agent_id, spans, trace_id, agent_name, policy, require_complete)


def trace_record(agent_id, spans, trace_id, agent_name, policy=None, require_complete=False,
                 invocation_scope=False):
    root = next(
        span for span, _, _ in spans
        if not span.get("parentSpanId")
        and attribute_values(span["attributes"]).get("gen_ai.operation.name") == "invoke_agent"
    )
    observed_name = attribute_values(root["attributes"]).get("gen_ai.agent.name")
    if observed_name and observed_name != agent_name:
        raise ValueError(f"Trace belongs to agent {observed_name}, not {agent_name}")
    report = completeness(spans, policy, root_span_id=root["spanId"] if invocation_scope else None)
    if require_complete and not report["complete"]:
        raise ValueError("Trace content is incomplete: " + ", ".join(report["missing"]))
    return {
        "agent_name": agent_name,
        "observed_agent_name": observed_name,
        "definition": {"kind": "external", "otel_agent_id": agent_id} if agent_id else None,
        "external_agent_linkable": bool(agent_id) and agent_id != "github.copilot.default",
        "trace_id": trace_id.lower(),
        "span_count": len(spans),
        "content_capture": "reviewed-content" if policy is not None else "metadata-only",
        "completeness": report,
        "uploaded": False,
    }


def make_handler(output, policy=None, on_trace=None, on_error=None, on_hook=None, bearer_token=None,
                 on_status=None, dashboard=None):
    expected_token = None
    if bearer_token is not None:
        if (not isinstance(bearer_token, str)
                or len(bearer_token) < MIN_BEARER_TOKEN_LEN
                or any(ch.isspace() for ch in bearer_token)):
            raise ValueError(
                f"Bearer token must be at least {MIN_BEARER_TOKEN_LEN} non-whitespace characters"
            )
        expected_token = bearer_token.encode("utf-8")
    lock = Lock()
    allowed_post_paths = {"/v1/traces", "/v1/metrics", "/v1/logs"} | ({"/v1/hooks"} if on_hook is not None else set())

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send_json(self, status_code, body_bytes, extra_headers=()):
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            for header_name, header_value in extra_headers:
                self.send_header(header_name, header_value)
            self.send_header("Content-Length", str(len(body_bytes)))
            self.end_headers()
            self.wfile.write(body_bytes)

        def _authorized(self):
            if expected_token is None:
                return True
            header = self.headers.get("Authorization", "")
            if header.startswith("Bearer "):
                candidate = header[7:].encode("utf-8")
                if hmac.compare_digest(candidate, expected_token):
                    return True
            if on_error is not None:
                on_error("Unauthorized")
            self._send_json(
                401, b'{"error":"unauthorized"}',
                extra_headers=(("WWW-Authenticate", "Bearer"),),
            )
            return False

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if dashboard is not None and (path == "/dashboard" or path.startswith("/dashboard/")):
                dashboard.handle(self, path, query)
                return
            if self.path == "/healthz":
                self._send_json(200, b'{"status":"ok"}')
                return
            if self.path == "/v1/status" and on_status is not None:
                if not self._authorized():
                    return
                try:
                    status_doc = dict(on_status())
                    caller_ip = (
                        self.headers.get("X-Envoy-External-Address", "").strip()
                        or self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                        or (self.client_address[0] if self.client_address else "")
                    )
                    if caller_ip and "caller_ip" not in status_doc:
                        status_doc["caller_ip"] = caller_ip
                    payload_bytes = json.dumps(status_doc, ensure_ascii=False, allow_nan=False).encode("utf-8")
                except OSError:
                    self.send_error(500, "Unable to read status")
                    return
                self._send_json(200, payload_bytes)
                return
            self.send_error(404, "Not found")

        def do_POST(self):
            if not self._authorized():
                return
            if self.path not in allowed_post_paths:
                self.send_error(404, "Unsupported OTLP signal")
                return
            if self.headers.get_content_type() != "application/json":
                self.send_error(415, "Use OTLP http/json")
                return
            if self.headers.get("Content-Encoding", "identity") != "identity":
                self.send_error(415, "Compressed OTLP is not supported")
                return
            max_bytes = MAX_HOOK_BODY if self.path == "/v1/hooks" else MAX_BODY
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= max_bytes:
                    self.send_error(413, f"Expected a body of at most {max_bytes} bytes")
                    return
                body = self.rfile.read(length)
                payload = json.loads(body)
                if self.path == "/v1/traces":
                    active_policy = policy() if callable(policy) else policy
                    clean = sanitize_otlp(payload, active_policy)
                    destination = Path(output)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with lock:
                        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                        with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
                            if active_policy is not None:
                                os.fchmod(stream.fileno(), 0o600)
                            stream.write(json.dumps(clean, allow_nan=False) + "\n")
                    if on_trace is not None:
                        on_trace(clean)
                elif self.path == "/v1/hooks":
                    if (not isinstance(payload, dict)
                            or not isinstance(payload.get("event"), str)
                            or not isinstance(payload.get("payload"), dict)
                            or (payload.get("traceparent") is not None
                                and not isinstance(payload.get("traceparent"), str))):
                        raise ValueError("Invalid hook envelope")
                    on_hook(payload["event"], payload["payload"], payload.get("traceparent"))
                # Metrics are acknowledged but not retained by this trace-only bridge.
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                if on_error is not None:
                    on_error(type(error).__name__)
                self.send_error(400, f"Invalid OTLP request ({type(error).__name__})")
                return
            except OSError:
                if on_error is not None:
                    on_error("PersistenceError")
                self.send_error(500, "Unable to persist trace")
                return
            self._send_json(200, b"{}")

    return Handler


def require_connection(project, resource_id):
    if not re.fullmatch(
        r"/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\.Insights/components/[^/]+",
        resource_id, flags=re.IGNORECASE,
    ):
        raise ValueError("Expected an Application Insights component ARM resource ID")
    for connection in project.connections.list(connection_type="AppInsights"):
        if connection.target.rstrip("/").lower() == resource_id.rstrip("/").lower():
            return
    raise ValueError("This Application Insights resource is not connected to the selected Foundry project")


def ensure_registration(project, name, agent_id, create=False):
    from azure.core.exceptions import ResourceNotFoundError
    from azure.ai.projects.models import ExternalAgentDefinition

    try:
        current = project.agents.get(agent_name=name).versions.latest
    except ResourceNotFoundError:
        if not create:
            raise ValueError("External Agent is not registered; run register first")
        return project.agents.create_version(
            agent_name=name,
            description=f"Copilot {name}; native OpenTelemetry identity.",
            definition=ExternalAgentDefinition(otel_agent_id=agent_id),
        )
    if current.definition.kind != "external" or current.definition.otel_agent_id != agent_id:
        raise ValueError("Existing agent registration differs; choose another name rather than overwriting it")
    return current


def register(args):
    record = preview(args.input, args.trace_id, args.agent_name)
    credential, project = get_cloud_client()
    with credential, project:
        require_connection(project, args.application_insights_resource_id)
        agent = ensure_registration(project, args.agent_name, record["definition"]["otel_agent_id"], create=True)
        record.update({
            "project_endpoint": os.environ["AZURE_AI_PROJECT_ENDPOINT"],
            "application_insights_resource_id": args.application_insights_resource_id,
            "registration_id": agent.id,
            "registered": True,
        })
    write_json(args.output, record)
    print(f"External Agent registered: {args.agent_name}; trace has not been uploaded")


def readable_spans(entries):
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.sdk.util.instrumentation import InstrumentationScope
    from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags

    result = []
    for span, resource, scope in entries:
        trace_id = int(span["traceId"], 16)
        context = SpanContext(trace_id, int(span["spanId"], 16), False, TraceFlags(1))
        parent = (
            SpanContext(trace_id, int(span["parentSpanId"], 16), False, TraceFlags(1))
            if span.get("parentSpanId") else None
        )
        values = attribute_values(span["attributes"])
        for key, value in values.items():
            if isinstance(value, str) and key.startswith(("gen_ai.usage.", "github.copilot.")):
                values[key] = int(value)
        result.append(ReadableSpan(
            name=span["name"], context=context, parent=parent,
            kind=SpanKind(span["kind"] - 1),
            start_time=int(span["startTimeUnixNano"]), end_time=int(span["endTimeUnixNano"]),
            attributes=values, resource=Resource(attribute_values(resource["attributes"])),
            status=Status({0: StatusCode.UNSET, 1: StatusCode.OK, 2: StatusCode.ERROR}[span["status"]["code"]]),
            instrumentation_scope=InstrumentationScope(scope["name"]),
        ))
    return result


def upload(args, policy=None):
    if not args.allow_upload:
        raise ValueError("upload requires --allow-upload")
    load_policies = getattr(args, "policies", None) or policy
    if load_policies is not None and not args.allow_upload_content:
        raise ValueError("Content upload also requires --allow-upload-content")
    trace_only = getattr(args, "trace_only", False)
    agent_id, entries = load_trace(args.input, args.trace_id, load_policies, require_agent_id=not trace_only)
    record = trace_record(
        agent_id, entries, args.trace_id, args.agent_name, policy,
        require_complete=args.require_complete,
        invocation_scope=getattr(args, "invocation_scope", False),
    )

    endpoint = os.environ.get("AZURE_AI_PROJECT_ENDPOINT")
    if not endpoint:
        raise ValueError("AZURE_AI_PROJECT_ENDPOINT is required before uploading")
    write_record = getattr(args, "write_record", write_json)
    obs_entries, compacted_spans = observability_entries(entries)
    record.update({
        "exported_span_count": 0, "ingestion_verified": False,
        "observability_compacted_span_count": compacted_spans,
        "project_endpoint": endpoint,
        "application_insights_resource_id": args.application_insights_resource_id,
    })
    record["trace_only"] = trace_only
    write_record(args.output, record)
    if getattr(args, "collector", None) is not None:
        from scripts.collector import forward_entries

        forward_entries(args.collector, obs_entries, record, args.output, write_record)
        return

    from azure.monitor.opentelemetry.exporter import AzureMonitorTraceExporter
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SpanExportResult

    credential, project = get_cloud_client()
    with credential, project:
        require_connection(project, args.application_insights_resource_id)
        if not trace_only:
            ensure_registration(project, args.agent_name, agent_id)
        # Resolve the connection string in memory, never in .env, metadata or logs.
        connection_string = subprocess.run(
            ["az", "resource", "show", "--ids", args.application_insights_resource_id,
             "--query", "properties.ConnectionString", "-o", "tsv"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        if not connection_string or connection_string == "null":
            raise ValueError("Application Insights returned no connection string")
        exporter = AzureMonitorTraceExporter(
            connection_string=connection_string, credential=credential,
            disable_offline_storage=True, tracer_provider=TracerProvider(),
        )
        try:
            spans = readable_spans(obs_entries)
            for offset in range(0, len(spans), 100):
                batch = spans[offset:offset + 100]
                if exporter.export(batch) != SpanExportResult.SUCCESS:
                    raise RuntimeError("Trace export failed; partial progress is saved, do not blindly retry")
                record["exported_span_count"] += len(batch)
                write_record(args.output, record)
            record["uploaded"] = True
            write_record(args.output, record)
        finally:
            exporter.shutdown()
    print(f"Export accepted: trace {args.trace_id}; {len(entries)} spans. Stored ingestion is not yet verified.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--cert", type=Path, required=True)
    serve.add_argument("--key", type=Path, required=True)
    serve.add_argument("--port", type=int, default=4318)
    serve.add_argument("--output", type=Path, default=ROOT / "captures/otlp-traces.jsonl")
    serve.add_argument("--allow-content", action="store_true")
    serve.add_argument("--policy-file", type=Path)
    for name in ("prepare", "register", "upload"):
        command = commands.add_parser(name)
        command.add_argument("--input", type=Path, default=ROOT / "captures/otlp-traces.jsonl")
        command.add_argument("--trace-id", required=True)
        command.add_argument("--agent-name", default="unit-test-generator")
        command.add_argument("--output", type=Path, default=ROOT / f"results/external-{name}.json")
        if name != "register":
            command.add_argument("--allow-content", action="store_true")
            command.add_argument("--policy-file", type=Path)
            command.add_argument("--require-complete", action="store_true")
            command.add_argument("--trace-only", action="store_true",
                                 help="Use native trace IDs without requiring or inventing an Agent ID")
        if name == "upload":
            command.add_argument("--allow-upload-content", action="store_true")
        if name != "prepare":
            command.add_argument("--application-insights-resource-id", required=True)
            command.add_argument("--allow-write" if name == "register" else "--allow-upload", action="store_true")
    args = parser.parse_args()
    policy = None
    if args.command != "register":
        if args.allow_content != bool(args.policy_file):
            parser.error("--allow-content and --policy-file must be used together")
        if getattr(args, "require_complete", False) and not args.allow_content:
            parser.error("--require-complete requires --allow-content and --policy-file")
        if args.command == "upload":
            if args.allow_upload_content and not (args.allow_upload and args.allow_content):
                parser.error("--allow-upload-content requires --allow-upload and --allow-content")
            if args.allow_content and not args.allow_upload_content:
                parser.error("Content upload also requires --allow-upload-content; no authentication attempted")
        if args.allow_content:
            policy = read_policy(args.policy_file)
    if args.command == "serve":
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(args.cert, args.key)
        with ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(args.output, policy)) as server:
            server.socket = context.wrap_socket(server.socket, server_side=True)
            mode = "Reviewed-content" if policy is not None else "Metadata-only"
            print(f"{mode} OTLP/JSON receiver: https://127.0.0.1:{args.port}", flush=True)
            server.serve_forever()
    elif args.command == "prepare":
        record = preview(
            args.input, args.trace_id, args.agent_name, policy, args.require_complete, args.trace_only,
        )
        write_json(args.output, record)
        print(json.dumps(record, indent=2))
    elif args.command == "register":
        if not args.allow_write:
            parser.error("register requires --allow-write; no Azure changes have been made")
        register(args)
    else:
        if not args.allow_upload:
            parser.error("upload requires --allow-upload; no trace has been uploaded")
        upload(args, policy)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)
