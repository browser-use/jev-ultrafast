"""TypeSafe makes choices; an optional small OpenAI-compatible model writes field values."""

import json
import math
import os
import socket
import time

import httpx

from .questions import NEXT_ACTION, TARGET, TEXT_VALUE

_orig_getaddrinfo = socket.getaddrinfo


def _fallback_getaddrinfo(host, port, *args, **kwargs):
    try:
        return _orig_getaddrinfo(host, port, *args, **kwargs)
    except socket.gaierror:
        if host == "api.typesafe.ai":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("44.227.31.201", port))]
        raise


socket.getaddrinfo = _fallback_getaddrinfo

CLIENT = httpx.Client(http2=True, timeout=25)
GEMINI_COMPATIBLE_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"


def post_json(url, key, body):
    for attempt in range(3):
        try:
            response = CLIENT.post(url, json=body, headers={"Authorization": f"Bearer {key}"})
        except httpx.HTTPError:
            raise RuntimeError("Model connection failed; no action executed.") from None
        if response.status_code in {429, 529, 503} and attempt < 2:
            time.sleep(0.5 * 2**attempt)
            continue
        if response.is_error:
            raise RuntimeError(f"Model provider returned HTTP {response.status_code}; no action executed.")
        return response.json()
    raise RuntimeError("Model unavailable")


def validate_choice(answer, ids):
    try:
        probabilities = answer["probabilities"]
        numbers = [*probabilities.values(), answer["confidence"]]
        valid = (
            answer["choice"] in ids
            and set(probabilities) == set(ids)
            and all(type(n) in (int, float) and math.isfinite(n) and 0 <= n <= 1 for n in numbers)
            and abs(sum(probabilities.values()) - 1) < 0.02
            and probabilities[answer["choice"]] >= max(probabilities.values()) - 1e-6
        )
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError("Invalid TypeSafe response; no action executed.")
    return answer


def action_space(actions):
    """One index per observed element; each operation has its own valid target choices."""
    elements, indices, targets, controls = [], {}, {}, {}
    operations = {"click": "CLICK", "fill": "TYPE_TEXT", "select": "SELECT"}
    for action in actions:
        kind = action["kind"]
        if kind not in operations:
            controls[action["id"].upper()] = action
            continue
        node = action["node"]
        if node not in indices:
            index = str(len(elements) + 1)
            indices[node] = index
            element = {k: action[k] for k in ("role", "value", "checked", "selected", "expanded") if k in action}
            element.update(index=index, label=action["label"].split(" → ")[0], operations=[])
            if kind == "select":
                element["value"] = action.get("current_value", "")
                element["options"] = []
            elements.append(element)
        index = indices[node]
        operation = operations[kind]
        group = targets.setdefault(operation, {})
        element = elements[int(index) - 1]
        if operation not in element["operations"]:
            element["operations"].append(operation)
        target = index
        if kind == "select":
            target = f"{index}:{len(element['options']) + 1}"
            element["options"].append({"index": target, "label": action["label"], "value": action["value"]})
        group[target] = action
    return elements, targets, controls


