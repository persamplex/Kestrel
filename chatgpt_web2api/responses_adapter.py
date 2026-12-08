"""Translate the supported Responses subset through the validated chat bridge."""
import json

from .json_bridge import MessageError, SUPPORTED, strict_loads


REQUEST_BODY = "kestrel_responses_body"


def chat_body(request_body):
    def invalid(field, message="Unsupported Responses parameter"):
        raise MessageError(field, message, "unsupported_parameter")

    if not isinstance(request_body, dict):
        invalid("input", "Expected a Responses request object")
    special = {"input", "instructions", "tools", "tool_choice", "max_output_tokens",
               "text", "reasoning", "store", "background"}
    allowed = (SUPPORTED - {"messages", "response_format", "stream_options", "n"}) | special
    for field, value in request_body.items():
        if field not in allowed and value is not None:
            invalid(field)
    if request_body.get("background") not in (False, None):
        invalid("background")
    if request_body.get("store") is True:
        invalid("store", "Stored Responses objects are unavailable. Send full input history.")
    body = {k: v for k, v in request_body.items() if k in allowed - special}
    messages = []
    instructions = request_body.get("instructions")
    if instructions is not None:
        if not isinstance(instructions, str):
            invalid("instructions", "Expected string")
        messages.append({"role": "developer", "content": instructions})
    items = request_body.get("input")
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    if not isinstance(items, list):
        invalid("input", "Expected a string or an array of input items")
    for index, item in enumerate(items):
        path = f"input[{index}]"
        if not isinstance(item, dict):
            invalid(path, "Expected input item object")
        item_type = item.get("type", "message")
        if item_type == "message":
            role = item.get("role")
            if role not in ("system", "developer", "user", "assistant"):
                invalid(path + ".role")
            content = item.get("content")
            message = {"role": role}
            if isinstance(content, str):
                message["content"] = content
            elif isinstance(content, list):
                texts = []
                for i, part in enumerate(content):
                    if not isinstance(part, dict):
                        invalid(f"{path}.content[{i}]", "Expected content part object")
                    kind = part.get("type")
                    if kind in ("input_text", "output_text") and isinstance(part.get("text"), str):
                        texts.append(part["text"])
                    elif kind == "refusal" and role == "assistant" and isinstance(part.get("refusal"), str):
                        message["refusal"] = part["refusal"]
                    else:
                        invalid(f"{path}.content[{i}].type", "Only text and assistant refusals are supported")
                message["content"] = "".join(texts) if texts else None
            else:
                invalid(path + ".content", "Expected text or content parts")
            messages.append(message)
        elif item_type == "function_call":
            call = {"id": item.get("call_id"), "type": "function",
                    "function": {"name": item.get("name"), "arguments": item.get("arguments")}}
            if not messages or messages[-1]["role"] != "assistant":
                messages.append({"role": "assistant", "content": None})
            messages[-1].setdefault("tool_calls", []).append(call)
        elif item_type == "function_call_output":
            output = item.get("output")
            if isinstance(output, list):
                if not all(isinstance(part, dict) and part.get("type") == "input_text"
                           and isinstance(part.get("text"), str) for part in output):
                    invalid(path + ".output", "Only text function outputs are supported")
                output = "".join(part["text"] for part in output)
            if not isinstance(output, str):
                invalid(path + ".output", "Expected a text function output")
            messages.append({"role": "tool", "content": output, "tool_call_id": item.get("call_id")})
        else:
            invalid(path + ".type", "Unsupported input item. Send full text and function history.")
    body["messages"] = messages
    tools = request_body.get("tools")
    if tools is not None:
        if not isinstance(tools, list):
            invalid("tools", "Expected an array of function tools")
        body["tools"] = []
        for i, tool in enumerate(tools):
            if not isinstance(tool, dict) or tool.get("type") != "function":
                invalid(f"tools[{i}].type", "Only client-executed function tools are supported")
            body["tools"].append({"type": "function", "function": {
                k: v for k, v in tool.items() if k != "type"}})
    choice = request_body.get("tool_choice")
    if isinstance(choice, dict):
        if choice.get("type") != "function":
            invalid("tool_choice.type")
        choice = {"type": "function", "function": {"name": choice.get("name")}}
    if choice is not None:
        body["tool_choice"] = choice
    if "max_output_tokens" in request_body:
        body["max_completion_tokens"] = request_body["max_output_tokens"]
    text = request_body.get("text")
    if text is not None:
        if not isinstance(text, dict) or set(text) - {"format", "verbosity"}:
            invalid("text")
        if text.get("format") is not None:
            fmt = text["format"]
            if not isinstance(fmt, dict):
                invalid("text.format")
            body["response_format"] = ({"type": "json_schema", "json_schema": {
                k: v for k, v in fmt.items() if k != "type"
            }} if fmt.get("type") == "json_schema" else fmt)
        if "verbosity" in text:
            body["verbosity"] = text["verbosity"]
    reasoning = request_body.get("reasoning")
    if reasoning is not None:
        if not isinstance(reasoning, dict) or set(reasoning) - {"effort"}:
            invalid("reasoning", "Only the reasoning effort hint is supported")
        body["reasoning_effort"] = reasoning.get("effort")
    return body


