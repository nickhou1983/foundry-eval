"""Offline teaching checks and precomputed-response evaluation in Foundry."""

import argparse
import json
import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]


def read_jsonl(path):
    rows = []
    with Path(path).open(encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"{path}:{number}: invalid JSON: {error.msg}") from error
            if not isinstance(row, dict):
                raise ValueError(f"{path}:{number}: expected an object")
            rows.append(row)
    if not rows:
        raise ValueError(f"{path}: empty dataset")
    return rows


def require_text(row, field):
    if not isinstance(row.get(field), str) or not row[field].strip():
        raise ValueError(f"Expected nonempty string '{field}' in {row!r}")
    return row[field]


def load_samples(cases_path, responses_path):
    cases = {}
    for case in read_jsonl(cases_path):
        case_id = require_text(case, "case_id")
        for field in ("query", "ground_truth", "expected_behavior"):
            require_text(case, field)
        if not isinstance(case.get("expected_json"), dict):
            raise ValueError(f"{case_id}: expected_json must be an object")
        if case_id in cases:
            raise ValueError(f"Duplicate case_id: {case_id}")
        cases[case_id] = case
    samples, seen = [], set()
    for row in read_jsonl(responses_path):
        case_id = require_text(row, "case_id")
        client = require_text(row, "client")
        require_text(row, "response")
        if client not in ("cli", "app"):
            raise ValueError(f"{case_id}: client must be cli or app")
        if type(row.get("synthetic")) is not bool:
            raise ValueError(f"{case_id}: synthetic must explicitly be true or false")
        if case_id not in cases:
            raise ValueError(f"Unknown case_id: {case_id}")
        if (case_id, client) in seen:
            raise ValueError(f"Duplicate response: {case_id}/{client}")
        seen.add((case_id, client))
        samples.append({
            "case_id": case_id,
            "client": client,
            "synthetic": row["synthetic"],
            "query": cases[case_id]["query"],
            "response": row["response"],
            "ground_truth": cases[case_id]["ground_truth"],
            "expected_behavior": cases[case_id]["expected_behavior"],
            "expected_json": cases[case_id]["expected_json"],
        })
    return samples


def equal_json(actual, expected):
    # Python otherwise treats True == 1; JSON booleans are not numbers.
    if isinstance(expected, bool):
        return type(actual) is bool and actual == expected
    if isinstance(expected, (int, float)):
        return type(actual) in (int, float) and actual == expected
    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and actual.keys() == expected.keys()
            and all(equal_json(actual[key], value) for key, value in expected.items())
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(equal_json(a, b) for a, b in zip(actual, expected))
        )
    return type(actual) is type(expected) and actual == expected


def score_sample(sample):
    try:
        actual = json.loads(sample["response"])
    except json.JSONDecodeError:
        return {"passed": False, "reason": "Response is not a standalone JSON value"}
    passed = equal_json(actual, sample["expected_json"])
    return {
        "passed": passed,
        "reason": "Matches expected JSON" if passed else "JSON differs from expected answer",
    }


def write_json(path, value):
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def offline(samples, output):
    rows = [
        {**sample, **score_sample(sample)}
        for sample in samples
    ]
    summary = {}
    for client in ("cli", "app"):
        selected = [row for row in rows if row["client"] == client]
        if selected:
            passed = sum(row["passed"] for row in selected)
            summary[client] = {
                "passed": passed, "total": len(selected),
                "pass_rate": passed / len(selected),
            }
    report = {
        "backend": "offline-exact-json-not-foundry",
        "contains_synthetic_data": any(row["synthetic"] for row in rows),
        "paired_cases": sorted(
            {row["case_id"] for row in rows if row["client"] == "cli"}
            & {row["case_id"] for row in rows if row["client"] == "app"}
        ),
        "summary": summary,
        "items": rows,
    }
    write_json(output, report)
    print(json.dumps(report["summary"], indent=2))
    print(f"Offline teaching report (not Foundry scores): {output}")


def cloud_payloads(samples, model):
    fields = ("case_id", "client", "synthetic", "query", "response",
              "ground_truth", "expected_behavior")
    schema = {
        "type": "object",
        "properties": {
            field: {"type": "boolean" if field == "synthetic" else "string"}
            for field in fields
        },
        "required": list(fields),
    }
    evaluation = {
        "name": "copilot-precomputed-responses",
        "data_source_config": {"type": "custom", "item_schema": schema},
        "testing_criteria": [
            {
                "type": "azure_ai_evaluator",
                "name": name,
                "evaluator_name": f"builtin.{name}",
                "initialization_parameters": {"model": model},
                "data_mapping": {
                    "query": "{{item.query}}",
                    "response": "{{item.response}}",
                },
            }
            for name in ("coherence", "relevance")
        ],
    }
    run = {
        "name": "copilot-cli-app",
        "data_source": {
            "type": "jsonl",
            "source": {
                "type": "file_content",
                "content": [
                    {"item": {field: sample[field] for field in fields}}
                    for sample in samples
                ],
            },
        },
    }
    return evaluation, run


