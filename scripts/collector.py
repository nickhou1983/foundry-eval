"""Run the pinned standard Collector and forward already-approved OTLP traces."""

import argparse
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
from urllib.request import Request, urlopen

from scripts.evaluate import ROOT


VERSION = "0.166.0"
ENDPOINT = "https://127.0.0.1:14318"
RUNTIME = ROOT / "results/otel-collector"


def client_context(settings):
    if not isinstance(settings, dict) or settings.get("endpoint") != ENDPOINT:
        raise ValueError("Collector must use the dedicated loopback HTTPS endpoint")
    for key in ("ca_file", "client_cert", "client_key"):
        if not isinstance(settings.get(key), str) or not Path(settings[key]).is_absolute():
            raise ValueError("Collector TLS paths must be explicit absolute paths")
    context = ssl.create_default_context(cafile=settings["ca_file"])
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(settings["client_cert"], settings["client_key"])
    return context


def trace_payload(entries):
    return {"resourceSpans": [
        {"resource": resource, "scopeSpans": [{"scope": scope, "spans": [span]}]}
        for span, resource, scope in entries
    ]}


def post(settings, payload, context=None):
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(body) > 4 * 1024 * 1024:
        raise ValueError("Collector batch exceeds 4 MiB; no request sent")
    request = Request(
        settings["endpoint"] + "/v1/traces", data=body,
        headers={"Content-Type": "application/json"},
    )
    with urlopen(request, context=context or client_context(settings), timeout=30) as response:
        if response.status != 200:
            raise RuntimeError("Collector did not accept the OTLP request")
        result = json.loads(response.read(65537))
    if not isinstance(result, dict):
        raise RuntimeError("Collector returned an invalid OTLP acknowledgement")
    partial = result.get("partialSuccess", {})
    if (not isinstance(partial, dict)
            or str(partial.get("rejectedSpans", 0)) != "0"
            or partial.get("errorMessage")):
        raise RuntimeError("Collector reported partial success; reconcile before replay")


def check(settings):
    post(settings, {"resourceSpans": []})


def forward_entries(settings, entries, record, output, write_record):
    context = client_context(settings)
    batches = [trace_payload(entries[offset:offset + 50])
               for offset in range(0, len(entries), 50)]
    if any(len(json.dumps(batch, ensure_ascii=False, allow_nan=False).encode("utf-8"))
           > 4 * 1024 * 1024 for batch in batches):
        raise ValueError("Collector batch exceeds 4 MiB; no request sent")
    record.update({
        "transport": "collector", "collector_endpoint": settings["endpoint"],
        "collector_accepted": False,
    })
    write_record(output, record)
    for payload in batches:
        post(settings, payload, context)
        record["exported_span_count"] += len(payload["resourceSpans"])
        write_record(output, record)
    record.update(uploaded=True, collector_accepted=True)
    write_record(output, record)
    print(f"Collector accepted trace {record['trace_id']}; Azure ingestion is not yet verified.")


def resolve_connection_string(project, resource_id):
    env_value = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING", "").strip()
    if env_value:
        return env_value
    telemetry = getattr(project, "telemetry", None)
    if telemetry is not None and hasattr(telemetry, "get_application_insights_connection_string"):
        try:
            sdk_value = (telemetry.get_application_insights_connection_string() or "").strip()
            if sdk_value:
                return sdk_value
        except Exception:
            pass
    connection_string = subprocess.run(
        ["az", "resource", "show", "--ids", resource_id,
         "--query", "properties.ConnectionString", "--output", "tsv"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    if not connection_string or connection_string == "null":
        raise ValueError("Application Insights connection string is unavailable")
    return connection_string


def run(args):
    from scripts.auto_evaluate import authorized, configuration, private_directory
    from scripts.evaluate import get_cloud_client
    from scripts.external_agent import require_connection

    config = authorized(configuration(args.state))
    if config.get("upload_transport", "sdk") != "collector":
        raise ValueError("Run configure-collector before starting the Collector")
    client_context(config["collector"])
    binary = args.binary.resolve()
    version = subprocess.run(
        [str(binary), "--version"], check=True, capture_output=True, text=True,
    ).stdout
    if version.strip() != f"otelcol-contrib version {VERSION}":
        raise ValueError(f"Collector version must be {VERSION}")
    credential, project = get_cloud_client()
    with credential, project:
        require_connection(project, config["application_insights_resource_id"])
        connection_string = resolve_connection_string(project, config["application_insights_resource_id"])
    storage = args.storage_dir.resolve()
    private_directory(storage)
    environment = {
        **os.environ,
        "APPLICATIONINSIGHTS_CONNECTION_STRING": connection_string,
        "OTEL_COLLECTOR_STORAGE": str(storage),
        "OTEL_COLLECTOR_SERVER_CERT": str(args.cert.resolve()),
        "OTEL_COLLECTOR_SERVER_KEY": str(args.key.resolve()),
        "OTEL_COLLECTOR_CA": config["collector"]["ca_file"],
    }
    command = [str(binary), "--config", str(ROOT / "deployment/otel/collector.yaml")]
    validation = subprocess.run(
        [str(binary), "validate", *command[1:]], env=environment,
        capture_output=True, text=True,
    )
    if validation.returncode:
        detail = validation.stderr.replace(connection_string, "<redacted>")
        raise RuntimeError("Collector configuration validation failed: " + detail)
    if args.validate:
        print(f"Standard Collector {VERSION}: configuration and resource binding validated.")
        return
    os.umask(0o077)
    print(f"Starting standard Collector {VERSION} at {ENDPOINT} (mTLS required)", flush=True)
    os.execve(binary, command, environment)


def main():
    from scripts.auto_evaluate import STATE

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=STATE)
    parser.add_argument("--binary", type=Path, default=RUNTIME / "bin/otelcol-contrib")
    parser.add_argument("--cert", type=Path, default=ROOT / "captures/otel-cert.pem")
    parser.add_argument("--key", type=Path, default=ROOT / "captures/otel-key.pem")
    parser.add_argument("--storage-dir", type=Path, default=RUNTIME / "storage")
    parser.add_argument("--validate", action="store_true")
    run(parser.parse_args())


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, ImportError) as error:
        print(f"collector error_type={type(error).__name__}; "
              "check Azure login, approved configuration, TLS files and Collector version", file=sys.stderr)
        raise SystemExit(1)