async def load_chat(request):
    if REQUEST_BODY in request:
        return request[REQUEST_BODY]
    from .json_bridge import enabled
    return await request.json(loads=strict_loads) if enabled() else await request.json()


def result(completion_id, created, model, message, body):
    response_id = "resp_" + completion_id.removeprefix("chatcmpl-")
    output = []
    content = message.get("content")
    refusal = message.get("refusal")
    if content is not None or refusal is not None:
        part = ({"type": "refusal", "refusal": refusal} if refusal is not None else
                {"type": "output_text", "text": content, "annotations": [], "logprobs": []})
        output.append({"id": "msg_" + response_id.removeprefix("resp_"), "type": "message",
                       "status": "completed", "role": "assistant", "content": [part]})
    for call in message.get("tool_calls", []):
        output.append({"id": "fc_" + call["id"].removeprefix("call_"), "type": "function_call",
                       "status": "completed", "call_id": call["id"], **call["function"]})
    return {"id": response_id, "created_at": created, "object": "response",
            "model": model, "status": "completed", "output": output, "usage": None,
            "error": None, "incomplete_details": None, "parallel_tool_calls": body.get("parallel_tool_calls", True),
            "tool_choice": body.get("tool_choice") or ("auto" if body.get("tools") else "none"),
            "tools": [{"type": "function", **t["function"]} for t in (body.get("tools") or [])]}


def encode_events(events):
    return "".join(f"event: {event}\ndata: " + json.dumps(
        {"type": event, "sequence_number": i, **fields}, ensure_ascii=True) + "\n\n"
        for i, (event, fields) in enumerate(events)).encode()


def stream_response(response):
    events = [("response.created", {"response": {**response, "status": "in_progress", "output": []}})]
    for i, item in enumerate(response["output"]):
        fields = {"output_index": i}
        empty = {"content": []} if item["type"] == "message" else {"arguments": ""}
        events.append(("response.output_item.added", {
            **fields, "item": {**item, "status": "in_progress", **empty}}))
        item_fields = {**fields, "item_id": item["id"]}
        if item["type"] == "message":
            part = item["content"][0]
            key = "refusal" if part["type"] == "refusal" else "text"
            part_fields = {**item_fields, "content_index": 0}
            events.append(("response.content_part.added",
                           {**part_fields, "part": {**part, key: ""}}))
            if key == "text":
                events.append(("response.output_text.delta",
                               {**part_fields, "delta": part[key], "logprobs": []}))
                events.append(("response.output_text.done",
                               {**part_fields, "text": part[key], "logprobs": []}))
            else:
                events.append(("response.refusal.done", {**part_fields, "refusal": part[key]}))
            events.append(("response.content_part.done", {**part_fields, "part": part}))
        else:
            events.append(("response.function_call_arguments.delta",
                           {**item_fields, "delta": item["arguments"]}))
            events.append(("response.function_call_arguments.done",
                           {**item_fields, "arguments": item["arguments"], "name": item["name"]}))
        events.append(("response.output_item.done", {**fields, "item": item}))
    events.append(("response.completed", {"response": response}))
    return encode_events(events)


def stream_error(error):
    return encode_events([("error", {k: error.get(k) for k in ("code", "message", "param", "request_id", "network_request_id", "conversation_id", "reason", "stage", "message_submitted", "retryable", "http_status") if k in error})])
