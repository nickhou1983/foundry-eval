"""Controlled GenAI message filtering and local evidence checks."""

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path


MAX_CONTENT_BYTES = 8 * 1024
MAX_INPUT_BYTES = 1024 * 1024
CONTENT_ATTRIBUTES = {
    "gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.tool.definitions",
    "gen_ai.tool.call.arguments", "gen_ai.tool.call.result",
}


@dataclass(frozen=True)
class ContentPolicy:
    text: str = field(repr=False)
    filename: str
    sha256: str


def read_policy(path):
    path = Path(path)
    if not path.name.endswith(".agent.md"):
        raise ValueError("--policy-file must be a reviewed .agent.md file")
    text = path.read_text(encoding="utf-8")
    if text.startswith("---\n"):
        _, separator, text = text[4:].partition("\n---\n")
        if not separator:
            raise ValueError("Custom Agent frontmatter is not closed")
    text = text.strip()
    if not text or len(text.encode("utf-8")) > MAX_CONTENT_BYTES:
        raise ValueError("Custom Agent policy must contain 1-8192 UTF-8 bytes")
    return ContentPolicy(text, path.name, hashlib.sha256(text.encode("utf-8")).hexdigest())


def json_value(value, key):
    if not isinstance(value, str) or len(value.encode("utf-8")) > MAX_INPUT_BYTES:
        raise ValueError(f"{key} must be JSON encoded in at most 1 MiB")
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        raise ValueError(f"{key} contains invalid JSON") from None


def json_array(value, key):
    decoded = json_value(value, key)
    if not isinstance(decoded, list) or len(decoded) > 256:
        raise ValueError(f"{key} must contain an array of at most 256 items")
    return decoded


def clean_parts(parts):
    if not isinstance(parts, list) or len(parts) > 256:
        raise ValueError("Message parts must be an array of at most 256 items")
    result = []
    for part in parts:
        if not isinstance(part, dict):
            raise ValueError("Each message part must be an object")
        kind = part.get("type")
        if kind in ("reasoning", "thinking"):
            continue
        if kind == "text":
            content = part.get("content")
            if not isinstance(content, str):
                raise ValueError("Text parts require string content")
            result.append({"type": kind, "content": content})
        elif kind in ("tool_call", "tool_call_response"):
            clean = {"type": kind}
            for key in ("id", "name") if kind == "tool_call" else ("id",):
                if key in part:
                    if part[key] is not None and not isinstance(part[key], str):
                        raise ValueError("Tool IDs and names must be strings")
                    clean[key] = part[key]
            key = "arguments" if kind == "tool_call" else "response"
            if key in part:
                clean[key] = part[key]
            result.append(clean)
        else:
            raise ValueError("Unsupported message part; use text/tool_call/tool_call_response")
    return result


def clean_messages(value, key, policy):
    result = []
    for message in json_array(value, key):
        if not isinstance(message, dict):
            raise ValueError(f"{key} messages must be objects")
        role = message.get("role")
        if role not in ("system", "developer", "user", "assistant", "tool"):
            raise ValueError(f"{key} contains an unsupported role")
        if role in ("system", "developer"):
            # Only the authored policy excerpt is retained, never the surrounding prompt.
            parts = message.get("parts", [])
            if not isinstance(parts, list):
                raise ValueError("System message parts must be an array")
            text = "\n".join(
                part["content"] for part in parts
                if isinstance(part, dict) and part.get("type") == "text"
                and isinstance(part.get("content"), str)
            )
            if key == "gen_ai.input.messages" and policy.text in text.replace("\r\n", "\n"):
                result.append({"role": "system", "parts": [{"type": "text", "content": policy.text}]})
            continue
        if "parts" not in message:
            raise ValueError(f"{key} requires GenAI messages with parts, not provider-specific messages")
        result.append({"role": role, "parts": clean_parts(message["parts"])})
    return result


