"""Controlled GenAI message filtering and local evidence checks."""

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path

from scripts.evaluate import equal_json


MAX_POLICY_BYTES = 8 * 1024
MAX_OBSERVABILITY_BYTES = 8 * 1024
MAX_CONTENT_BYTES = 1024 * 1024
MAX_INPUT_BYTES = 1024 * 1024
MAX_ARRAY_ITEMS = 512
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
    if not text or len(text.encode("utf-8")) > MAX_POLICY_BYTES:
        raise ValueError("Custom Agent policy must contain 1-8192 UTF-8 bytes")
    return ContentPolicy(text, path.name, hashlib.sha256(text.encode("utf-8")).hexdigest())


def json_value(value, key):
    if not isinstance(value, str) or len(value.encode("utf-8")) > MAX_INPUT_BYTES:
        raise ValueError(f"{key} must be JSON encoded in at most 1 MiB")
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        raise ValueError(f"{key} contains invalid JSON") from None


def json_or_text_value(value, key):
    if not isinstance(value, str) or len(value.encode("utf-8")) > MAX_INPUT_BYTES:
        raise ValueError(f"{key} must be a UTF-8 string of at most 1 MiB")
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        return value


def json_array(value, key):
    decoded = json_value(value, key)
    if not isinstance(decoded, list) or len(decoded) > MAX_ARRAY_ITEMS:
        raise ValueError(f"{key} must contain an array of at most {MAX_ARRAY_ITEMS} items")
    return decoded


def clean_parts(parts):
    if not isinstance(parts, list) or len(parts) > MAX_ARRAY_ITEMS:
        raise ValueError(f"Message parts must be an array of at most {MAX_ARRAY_ITEMS} items")
    result = []
    for part in parts:
        if not isinstance(part, dict):
            raise ValueError("Each message part must be an object")
        kind = part.get("type")
        if kind in ("reasoning", "thinking", "compaction"):
            continue
        if kind == "text":
            content = part.get("content")
            if not isinstance(content, str):
                raise ValueError("Text parts require string content")
            result.append({"type": kind, "content": content})
        elif kind in ("tool_call", "server_tool_call", "custom_tool_call"):
            clean = {"type": "tool_call"}
            for key in ("id", "name"):
                if key in part:
                    if part[key] is not None and not isinstance(part[key], str):
                        raise ValueError("Tool IDs and names must be strings")
                    clean[key] = part[key]
            if "arguments" in part:
                clean["arguments"] = part["arguments"]
            elif "input" in part:
                clean["arguments"] = part["input"]
            result.append(clean)
        elif kind in ("tool_call_response", "server_tool_call_response", "custom_tool_call_output"):
            clean = {"type": "tool_call_response"}
            if "id" in part:
                if part["id"] is not None and not isinstance(part["id"], str):
                    raise ValueError("Tool IDs and names must be strings")
                clean["id"] = part["id"]
            if "response" in part:
                clean["response"] = part["response"]
            elif "output" in part:
                clean["response"] = part["output"]
            result.append(clean)
        else:
            raise ValueError("Unsupported message part; use text/tool_call/tool_call_response")
    return result


def _policy_tuple(policy):
    if policy is None:
        return ()
    if isinstance(policy, ContentPolicy):
        return (policy,)
    return tuple(policy)


def clean_messages(value, key, policy):
    policies = _policy_tuple(policy)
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
            if key == "gen_ai.input.messages":
                normalized = text.replace("\r\n", "\n")
                for candidate in policies:
                    if candidate.text in normalized:
                        result.append({"role": "system", "parts": [{"type": "text", "content": candidate.text}]})
                        break
            continue
        if "parts" not in message:
            raise ValueError(f"{key} requires GenAI messages with parts, not provider-specific messages")
        result.append({"role": role, "parts": clean_parts(message["parts"])})
    return result