def get_cloud_client():
    endpoint = os.environ.get("AZURE_AI_PROJECT_ENDPOINT", "")
    if not endpoint.startswith("https://") or "/api/projects/" not in endpoint:
        raise ValueError("Set AZURE_AI_PROJECT_ENDPOINT to an HTTPS Foundry project endpoint")
    from azure.ai.projects import AIProjectClient
    from azure.identity import DefaultAzureCredential

    credential = DefaultAzureCredential()
    project = AIProjectClient(endpoint=endpoint, credential=credential)
    return credential, project


def submit(samples, model, output):
    evaluation_payload, run_payload = cloud_payloads(samples, model)
    credential, project = get_cloud_client()
    with credential, project, project.get_openai_client() as client:
        evaluation = client.evals.create(**evaluation_payload)
        record = {
            "endpoint": os.environ["AZURE_AI_PROJECT_ENDPOINT"],
            "eval_id": evaluation.id,
        }
        write_json(output, record)
        print(f"Created evaluation {evaluation.id}; saved to {output}", flush=True)
        run = client.evals.runs.create(eval_id=evaluation.id, **run_payload)
        record.update({"run_id": run.id, "status": run.status})
        write_json(output, record)
        print(f"Submitted run {run.id}; status={run.status}; record={output}")


def fetch_results(record_path, output, write_record=write_json):
    record = json.loads(Path(record_path).read_text(encoding="utf-8"))
    endpoint = os.environ.get("AZURE_AI_PROJECT_ENDPOINT", "")
    if record["endpoint"] != endpoint:
        raise ValueError("Configured project endpoint differs from the saved run")
    if not record.get("run_id"):
        raise ValueError("Record has no run_id; run submission did not complete")
    credential, project = get_cloud_client()
    with credential, project, project.get_openai_client() as client:
        run = client.evals.runs.retrieve(
            eval_id=record["eval_id"], run_id=record["run_id"]
        )
        report = {"run": run.model_dump(mode="json")}
        if run.status == "completed":
            report["items"] = [
                item.model_dump(mode="json")
                for item in client.evals.runs.output_items.list(
                    eval_id=record["eval_id"], run_id=record["run_id"]
                )
            ]
        write_record(output, report)
        print(f"status={run.status}; results={output}; report_url={run.report_url}")
        if run.status in ("failed", "canceled"):
            raise RuntimeError(f"Foundry run ended in {run.status}: {run.error}")
        if run.status != "completed":
            print("Still running: repeat the results command later; do not resubmit.")
            return 2
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("offline", "prepare", "submit"):
        sub = subparsers.add_parser(command)
        sub.add_argument("--cases", type=Path, default=ROOT / "data/cases.jsonl")
        sub.add_argument("--responses", type=Path, default=ROOT / "data/demo-responses.jsonl")
        sub.add_argument("--output", type=Path, default=ROOT / f"results/{command}.json")
        if command != "offline":
            sub.add_argument("--model", default=os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME"))
        if command == "submit":
            sub.add_argument("--allow-upload", action="store_true",
                             help="Confirm that all input data is approved for Azure upload")
    sub = subparsers.add_parser("results")
    sub.add_argument("--record", type=Path, default=ROOT / "results/submit.json")
    sub.add_argument("--output", type=Path, default=ROOT / "results/foundry-results.json")
    args = parser.parse_args()
    if args.command == "results":
        return fetch_results(args.record, args.output)
    samples = load_samples(args.cases, args.responses)
    if args.command == "offline":
        offline(samples, args.output)
    else:
        if not args.model or not args.model.strip():
            parser.error("Set --model or AZURE_AI_MODEL_DEPLOYMENT_NAME")
        if args.command == "prepare":
            evaluation, run = cloud_payloads(samples, args.model)
            write_json(args.output, {"evaluation": evaluation, "run": run})
            print(f"Local request preview only, nothing uploaded: {args.output}")
        else:
            if not args.allow_upload:
                parser.error("submit requires --allow-upload after reviewing the data")
            submit(samples, args.model, args.output)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)