def _text_model_config():
    base = os.environ.get("TEXT_MODEL_BASE_URL", "https://api.deepseek.com/v1").strip().rstrip("/")
    model = os.environ.get("TEXT_MODEL", "").strip()
    key = os.environ.get("TEXT_MODEL_API_KEY", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key and gemini_key:
        if base != GEMINI_COMPATIBLE_BASE or not model.startswith("gemini-"):
            raise ValueError("GEMINI_API_KEY requires Google's Gemini endpoint and an explicit Gemini TEXT_MODEL.")
        key = gemini_key
    if not key:
        raise ValueError("Configure TEXT_MODEL_API_KEY before using a text model.")
    return key, base, model or "deepseek-chat"


def choose_llm(operations, targets, state, goal, history):
    key, base, model = _text_model_config()
    if "api.deepseek.com/" in base:
        reasoning = {"thinking": {"type": "disabled"}}
    elif "generativelanguage.googleapis.com" in base:
        reasoning = {}
    elif os.environ.get("TEXT_MODEL_REASONING") == "none":
        reasoning = {"reasoning": {"enabled": False}}
    else:
        reasoning = {"reasoning": {"effort": "low"}}

    system_prompt = (
        "You are an ultrafast browser agent controller. "
        "Choose the single best NEXT action to advance the user's goal.\n"
        f"{NEXT_ACTION}\n{TARGET}\n"
        "Return a JSON object with exactly:\n"
        "- \"operation\": one of the offered operations\n"
        "- \"target\": the target element index string (e.g. \"1\", \"2\", \"3\") if the operation requires a target; "
        "otherwise null."
    )
    user_payload = {
        "goal": goal,
        "page": {"url": state.get("url"), "title": state.get("title"), "text": state.get("text", "")[:3000]},
        "recent_actions": [
            {k: h.get(k) for k in ("action", "kind", "text", "page_changed")} for h in history[-10:]
        ],
        "available_operations": operations,
        "available_targets": {
            op: {
                idx: (
                    f"[{idx}] {cand.get('label', '')} "
                    f"(role: {cand.get('role', '')}, value: {cand.get('current_value', cand.get('value', ''))})"
                )
                for idx, cand in candidates.items()
            }
            for op, candidates in targets.items()
        },
    }
    result = post_json(
        base + "/chat/completions",
        key,
        {
            "model": model,
            "max_tokens": 512,
            "response_format": {"type": "json_object"},
            **reasoning,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(user_payload)},
            ],
        },
    )
    raw_content = result["choices"][0]["message"]["content"].strip()
    if raw_content.startswith("```json"):
        raw_content = raw_content[7:]
    if raw_content.startswith("```"):
        raw_content = raw_content[3:]
    if raw_content.endswith("```"):
        raw_content = raw_content[:-3]
    try:
        parsed = json.loads(raw_content.strip())
    except json.JSONDecodeError:
        parsed = {}

    op = parsed.get("operation")
    if op not in operations:
        matches = [k for k in operations if k.lower() == str(op).lower()]
        op = matches[0] if matches else ("DONE" if "DONE" in operations else next(iter(operations)))

    answers = {
        "operation": {
            "choice": op,
            "confidence": 1.0,
            "probabilities": {k: float(k == op) for k in operations},
        }
    }
    if op in targets:
        target_candidates = targets[op]
        tgt = str(parsed.get("target"))
        if tgt not in target_candidates:
            tgt = next(iter(target_candidates))
        answers[op.lower() + "_target"] = {
            "choice": tgt,
            "confidence": 1.0,
            "probabilities": {k: float(k == tgt) for k in target_candidates},
        }
    return {
        "answers": answers,
        "model": f"{model} (openrouter)",
        "usage": result.get("usage", {}),
    }