def content_attributes(items, policy):
    policies = _policy_tuple(policy)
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
            clean[key] = clean_messages(raw[key], key, policies)
    if "gen_ai.system_instructions" in raw:
        parts = json_array(raw["gen_ai.system_instructions"], "gen_ai.system_instructions")
        text = "\n".join(
            part["content"] for part in parts
            if isinstance(part, dict) and part.get("type") == "text"
            and isinstance(part.get("content"), str)
        )
        normalized = text.replace("\r\n", "\n")
        for candidate in policies:
            if candidate.text in normalized:
                messages = clean.setdefault("gen_ai.input.messages", [])
                if not any(message["role"] == "system" for message in messages):
                    messages.insert(0, {"role": "system", "parts": [{"type": "text", "content": candidate.text}]})
                break
    if "gen_ai.tool.definitions" in raw:
        tools = []
        for tool in json_array(raw["gen_ai.tool.definitions"], "gen_ai.tool.definitions"):
            if not isinstance(tool, dict) or tool.get("type") not in ("function", "custom"):
                raise ValueError("Tool definitions must use the GenAI function schema")
            if not isinstance(tool.get("name"), str) or not tool["name"].strip():
                raise ValueError("Tool definitions require a name")
            if "parameters" in tool and not isinstance(tool["parameters"], dict):
                raise ValueError("Tool definition parameters must be an object")
            if "description" in tool and not isinstance(tool["description"], str):
                raise ValueError("Tool definition descriptions must be strings")
            normalized_tool = {"type": "function", "name": tool["name"]}
            for key in ("description", "parameters"):
                if key in tool:
                    normalized_tool[key] = tool[key]
            tools.append(normalized_tool)
        clean["gen_ai.tool.definitions"] = tools
    for key in ("gen_ai.tool.call.arguments", "gen_ai.tool.call.result"):
        if key in raw:
            clean[key] = json_or_text_value(raw[key], key)
    result = []
    for key, value in clean.items():
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode("utf-8")) > MAX_CONTENT_BYTES:
            raise ValueError(f"Filtered {key} exceeds 1 MiB; content was not truncated")
        result.append({"key": key, "value": {"stringValue": encoded}})
    return result


def _compact_json_attribute(key, raw_value, max_bytes):
    encoded_bytes = len(raw_value.encode("utf-8"))
    if encoded_bytes <= max_bytes:
        return raw_value, False
    decoded = json.loads(raw_value)
    if key == "gen_ai.tool.definitions" and isinstance(decoded, list):
        minimal = [
            {"type": "function", "name": item["name"]}
            for item in decoded if isinstance(item, dict) and isinstance(item.get("name"), str)
        ]
        while minimal:
            candidate = json.dumps(minimal, ensure_ascii=False, allow_nan=False)
            if len(candidate.encode("utf-8")) <= max_bytes:
                return candidate, True
            minimal = minimal[:-1]
        return "[]", True
    if key in ("gen_ai.input.messages", "gen_ai.output.messages") and isinstance(decoded, list):
        for text_limit in (512, 128, 32, 0):
            compacted = []
            for message in decoded:
                if not isinstance(message, dict):
                    continue
                parts = []
                for part in message.get("parts", []):
                    if not isinstance(part, dict):
                        continue
                    kind = part.get("type")
                    if kind == "text":
                        content = str(part.get("content", ""))
                        if len(content) > text_limit:
                            content = (content[:text_limit] + f"...[compacted {len(content)} chars]") if text_limit else "[compacted]"
                        parts.append({"type": "text", "content": content})
                    elif kind == "tool_call":
                        entry = {"type": "tool_call"}
                        for field_name in ("id", "name"):
                            if field_name in part:
                                entry[field_name] = part[field_name]
                        if "arguments" in part:
                            arg_bytes = len(json.dumps(part["arguments"], ensure_ascii=False).encode("utf-8"))
                            entry["arguments"] = part["arguments"] if (text_limit >= 512 and arg_bytes <= 256) else {"_compacted_bytes": arg_bytes}
                        parts.append(entry)
                    elif kind == "tool_call_response":
                        entry = {"type": "tool_call_response"}
                        if "id" in part:
                            entry["id"] = part["id"]
                        resp_bytes = len(json.dumps(part.get("response", ""), ensure_ascii=False).encode("utf-8"))
                        entry["response"] = f"[compacted {resp_bytes} bytes]"
                        parts.append(entry)
                compacted.append({"role": message.get("role", "user"), "parts": parts})
            while compacted:
                candidate = json.dumps(compacted, ensure_ascii=False, allow_nan=False)
                if len(candidate.encode("utf-8")) <= max_bytes:
                    return candidate, True
                compacted = compacted[:-1]
        return "[]", True
    for preview_chars in (512, 128, 0):
        envelope = {
            "_observability_compacted": True,
            "original_utf8_bytes": encoded_bytes,
        }
        if preview_chars:
            envelope["preview"] = raw_value[:preview_chars]
        candidate = json.dumps(envelope, ensure_ascii=False, allow_nan=False)
        if len(candidate.encode("utf-8")) <= max_bytes:
            return candidate, True
    return "{}", True


