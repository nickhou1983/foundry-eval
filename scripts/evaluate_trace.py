"""Configure and run a single approved native-trace Task Adherence evaluation."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time

from scripts.evaluate import ROOT, fetch_results, get_cloud_client, write_json
from scripts.external_agent import (
    ensure_registration, hex_id, load_trace, require_connection, trace_record,
)
from scripts.trace_content import read_policy


def evaluation_payload(model):
    return {
        "name": "unit-test-generator-task-adherence",
        "data_source_config": {"type": "azure_ai_source", "scenario": "traces"},
        "testing_criteria": [{
            "type": "azure_ai_evaluator",
            "name": "task_adherence",
            "evaluator_name": "builtin.task_adherence",
            "initialization_parameters": {"deployment_name": model},
            "data_mapping": {
                "query": "{{item.query}}", "response": "{{item.response}}",
                "tool_definitions": "{{item.tool_definitions}}",
            },
        }],
    }


def configure(args):
    if not args.allow_write:
        raise ValueError("configure requires --allow-write")
    if args.output.exists():
        raise ValueError("Configuration record already exists; reuse it instead of creating duplicates")
    credential, project = get_cloud_client()
    with credential, project, project.get_openai_client() as client:
        require_connection(project, args.application_insights_resource_id)
        agent = ensure_registration(project, args.agent_name, args.otel_agent_id, create=True)
        record = {
            "endpoint": os.environ["AZURE_AI_PROJECT_ENDPOINT"],
            "agent_name": args.agent_name, "registration_id": agent.id,
            "otel_agent_id": agent.definition.otel_agent_id,
            "association_status": "pending-native-agent-id",
            "application_insights_resource_id": args.application_insights_resource_id,
            "model": args.model,
        }
        write_json(args.output, record)
        evaluation = client.evals.create(**evaluation_payload(args.model))
        record["eval_id"] = evaluation.id
        write_json(args.output, record)
    print(f"External Agent registered; native trace association is pending. Evaluation: {evaluation.id}")


def verify_ingestion(credential, resource_id, trace_id, span_ids):
    from urllib.request import Request, urlopen

    trace_id = hex_id(trace_id, 32, "traceId")
    # Query only IDs and content-presence booleans; never download captured prompts.
    query = (
        "union isfuzzy=true dependencies, requests "
        f"| where timestamp > ago(24h) and operation_Id == '{trace_id}' "
        "| project span_id=id, operation=tostring(customDimensions['gen_ai.operation.name']), "
        "input_present=isnotempty(tostring(customDimensions['gen_ai.input.messages'])), "
        "output_present=isnotempty(tostring(customDimensions['gen_ai.output.messages']))"
    )
    token = credential.get_token("https://api.loganalytics.io/.default").token
    app_id = resource_id.replace("/providers/Microsoft.Insights/components/", "/providers/microsoft.insights/components/")
    request = Request(
        "https://api.loganalytics.azure.com/v1" + app_id + "/query",
        data=json.dumps({"query": query, "timespan": "P1D"}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urlopen(request, timeout=60) as response:
        result = json.load(response)
    if "error" in result:
        raise RuntimeError("Application Insights query returned an error; ingestion is not verified")
    seen = set()
    root_content = False
    for table in result["tables"]:
        columns = [column["name"] for column in table["columns"]]
        for row in table["rows"]:
            value = dict(zip(columns, row))
            seen.add(value["span_id"].strip("|.").lower())
            root_content |= (
                value["operation"] == "invoke_agent"
                and value["input_present"] and value["output_present"]
            )
    return span_ids <= seen and root_content, len(seen)


def run_evaluation(args):
    if not args.allow_evaluate:
        raise ValueError("run requires --allow-evaluate")
    if args.output.exists():
        raise ValueError("Run record already exists; resume results instead of submitting again")
    config = json.loads(args.config.read_text(encoding="utf-8"))
    exported = json.loads(args.upload_record.read_text(encoding="utf-8"))
    endpoint = os.environ.get("AZURE_AI_PROJECT_ENDPOINT")
    if config["endpoint"] != endpoint or exported["project_endpoint"] != endpoint:
        raise ValueError("Evaluation and uploaded trace must belong to the configured project")
    trace_id = hex_id(exported["trace_id"], 32, "traceId")
    if not exported["uploaded"] or exported["content_capture"] != "reviewed-content":
        raise ValueError("An approved content upload must complete before evaluation")
    policy = read_policy(args.policy_file)
    agent_id, entries = load_trace(args.input, trace_id, policy, require_agent_id=False)
    trace_record(agent_id, entries, trace_id, config["agent_name"], policy, require_complete=True)
    span_ids = {span["spanId"] for span, _, _ in entries}
    credential, project = get_cloud_client()
    with credential, project, project.get_openai_client() as client:
        require_connection(project, config["application_insights_resource_id"])
        deadline = time.monotonic() + args.ingestion_timeout
        while True:
            stored, count = verify_ingestion(
                credential, config["application_insights_resource_id"], trace_id, span_ids,
            )
            if stored:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("Ingestion not yet verified; no evaluation run submitted")
            print(f"Waiting for stored trace: {count}/{len(span_ids)} spans", flush=True)
            time.sleep(30)
        exported.update({"ingestion_verified": True, "stored_span_count": count})
        write_json(args.upload_record, exported)
        record = {
            "endpoint": endpoint, "eval_id": config["eval_id"],
            "trace_id": trace_id, "agent_name": config["agent_name"],
            "started_at": datetime.now(timezone.utc).isoformat(),
            "input": str(args.input), "ingestion_verified": True,
        }
        write_json(args.output, record)
        run = client.evals.runs.create(
            eval_id=config["eval_id"], name="copilot-native-trace-task-adherence",
            data_source={"type": "azure_ai_traces", "trace_ids": [trace_id], "lookback_hours": 24},
        )
        record.update({"run_id": run.id, "status": run.status})
        write_json(args.output, record)
    print(f"Submitted trace evaluation {run.id}; record={args.output}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    config = commands.add_parser("configure")
    config.add_argument("--agent-name", default="unit-test-generator")
    config.add_argument("--otel-agent-id", required=True, help="Expected future native ID; no spans are rewritten")
    config.add_argument("--application-insights-resource-id", required=True)
    config.add_argument("--model", default=os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME"))
    config.add_argument("--allow-write", action="store_true")
    config.add_argument("--output", type=Path, default=ROOT / "results/trace-evaluation-config.json")
    run = commands.add_parser("run")
    run.add_argument("--config", type=Path, default=ROOT / "results/trace-evaluation-config.json")
    run.add_argument("--upload-record", type=Path, default=ROOT / "results/external-upload.json")
    run.add_argument("--input", type=Path, required=True)
    run.add_argument("--policy-file", type=Path, required=True)
    run.add_argument("--allow-evaluate", action="store_true")
    run.add_argument("--ingestion-timeout", type=int, default=600)
    run.add_argument("--output", type=Path, default=ROOT / "results/trace-evaluation-run.json")
    results = commands.add_parser("results")
    results.add_argument("--record", type=Path, default=ROOT / "results/trace-evaluation-run.json")
    results.add_argument("--output", type=Path, default=ROOT / "results/trace-evaluation-results.json")
    results.add_argument("--wait", action="store_true")
    results.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args()
    if args.command == "configure":
        if not args.model or not args.model.strip():
            parser.error("--model is required")
        configure(args)
    elif args.command == "run":
        if args.ingestion_timeout < 0:
            parser.error("--ingestion-timeout must be nonnegative")
        run_evaluation(args)
    else:
        deadline = time.monotonic() + args.timeout
        while True:
            status = fetch_results(args.record, args.output)
            report = json.loads(args.output.read_text(encoding="utf-8"))
            record = json.loads(args.record.read_text(encoding="utf-8"))
            record.update({
                "status": report["run"]["status"],
                "report_url": report["run"].get("report_url"),
                "result_counts": report["run"].get("result_counts"),
            })
            write_json(args.record, record)
            if status != 2 or not args.wait or time.monotonic() >= deadline:
                return status
            time.sleep(30)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