def content_attributes(items, policy):
    raw = {}
    for item in items:
        key = item.get("key")
        if key in CONTENT_ATTRIBUTES or key == "gen_ai.system_instructions":
            if key in raw:
                raise ValueError(f"Duplicate content attribute: {key}")
            value = item.get("value")
            if not isinstance(value, dict) or set(value) != {"stringValue"}:
                raise ValueError(f"{key} requires an OTLP stringValue")
            raw[key] = value["stringValue"]
    clean = {}
    for key in ("gen_ai.input.messages", "gen_ai.output.messages"):
        if key in raw:
            clean[key] = clean_messages(raw[key], key, policy)
    if "gen_ai.system_instructions" in raw:
        parts = json_array(raw["gen_ai.system_instructions"], "gen_ai.system_instructions")
        text = "\n".join(
            part["content"] for part in parts
            if isinstance(part, dict) and part.get("type") == "text"
            and isinstance(part.get("content"), str)
        )
        if policy.text in text.replace("\r\n", "\n"):
            messages = clean.setdefault("gen_ai.input.messages", [])
            if not any(message["role"] == "system" for message in messages):
                messages.insert(0, {"role": "system", "parts": [{"type": "text", "content": policy.text}]})
    if "gen_ai.tool.definitions" in raw:
        tools = []
        for tool in json_array(raw["gen_ai.tool.definitions"], "gen_ai.tool.definitions"):
            if not isinstance(tool, dict) or tool.get("type") != "function":
                raise ValueError("Tool definitions must use the GenAI function schema")
            if not isinstance(tool.get("name"), str) or not tool["name"].strip():
                raise ValueError("Tool definitions require a name")
            if "parameters" in tool and not isinstance(tool["parameters"], dict):
                raise ValueError("Tool definition parameters must be an object")
            if "description" in tool and not isinstance(tool["description"], str):
                raise ValueError("Tool definition descriptions must be strings")
            tools.append({key: tool[key] for key in ("type", "name", "description", "parameters") if key in tool})
        clean["gen_ai.tool.definitions"] = tools
    for key in ("gen_ai.tool.call.arguments", "gen_ai.tool.call.result"):
        if key in raw:
            clean[key] = json_value(raw[key], key)
    result = []
    for key, value in clean.items():
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode("utf-8")) > MAX_CONTENT_BYTES:
            raise ValueError(f"Filtered {key} exceeds 8192 UTF-8 bytes; content was not truncated")
        result.append({"key": key, "value": {"stringValue": encoded}})
    return result


def invocation_entries(entries, span_id):
    """Select an invocation's evidence without borrowing nested agents' tools."""
    indexed = {span["spanId"]: (span, resource, scope) for span, resource, scope in entries}
    if span_id not in indexed:
        raise ValueError("Invocation span is not present")
    root = indexed[span_id][0]
    values = {item["key"]: next(iter(item["value"].values())) for item in root["attributes"]}
    if values.get("gen_ai.operation.name") != "invoke_agent":
        raise ValueError("Selected span is not an invoke_agent")
    selected = [indexed[span_id]]
    for entry in entries:
        span = entry[0]
        if span["spanId"] == span_id:
            continue
        current, visited = span, set()
        while current["spanId"] != span_id:
            if current["spanId"] in visited:
                raise ValueError("Cyclic invocation ancestry")
            visited.add(current["spanId"])
            metadata = {
                item["key"]: next(iter(item["value"].values()))
                for item in current["attributes"]
            }
            if metadata.get("gen_ai.operation.name") == "invoke_agent":
                break
            parent = current.get("parentSpanId")
            if parent not in indexed:
                break
            current = indexed[parent][0]
        if current["spanId"] == span_id:
            selected.append(entry)
    return selected