def observability_entries(entries, max_bytes=MAX_OBSERVABILITY_BYTES):
    """Build an 8 KiB-safe copy for Application Insights without mutating local evidence."""
    prepared = []
    compacted_spans = 0
    for span, resource, scope in entries:
        new_attributes = []
        span_compacted = False
        for item in span["attributes"]:
            key = item.get("key")
            value = item.get("value", {})
            if key in CONTENT_ATTRIBUTES and isinstance(value.get("stringValue"), str):
                compacted_str, changed = _compact_json_attribute(key, value["stringValue"], max_bytes)
                new_attributes.append({"key": key, "value": {"stringValue": compacted_str}})
                span_compacted = span_compacted or changed
            else:
                new_attributes.append(item)
        if span_compacted:
            compacted_spans += 1
            new_attributes.append({"key": "eval.observability.compacted", "value": {"stringValue": "true"}})
            prepared.append(({**span, "attributes": new_attributes}, resource, scope))
        else:
            prepared.append((span, resource, scope))
    return prepared, compacted_spans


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


def tool_result(value):
    """Decode observed Copilot text-result envelopes, retaining other JSON values."""
    if (isinstance(value, dict) and isinstance(value.get("content"), str)
            and (set(value) == {"content"}
                 or (set(value) == {"content", "contents", "structuredContent"}
                     and isinstance(value["contents"], list)
                     and isinstance(value["structuredContent"], dict)))):
        return value["content"]
    return value


def _arguments_equal(left, right):
    if equal_json(left, right):
        return True
    for first, second in ((left, right), (right, left)):
        if isinstance(first, str):
            try:
                if equal_json(json.loads(first), second):
                    return True
            except ValueError:
                pass
            if isinstance(second, dict) and set(second) == {"input"} and equal_json(first, second["input"]):
                return True
    return False


def _delegated_parent_task(all_entries, root_span):
    parent_id = root_span.get("parentSpanId")
    if not parent_id:
        return None, None, None
    indexed = {span["spanId"]: span for span, _, _ in all_entries}
    visited = set()
    while parent_id and parent_id in indexed and parent_id not in visited:
        visited.add(parent_id)
        parent = indexed[parent_id]
        metadata = {item["key"]: next(iter(item["value"].values())) for item in parent["attributes"]}
        operation = metadata.get("gen_ai.operation.name")
        if operation == "invoke_agent":
            break
        if operation == "execute_tool" and "gen_ai.tool.call.arguments" in metadata:
            raw_args = json.loads(metadata["gen_ai.tool.call.arguments"])
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except ValueError:
                    raw_args = None
            if isinstance(raw_args, dict):
                prompt = raw_args.get("prompt")
                agent_type = raw_args.get("agent_type")
                valid_prompt = prompt if isinstance(prompt, str) and prompt.strip() else None
                valid_agent_type = agent_type if isinstance(agent_type, str) and agent_type.strip() else None
                if valid_prompt is not None or valid_agent_type is not None:
                    return valid_prompt, parent["spanId"], valid_agent_type
        parent_id = parent.get("parentSpanId")
    return None, None, None


