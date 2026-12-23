"""Extract only the relevant CLI metadata, never persist raw conversation events."""
import json
import os
import re
from pathlib import Path

from balancer.delegation_profiles import price
from mcp_server.issue_adapters import parse_codex_events


def observe(meta, event, rates):
    kind = event.get("type")
    if kind == "assistant":
        blocks = (event.get("message") or {}).get("content") or []
    elif kind == "item.completed":
        blocks = [event.get("item")]
    else:
        blocks = []
    types = [block.get("type") for block in blocks if isinstance(block, dict)]
    if any(t in ("text", "agent_message") for t in types):
        meta["message_count"] = meta.get("message_count", 0) + 1
    calls = sum(t in ("tool_use", "command_execution", "mcp_tool_call", "web_search") for t in types)
    if calls:
        meta["tool_count"] = meta.get("tool_count", 0) + calls
    if kind == "thread.started":
        meta["session_id"] = event.get("thread_id")
    if kind == "system" and event.get("subtype") == "init":
        meta.update(session_id=event.get("session_id"), confirmed_model=event.get("model"))
    if kind not in ("turn.completed", "result"):
        return
    usage = event.get("usage") or {}
    models = event.get("modelUsage") or event.get("model_usage_since_last_result") or {}
    if len(models) == 1 and isinstance(next(iter(models.values())), dict):
        model, values = next(iter(models.items()))
        meta["confirmed_model"] = model
        if not usage:
            usage = values
    elif "inputTokens" in models and not usage:
        usage = models
    inp = usage.get("input_tokens", usage.get("inputTokens"))
    out = usage.get("output_tokens", usage.get("outputTokens"))
    if not isinstance(inp, int) or not isinstance(out, int):
        return
    if kind == "turn.completed":
        tokens = dict(input=inp, cached=usage.get("cached_input_tokens", 0), output=out)
        if usage.get("reasoning_output_tokens") is not None:
            tokens["reasoning"] = usage["reasoning_output_tokens"]
        for key, n in meta.get("tokens", {}).items():
            tokens[key] = tokens.get(key, 0) + n
    else:
        cached = usage.get("cache_read_input_tokens", usage.get("cacheReadInputTokens", 0))
        writes = usage.get("cache_creation_input_tokens", usage.get("cacheCreationInputTokens", 0))
        hour = (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens", 0)
        tokens = dict(input=inp + cached, cached=cached, output=out, write=writes-hour, write_1h=hour)
    model = meta.get("confirmed_model") or meta.get("model")
    meta.update(tokens=tokens, observed_cost=price(tokens, rates.get(model)))
    if len(models) > 1 and "inputTokens" not in models:
        meta.update(confirmed_model="Multiple models", observed_cost=event.get("total_cost_usd"))


def confirm_codex(meta, rates):
    sid = meta.get("session_id")
    if not sid or not re.fullmatch(r"[a-zA-Z0-9-]+", sid):
        return
    root = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    transcript = next(root.rglob(f"*-{sid}.jsonl"), None)
    if not transcript:
        return
    with transcript.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if '"turn_context"' not in line and '"thread_settings_applied"' not in line:
                continue
            confirmed = parse_codex_events([], [json.loads(line)])["confirmed_profile"]
            if confirmed["model"]:
                meta["confirmed_model"] = confirmed["model"]
                meta["confirmed_effort"] = confirmed["effort"]
                meta["observed_cost"] = price(meta.get("tokens"), rates.get(confirmed["model"]))
                return

