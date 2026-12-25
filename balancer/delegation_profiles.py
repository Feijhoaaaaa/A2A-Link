"""Pricing and quality floors for one-shot CLI delegations."""
import json
import math
import os
import statistics
import time
from pathlib import Path

from balancer.router import load_profile_config

LEVELS = ("simple", "standard", "complex", "critical", "escalation", "ultra")
DEFAULTS = Path(__file__).resolve().parents[1] / "config" / "agent-profiles.example.json"


def price(tokens, rates):
    """Input and output include their cached and reasoning subsets, respectively."""
    if not tokens or not rates:
        return None
    cached = tokens.get("cached", 0)
    counts = {"input": tokens["input"] - cached, "cached": cached, "output": tokens["output"],
              "write": tokens.get("write", 0), "write_1h": tokens.get("write_1h", 0)}
    if any(n < 0 or (n and (k not in rates or not math.isfinite(rates[k]) or rates[k] < 0))
           for k, n in counts.items()):
        return None
    return round(sum(n * rates.get(k, 0) for k, n in counts.items()) / 1_000_000, 9)


# Measured first request of a lean `claude -p` start: system prompt, tools and project CLAUDE.md.
CLAUDE_STARTUP_TOKENS = 13_000


# Context of the first Codex request, measured the same way.
CODEX_STARTUP_TOKENS = 23_000


def estimate(level, effort, prompt, samples, startup=0, cache=True):
    size = max(1, math.ceil(len(prompt.encode()) / 3))
    if samples:
        typical = {key: int(statistics.median(t.get(key, 0) for t in samples))
                   for key in ("input", "cached", "output", "reasoning", "write", "write_1h")}
        typical["input"] = max(size, typical["input"])
        return typical
    # Without history: every request reads the whole context again, mostly from the cache. The number
    # of requests, the context they add and the visible output follow measured delegations.
    requests, added, visible = [(3, 0, 300), (12, 20_000, 2500), (30, 35_000, 6000), (40, 45_000, 8000),
                                (50, 50_000, 10_000), (60, 55_000, 12_000)][LEVELS.index(level)]
    reasoning = {"low": 128, "medium": 768, "high": 2048, "xhigh": 4096,
                 "max": 8192, "ultra": 16384}.get(effort, 0)
    read = requests * ((startup or CODEX_STARTUP_TOKENS) + added)
    tokens = dict(input=size + read, cached=0, output=visible + reasoning, reasoning=reasoning)
    if startup:  # Claude reports what it writes to the cache separately
        tokens.update(cached=read, write_1h=startup + added)
    elif cache:
        tokens["cached"] = read * 9 // 10
    return tokens


def cost_range(costs):
    """Tasks of one level differ a lot, so the fewer were measured, the wider the range."""
    if not costs:
        return None
    spread = 1 + 4 / len(costs)
    return [round(min(costs) / spread, 9), round(max(costs) * spread, 9)]


def plan(conn, agent, prompt, request, windows):
    level = request.profile or "standard"
    if level not in LEVELS or agent not in ("codex", "claude"):
        raise ValueError("Unknown agent or delegation profile")
    for w in windows:
        if (w["agent"].split()[0] == agent and w["pct_used"] >= 100
                and w.get("resets_at") and w["resets_at"] > time.time()):
            raise ValueError(f"{agent} {w['window']} limit reached until {w['resets_at']}")
    config = load_profile_config(os.getenv("A2A_LINK_PROFILE_CONFIG") or str(DEFAULTS))
    cfg = config["agents"][agent]
    types = cfg["task_types"]
    aliases = {"standard": "feature", "complex": "design", "critical": "design"}
    base = types.get(level) or types.get(aliases.get(level))
    if not base:
        raise ValueError(f"Configure {agent} profile {level}")
    manual = bool(request.model or request.effort)
    candidates = [base, *cfg.get("alternatives", {}).get(level, [])] if not manual else [base]
    rows = conn.execute("SELECT delegation FROM tasks WHERE agent=? AND status='done' "
                        "AND delegation IS NOT NULL ORDER BY created_at DESC LIMIT 200", (agent,))
    history = [json.loads(row[0]) for row in rows]
    options = []
    for candidate in candidates:
        model = request.model or candidate["model"]
        allowed = cfg["models"].get(model, [])
        effort = request.effort or candidate["effort"]
        if request.model and not request.effort and allowed and effort not in allowed:
            effort = allowed[0]
        if effort not in allowed:
            if candidate is base:
                raise ValueError(f"Unavailable model or effort for {agent} / {level}: {model} {effort}")
            continue
        rates = cfg.get("rates", {}).get(model) or {}
        startup = CLAUDE_STARTUP_TOKENS if agent == "claude" and {"cached", "write_1h"} <= rates.keys() else 0
        # Usage recorded with a different startup context would skew the choice.
        similar = [r for r in history if r.get("tokens") and r["profile"] == level
                   and r.get("startup", 0) == startup and not r.get("continues")]
        exact = [r["tokens"] for r in similar if (r.get("confirmed_model") or r["model"]) == model
                 and r["effort"] == effort][:20]
        # The amount of work depends on the level more than on the model, so other models' tasks
        # predict it better than fixed assumptions. It also compares all candidates on one basis.
        samples = exact or [r["tokens"] for r in similar][:20]
        tokens = estimate(level, effort, prompt, samples, startup, "cached" in rates)
        costs = [c for t in samples if (c := price(t, rates)) is not None]
        cost = statistics.median(costs) if costs else price(tokens, rates)
        options.append(dict(model=model, effort=effort, estimated_cost=cost, estimate=tokens,
                            estimated_range=cost_range(costs), sample_count=len(exact), startup=startup))
    best = min(options, key=lambda x: x["estimated_cost"] if x["estimated_cost"] is not None else math.inf)
    return {**best, "profile": level, "unit": cfg.get("unit"), "rates": cfg.get("rates", {}),
            "orchestrator": request.orchestrator, "title": (request.title or "").strip() or
            " ".join(prompt.split())[:80], "selection_reason": request.selection_reason or
            ("User override" if manual else f"{level} quality floor, {len(options)} eligible profile(s)"),
            "source": "override" if manual else "profile"}