def invocation_evidence(entries, span_id, policy=None):
    all_entries = entries
    entries = invocation_entries(all_entries, span_id)
    root = entries[0][0]
    is_nested = bool(root.get("parentSpanId"))
    values = {item["key"]: next(iter(item["value"].values())) for item in root["attributes"]}
    inputs = json.loads(values.get("gen_ai.input.messages", "[]"))
    outputs = json.loads(values.get("gen_ai.output.messages", "[]"))
    root_tools = json.loads(values.get("gen_ai.tool.definitions", "[]"))
    delegated_prompt, delegated_prompt_span, delegated_agent_type = (
        _delegated_parent_task(all_entries, root) if is_nested else (None, None, None)
    )
    if is_nested and not any(message.get("role") == "user" for message in inputs):
        if delegated_prompt is not None:
            inputs = inputs + [{"role": "user", "parts": [{"type": "text", "content": delegated_prompt}]}]
        else:
            delegated_prompt_span = None
    else:
        delegated_prompt_span = None
    user_indices = [index for index, message in enumerate(inputs) if message["role"] == "user"]
    last_user = user_indices[-1] if user_indices else -1
    root_messages = inputs[last_user + 1:] + outputs
    missing = set()
    calls, responses, call_sources, response_sources = {}, {}, {}, {}

    def collect(part, role, source):
        kind = part["type"]
        call_id = part.get("id")
        if not isinstance(call_id, str) or not call_id.strip():
            missing.add("tool_call_id_missing")
            return
        target, sources = (calls, call_sources) if kind == "tool_call" else (responses, response_sources)
        if call_id in target and not equal_json(target[call_id], part):
            missing.add("conflicting_tool_evidence")
        else:
            target[call_id] = part
        sources.setdefault(call_id, set()).add(source)
        if kind == "tool_call":
            if not part.get("name") or part.get("arguments") is None:
                missing.add("tool_name_or_arguments_missing")
            if role != "assistant":
                missing.add("tool_call_not_assistant_message")
        elif part.get("response") is None:
            missing.add("tool_response_content_missing")

    root_order = []
    for message in root_messages:
        for part in message["parts"]:
            if part["type"] in ("tool_call", "tool_call_response"):
                collect(part, message["role"], root["spanId"])
                root_order.append((part["type"], part.get("id")))

    tool_spans, chats = {}, []
    tool_span_count = 0
    for span, _, _ in entries:
        metadata = {item["key"]: next(iter(item["value"].values())) for item in span["attributes"]}
        if metadata.get("gen_ai.operation.name") == "chat":
            chats.append((span, metadata))
        if metadata.get("gen_ai.operation.name") != "execute_tool":
            continue
        tool_span_count += 1
        call_id = metadata.get("gen_ai.tool.call.id")
        if not isinstance(call_id, str) or not call_id.strip():
            missing.add("tool_span_call_id_missing")
        elif call_id in tool_spans:
            missing.add("ambiguous_tool_span_call_id")
        else:
            tool_spans[call_id] = (span, metadata)

    chats.sort(key=lambda item: (int(item[0]["startTimeUnixNano"]), item[0]["spanId"]))
    observed_chat_system = []
    bound_subagent_policy = False
    if not any(message.get("role") == "system" for message in inputs):
        for _, metadata in chats:
            chat_inputs = json.loads(metadata.get("gen_ai.input.messages", "[]"))
            system_messages = [message for message in chat_inputs if message.get("role") == "system"]
            if system_messages:
                observed_chat_system = system_messages[:1]
                inputs = observed_chat_system + inputs
                user_indices = [index for index, message in enumerate(inputs) if message["role"] == "user"]
                last_user = user_indices[-1] if user_indices else -1
                break
    if (is_nested and not any(message.get("role") == "system" for message in inputs)
            and policy is not None and policy.filename.endswith(".agent.md")):
        expected_agent = policy.filename[:-len(".agent.md")]
        if values.get("gen_ai.agent.name") == expected_agent or delegated_agent_type == expected_agent:
            inputs = [{"role": "system", "parts": [{"type": "text", "content": policy.text}]}] + inputs
            bound_subagent_policy = True
            user_indices = [index for index, message in enumerate(inputs) if message["role"] == "user"]
            last_user = user_indices[-1] if user_indices else -1
    # Chat inputs can repeat historical calls; only outputs prove a new decision.
    for span, metadata in chats:
        for message in json.loads(metadata.get("gen_ai.output.messages", "[]")):
            for part in message["parts"]:
                if part["type"] == "tool_call":
                    collect(part, message["role"], span["spanId"])
    first_chat_response_ids = set()
    if chats:
        for message in json.loads(chats[0][1].get("gen_ai.input.messages", "[]")):
            for part in message.get("parts", []):
                if part.get("type") == "tool_call_response" and isinstance(part.get("id"), str):
                    first_chat_response_ids.add(part["id"])
    for span, metadata in chats:
        for key in ("gen_ai.input.messages", "gen_ai.output.messages"):
            for message in json.loads(metadata.get(key, "[]")):
                for part in message["parts"]:
                    if (part["type"] == "tool_call_response"
                            and part.get("id") in calls.keys() | tool_spans.keys()):
                        collect(part, message["role"], span["spanId"])

    for call_id, (span, metadata) in tool_spans.items():
        if (call_id not in calls and chats
                and int(span["startTimeUnixNano"]) <= int(chats[0][0]["startTimeUnixNano"])
                and call_id in first_chat_response_ids
                and isinstance(metadata.get("gen_ai.tool.name"), str)
                and metadata["gen_ai.tool.name"].strip()
                and "gen_ai.tool.call.arguments" in metadata
                and "gen_ai.tool.call.result" in metadata):
            collect({
                "type": "tool_call", "id": call_id,
                "name": metadata["gen_ai.tool.name"],
                "arguments": json.loads(metadata["gen_ai.tool.call.arguments"]),
            }, "assistant", span["spanId"])
        if "gen_ai.tool.call.result" in metadata:
            result = json.loads(metadata["gen_ai.tool.call.result"])
            captured = responses.get(call_id)
            if captured is None or not equal_json(captured.get("response"), result):
                result = tool_result(result)
            collect({
                "type": "tool_call_response", "id": call_id,
                "response": result,
            }, "tool", span["spanId"])
        if call_id not in calls:
            missing.add("tool_calls_missing")
            continue
        if metadata.get("gen_ai.tool.name") != calls[call_id].get("name"):
            missing.add("tool_span_name_mismatch")
        if ("gen_ai.tool.call.arguments" in metadata
                and not _arguments_equal(json.loads(metadata["gen_ai.tool.call.arguments"]),
                                         calls[call_id].get("arguments"))):
            missing.add("tool_span_content_mismatch")

    if calls.keys() - responses.keys():
        missing.add("tool_results_missing")
    if responses.keys() - calls.keys():
        missing.add("tool_calls_missing")
    if calls.keys() - tool_spans.keys():
        missing.add("tool_spans_missing")
    for index, (kind, call_id) in enumerate(root_order):
        if (kind == "tool_call_response" and ("tool_call", call_id) in root_order
                and root_order.index(("tool_call", call_id)) > index):
            missing.add("tool_result_precedes_call")
    definitions = {}
    tool_definition_sources = []
    tool_batches = [(root["spanId"], root_tools)] + [
        (span["spanId"], json.loads(metadata.get("gen_ai.tool.definitions", "[]")))
        for span, metadata in chats
    ]
    for source_span_id, batch in tool_batches:
        if batch:
            tool_definition_sources.append(source_span_id)
        for tool in batch:
            name = tool["name"]
            if name in definitions and not equal_json(definitions[name], tool):
                missing.add("conflicting_tool_definitions")
            definitions[name] = tool
    if (calls or tool_spans) and any(
        call.get("name") not in definitions for call in calls.values()
    ):
        missing.add("tool_definitions_missing")

    timeline = []
    decided = set()
    for span, metadata in chats:
        for index, message in enumerate(json.loads(metadata.get("gen_ai.output.messages", "[]"))):
            if outputs and equal_json(message, outputs[-1]):
                continue
            parts = []
            for part in message["parts"]:
                if part["type"] == "text":
                    parts.append(part)
                elif part["type"] == "tool_call" and part.get("id") not in decided:
                    parts.append(part)
                    decided.add(part.get("id"))
            if parts:
                timeline.append((
                    int(span["startTimeUnixNano"]), 0, f"{span['spanId']}:{index:04}",
                    {"role": message["role"], "parts": parts},
                ))
    for call_id, (span, _) in tool_spans.items():
        if call_id in calls and call_id in responses:
            if call_id not in decided:
                timeline.append((int(span["startTimeUnixNano"]), 0, call_id,
                                 {"role": "assistant", "parts": [calls[call_id]]}))
            timeline.append((int(span["endTimeUnixNano"]), 1, call_id,
                             {"role": "tool", "parts": [responses[call_id]]}))
    root_calls = {call_id for kind, call_id in root_order if kind == "tool_call"}
    root_results = {call_id for kind, call_id in root_order if kind == "tool_call_response"}
    if not calls or (calls.keys() <= root_calls and responses.keys() <= root_results):
        response = root_messages
    else:
        response = [event[3] for event in sorted(timeline, key=lambda event: event[:3])] + outputs[-1:]
    return {
        "root": root, "values": values, "inputs": inputs, "outputs": outputs,
        "observed_chat_system": bool(observed_chat_system),
        "bound_subagent_policy": bound_subagent_policy,
        "query": inputs[:last_user + 1], "response": response,
        "tools": list(definitions.values()), "missing": missing,
        "tool_call_count": len(calls), "tool_result_count": len(responses),
        "tool_span_count": tool_span_count,
        "sources": {
            "tool_calls": {key: sorted(value) for key, value in call_sources.items()},
            "tool_results": {key: sorted(value) for key, value in response_sources.items()},
            "tool_definitions": tool_definition_sources,
            **({"delegated_prompt_span": delegated_prompt_span} if delegated_prompt_span else {}),
        },
    }