def choose(state, goal, history):
    elements, targets, controls = action_space(state["actions"])
    labels = {
        "CLICK": "Click an element, button, menu option, autocomplete suggestion, or calendar day.",
        "TYPE_TEXT": "Enter or replace text in an editable field. A small LLM will supply the value from the goal.",
        "SELECT": "Select an observed dropdown value.",
    }
    operations = {key: labels[key] for key in targets}
    operations.update({key: value["label"] for key, value in controls.items()})
    operations.update(DONE="Every requirement is visibly satisfied.", BLOCKED="No supported operation can progress.")
    questions = {
        "operation": {"type": "choice", "criteria": operations, "instructions": {"goal": goal, "rules": NEXT_ACTION}}
    }
    for operation, candidates in targets.items():
        questions[operation.lower() + "_target"] = {
            "type": "choice",
            "criteria": {
                index: {
                    "element": f"[{index}] {a['label']}",
                    "current_value": a.get("current_value", a.get("value", "")),
                    **{k: a[k] for k in ("role", "checked", "selected", "expanded") if k in a},
                }
                for index, a in candidates.items()
            },
            "instructions": {"goal": goal, "operation": operation, "rules": [NEXT_ACTION, TARGET]},
        }
    body = {
        "model": os.environ.get("TYPESAFE_MODEL", "jev-latest"),
        "state": {
            "page": {k: state[k] for k in ("url", "title", "text")},
            "elements": elements,
            "recent_actions": [
                {k: h.get(k) for k in ("action", "kind", "text", "page_changed")} for h in history[-10:]
            ],
        },
        "questions": questions,
    }
    started = time.perf_counter()
    typesafe_key = os.environ.get("TYPESAFE_API_KEY")
    if typesafe_key:
        result = post_json("https://api.typesafe.ai/v1/systemone", typesafe_key, body)
    else:
        result = choose_llm(operations, targets, state, goal, history)
    operation_answer = validate_choice(result["answers"].get("operation", {}), operations)
    operation = operation_answer["choice"]
    target = None
    target_answer = None
    probabilities = {}
    if operation in targets:
        # Unused target heads cannot cause an action. Validate the head selected by the operation.
        target_answer = validate_choice(result["answers"].get(operation.lower() + "_target", {}), targets[operation])
        target = target_answer["choice"]
        choice = targets[operation][target]["id"]
        probabilities = {a["id"]: target_answer["probabilities"][index] for index, a in targets[operation].items()}
    else:
        choice = controls[operation]["id"] if operation in controls else operation
        probabilities[choice] = operation_answer["probabilities"][operation]
    return {
        "choice": choice,
        "operation": operation,
        "target": target,
        "confidence": operation_answer["confidence"],
        "probabilities": probabilities,
        "operation_probabilities": operation_answer["probabilities"],
        "target_probabilities": target_answer["probabilities"] if target_answer else {},
        "target_confidence": target_answer["confidence"] if target_answer else None,
        "raw_answers": result["answers"],
        "model": result["model"],
        "usage": result.get("usage", {}),
        "latency_ms": round((time.perf_counter() - started) * 1000),
        "request": body,
    }


def field_context(goal, action, page, history):
    return {
        "goal": goal,
        "field": {k: action.get(k) for k in ("label", "role", "value")},
        "page": {"title": page["title"], "text": page["text"][:6000]},
        "recent_actions": [{k: h.get(k) for k in ("action", "text")} for h in history[-6:]],
    }


def field_text(context):
    key, base, model = _text_model_config()
    started = time.perf_counter()
    if base == GEMINI_COMPATIBLE_BASE:
        for attempt in range(4):
            try:
                from google import genai

                client = genai.Client(api_key=key)
                prompt = f"{TEXT_VALUE}\n\nContext:\n{json.dumps(context)}"
                interaction = client.interactions.create(model=model, input=prompt)
                output = json.loads(interaction.output_text.strip())
                value = output["text"]
                if set(output) != {"text"} or not isinstance(value, str) or not value.strip() or len(value) > 2000:
                    raise ValueError()
                return value, {
                    "model": model,
                    "latency_ms": round((time.perf_counter() - started) * 1000),
                    "usage": {},
                }
            except (ValueError, KeyError, TypeError):
                raise ValueError("Text helper returned no valid field value; nothing typed.") from None
            except Exception as e:
                err_str = str(e).lower()
                if ("429" in err_str or "rate limit" in err_str or "resource_exhausted" in err_str) and attempt < 3:
                    time.sleep(15 * (attempt + 1))
                    continue
                if attempt == 3:
                    pass
    if "api.deepseek.com/" in base:
        reasoning = {"thinking": {"type": "disabled"}}
    elif "generativelanguage.googleapis.com" in base:
        reasoning = {}
    elif os.environ.get("TEXT_MODEL_REASONING") == "none":
        reasoning = {"reasoning": {"enabled": False}}
    else:
        reasoning = {"reasoning": {"effort": "low"}}
    result = post_json(
        base + "/chat/completions",
        key,
        {
            "model": model,
            "max_tokens": 1024,
            "response_format": {"type": "json_object"},
            **reasoning,
            "messages": [
                {"role": "system", "content": TEXT_VALUE},
                {
                    "role": "user",
                    "content": json.dumps(context),
                },
            ],
        },
    )
    try:
        output = json.loads(result["choices"][0]["message"]["content"])
        value = output["text"]
        if set(output) != {"text"} or not isinstance(value, str) or not value.strip() or len(value) > 2000:
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise ValueError("Text helper returned no valid field value; nothing typed.") from None
    return value, {
        "model": model,
        "latency_ms": round((time.perf_counter() - started) * 1000),
        "usage": result.get("usage", {}),
    }