def completeness(entries, policy=None, root_span_id=None):
    if root_span_id is not None:
        entries = invocation_entries(entries, root_span_id)
        root = entries[0][0]
    else:
        root = next(span for span, _, _ in entries if not span.get("parentSpanId"))
    values = {item["key"]: next(iter(item["value"].values())) for item in root["attributes"]}
    inputs = json.loads(values.get("gen_ai.input.messages", "[]"))
    outputs = json.loads(values.get("gen_ai.output.messages", "[]"))
    missing = set()

    def has_text(message):
        return any(part["type"] == "text" and part["content"].strip() for part in message["parts"])

    observed_policy = policy is not None and any(
        message["role"] == "system"
        and any(part.get("content") == policy.text for part in message["parts"])
        for message in inputs
    )
    if not observed_policy:
        missing.add("approved_policy_not_observed_on_root")
    if not any(message["role"] == "user" and has_text(message) for message in inputs):
        missing.add("root_user_task_missing")
    if (not outputs or outputs[-1]["role"] != "assistant" or not has_text(outputs[-1])
            or any(part["type"] == "tool_call" for part in outputs[-1]["parts"])):
        missing.add("root_final_assistant_response_missing")
    if not isinstance(values.get("gen_ai.conversation.id"), str) or not values["gen_ai.conversation.id"].strip():
        missing.add("root_conversation_id_missing")
    calls, responses = {}, {}
    evidence_inputs = inputs
    if root_span_id is not None:
        user_indices = [index for index, message in enumerate(inputs) if message["role"] == "user"]
        if user_indices:
            evidence_inputs = inputs[user_indices[-1] + 1:]
    for message in evidence_inputs + outputs:
        for part in message["parts"]:
            kind = part["type"]
            if kind not in ("tool_call", "tool_call_response"):
                continue
            call_id = part.get("id")
            if not call_id:
                missing.add("tool_call_id_missing")
                continue
            target = calls if kind == "tool_call" else responses
            if call_id in target and target[call_id] != part:
                missing.add("conflicting_tool_evidence")
            if kind == "tool_call" and (not part.get("name") or part.get("arguments") is None):
                missing.add("tool_name_or_arguments_missing")
            if kind == "tool_call" and message["role"] != "assistant":
                missing.add("tool_call_not_assistant_message")
            if kind == "tool_call_response" and call_id not in calls:
                missing.add("tool_result_precedes_call")
            if kind == "tool_call_response" and part.get("response") is None:
                missing.add("tool_response_content_missing")
            target[call_id] = part
    if calls.keys() - responses.keys():
        missing.add("tool_results_missing")
    if responses.keys() - calls.keys():
        missing.add("tool_calls_missing")
    if root_span_id is not None and calls and not json.loads(values.get("gen_ai.tool.definitions", "[]")):
        missing.add("tool_definitions_missing")
    tool_span_count = 0
    tool_span_calls = set()
    for span, _, _ in entries:
        metadata = {item["key"]: next(iter(item["value"].values())) for item in span["attributes"]}
        if metadata.get("gen_ai.operation.name") != "execute_tool":
            continue
        tool_span_count += 1
        call_id = metadata.get("gen_ai.tool.call.id")
        tool_span_calls.add(call_id)
        if not call_id:
            missing.add("tool_span_call_id_missing")
        elif call_id not in calls or call_id not in responses:
            missing.add("tool_span_evidence_missing_on_root")
        elif metadata.get("gen_ai.tool.name") != calls[call_id].get("name"):
            missing.add("tool_span_name_mismatch")
        else:
            for key, expected in (
                ("gen_ai.tool.call.arguments", calls[call_id].get("arguments")),
                ("gen_ai.tool.call.result", responses[call_id].get("response")),
            ):
                if key in metadata and json.loads(metadata[key]) != expected:
                    missing.add("tool_span_content_mismatch")
    if root_span_id is not None and calls.keys() - tool_span_calls:
        missing.add("tool_spans_missing")
    return {
        "complete": not missing,
        "missing": sorted(missing),
        "policy": None if policy is None else {
            "filename": policy.filename, "sha256": policy.sha256,
            "provenance": "captured-policy-excerpt" if observed_policy else "reference-only",
            "observed_on_root": observed_policy,
        },
        "tool_call_count": len(calls),
        "tool_result_count": len(responses),
        "tool_span_count": tool_span_count,
        "scope": "retained-root-evidence-not-runtime-policy-enforcement",
    }


def invocation_sample(entries, span_id, policy):
    report = completeness(entries, policy, root_span_id=span_id)
    if not report["complete"]:
        raise ValueError("Invocation evidence incomplete: " + ", ".join(report["missing"]))
    root = invocation_entries(entries, span_id)[0][0]
    values = {item["key"]: next(iter(item["value"].values())) for item in root["attributes"]}
    inputs = json.loads(values["gen_ai.input.messages"])
    outputs = json.loads(values["gen_ai.output.messages"])
    last_user = max(index for index, message in enumerate(inputs) if message["role"] == "user")

    def messages(source):
        result = []
        for message in source:
            content = []
            converted = {"role": message["role"], "content": content}
            for part in message["parts"]:
                if part["type"] == "text":
                    content.append({"type": "text", "text": part["content"]})
                elif part["type"] == "tool_call":
                    content.append({"type": "tool_call", "tool_call": {
                        "id": part["id"], "type": "function",
                        "function": {"name": part["name"], "arguments": part["arguments"]},
                    }})
                else:
                    # A tool result message has one call ID in the evaluator schema.
                    if "tool_call_id" in converted and converted["tool_call_id"] != part["id"]:
                        raise ValueError("Multiple tool result IDs in one message are unsupported")
                    converted["tool_call_id"] = part["id"]
                    value = part["response"]
                    content.append({"type": "tool_result", "tool_result": (
                        value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                    )})
            result.append(converted)
        return result

    tools = json.loads(values.get("gen_ai.tool.definitions", "[]"))
    return {
        "query": messages(inputs[:last_user + 1]),
        "response": messages(inputs[last_user + 1:] + outputs),
        "tool_definitions": [
            {"type": "function", "function": {
                key: value for key, value in tool.items() if key != "type"
            }} for tool in tools
        ],
    }