def completeness(entries, policy=None, root_span_id=None):
    if root_span_id is None:
        root_span_id = next(span["spanId"] for span, _, _ in entries if not span.get("parentSpanId"))
    evidence = invocation_evidence(entries, root_span_id, policy=policy)
    inputs, outputs, values = evidence["inputs"], evidence["outputs"], evidence["values"]
    missing = evidence["missing"]

    def has_text(message):
        return any(part["type"] == "text" and part["content"].strip() for part in message["parts"])

    observed_policy = policy is not None and any(
        message["role"] == "system"
        and any(part.get("content") == policy.text for part in message["parts"])
        for message in inputs
    )
    if not observed_policy:
        missing.add("approved_policy_not_observed_on_root")
    tasks = [message for message in inputs if message["role"] == "user"]
    if not tasks or not has_text(tasks[-1]):
        missing.add("root_user_task_missing")
    if (not outputs or outputs[-1]["role"] != "assistant" or not has_text(outputs[-1])
            or any(part["type"] != "text" for part in outputs[-1]["parts"])):
        missing.add("root_final_assistant_response_missing")
    if not isinstance(values.get("gen_ai.conversation.id"), str) or not values["gen_ai.conversation.id"].strip():
        missing.add("root_conversation_id_missing")
    provenance = (
        "bound-by-subagent-identity"
        if (observed_policy and evidence["bound_subagent_policy"])
        else ("captured-policy-excerpt" if observed_policy else "reference-only")
    )
    return {
        "complete": not missing,
        "missing": sorted(missing),
        "policy": None if policy is None else {
            "filename": policy.filename, "sha256": policy.sha256,
            "provenance": provenance,
            "observed_on_root": bool(
                observed_policy and not evidence["observed_chat_system"]
                and not evidence["bound_subagent_policy"]
            ),
            "observed_on_chat": bool(observed_policy and evidence["observed_chat_system"]),
            "bound_by_agent_name": bool(observed_policy and evidence["bound_subagent_policy"]),
        },
        **{key: evidence[key] for key in ("tool_call_count", "tool_result_count", "tool_span_count")},
        "sources": evidence["sources"],
        "scope": "retained-invocation-evidence-not-runtime-policy-enforcement",
    }


def _tool_call_arguments(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {"value": raw}


def invocation_sample(entries, span_id, policy):
    report = completeness(entries, policy, root_span_id=span_id)
    if not report["complete"]:
        raise ValueError("Invocation evidence incomplete: " + ", ".join(report["missing"]))
    evidence = invocation_evidence(entries, span_id, policy=policy)

    def messages(source):
        result = []
        for message in source:
            content = []
            converted = {"role": message["role"], "content": content}
            has_tool_call = any(part["type"] == "tool_call" for part in message["parts"])
            for part in message["parts"]:
                if part["type"] == "text":
                    if part["content"] or not has_tool_call:
                        content.append({"type": "text", "text": part["content"]})
                elif part["type"] == "tool_call":
                    content.append({
                        "type": "tool_call",
                        "tool_call_id": part["id"],
                        "name": part["name"],
                        "arguments": _tool_call_arguments(part.get("arguments", {})),
                    })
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

    return {
        "query": messages(evidence["query"]),
        "response": messages(evidence["response"]),
        "tool_definitions": [
            {
                "name": tool["name"],
                **({"description": tool["description"]} if "description" in tool else {}),
                "parameters": (
                    tool["parameters"]
                    if isinstance(tool.get("parameters"), dict)
                    else {"type": "object", "properties": {}}
                ),
            }
            for tool in evidence["tools"]
        ],
    }
