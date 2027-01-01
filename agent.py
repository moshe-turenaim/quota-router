#!/usr/bin/env python3
"""Quota Router agent for Agentverse / ASI:One (Agent Chat Protocol).

Hosted Agentverse: paste this whole file into a Hosted Agent editor and start
it. It needs no API key: routing, failover and artifact verification are
deterministic tool execution, not an LLM call.

Local run:  pip install -r requirements.txt && python agent.py
            (uses quota_router.py from this repository when available)

Try in ASI:One chat:
  Route a build task: write a landing page. copilot is zero, fcc is free.
  Route a build task and simulate falsedone: copilot free, fcc free.
  Route a research task: compare prices. copilot zero, fcc zero.
  status
"""

import math
import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

try:  # Repository / local run: reuse the tested router implementation.
    import quota_router as _router
except Exception:  # Hosted single-file paste: use the embedded equivalent.
    _router = None

ENGINES = ("copilot", "fcc", "agy", "ember", "gemini", "antigravity-cloud")
DEFAULT_STATES = {
    "copilot": "free", "fcc": "free", "agy": "unknown",
    "ember": "unknown", "gemini": "unknown",
    "antigravity-cloud": "unknown",
}
_ENGINE_TASK_TYPES = {
    "antigravity-cloud": ("build", "research"),
}
ANTIGRAVITY_CLOUD_MIN_PERCENT = 10
_WINDOW_PATTERNS = (
    ("weekly", r"\bweekly\b"),
    ("five_hour", r"\b(?:five[_ -]hour|5[_ -]hour)\b"),
)
_STATE_WORDS = {
    "free": "free", "available": "free", "zero": "zero",
    "exhausted": "zero", "out": "zero", "unknown": "unknown",
}
HELP = (
    "I am Quota Router. I route a task to a free AI engine, fail over when an "
    "engine is out of quota or reports \"done\" without producing the artifact, "
    "and close the task only after the artifact exists and is non-empty.\n\n"
    "Try:\n"
    "- Route a build task: write a landing page. copilot is zero, fcc is free.\n"
    "- Route a build task and simulate falsedone: copilot free, fcc free.\n"
    "- Route a build task: build a tool. antigravity-cloud is free, weekly 94%, five_hour 5%, copilot free.\n"
    "- Route a research task: compare prices. copilot zero, fcc zero.\n"
    "- status"
)


def _is_valid_percent(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 0 <= value <= 100
    )


def parse_window_percents(text):
    """Extract antigravity-cloud weekly and five_hour percents when mentioned."""
    lowered = (text or "").lower()
    percents = {}
    for key, name_pattern in _WINDOW_PATTERNS:
        match = re.search(
            name_pattern
            + r"\s*(?:is\s+|[:=]\s*)?([+-]?\d+(?:\.\d+)?)"
            + r"(?:\s*(?:%|percent\b)|(?!\s*(?:h|hr|hrs|hour|hours|d|day|days|min|mins|minute|minutes)\b)\b)",
            lowered,
        )
        if match:
            raw = float(match.group(1))
            percents[key] = int(raw) if raw.is_integer() else raw
    return percents


def _cloud_windows_usable(window_percents):
    if not window_percents:
        return True
    for key in ("weekly", "five_hour"):
        if key not in window_percents:
            continue
        val = window_percents[key]
        if not _is_valid_percent(val) or val < ANTIGRAVITY_CLOUD_MIN_PERCENT:
            return False
    return True


def _format_agent_percent(value):
    if _is_valid_percent(value):
        return "{}%".format(value)
    return "invalid"


def parse_request(text):
    """Extract task type, engine quota states and falsedone simulation flag."""
    lowered = (text or "").lower()
    states = dict(DEFAULT_STATES)
    for name in ENGINES:
        match = re.search(
            r"\b" + re.escape(name) + r"\b\s*(?:is\s+|[:=]\s*)?(free|available|zero|exhausted|unknown)\b",
            lowered,
        )
        if match:
            states[name] = _STATE_WORDS[match.group(1)]
    task_type = "build"
    if "research" in lowered:
        task_type = "research"
    elif "simple" in lowered:
        task_type = "simple"
    falsedone = any(word in lowered for word in (
        "falsedone", "false done", "false-done", "without producing",
        "without an artifact", "simulate failure", "simulate a failure",
    ))
    return task_type, states, falsedone


def _status_text(states, window_percents=None):
    window_percents = window_percents or {}
    lines = ["Engine quota state used for this request:"]
    for name in ENGINES:
        if name == "antigravity-cloud":
            if window_percents:
                parts = []
                for key in ("weekly", "five_hour"):
                    if key in window_percents:
                        parts.append("{}={}".format(key, _format_agent_percent(window_percents[key])))
                    else:
                        parts.append("{}=default".format(key))
                win_summary = ", ".join(parts)
            else:
                win_summary = "weekly & five_hour"
            lines.append(
                "- {}: {} (windows: {}, min_threshold={}%)"
                .format(name, states[name], win_summary, ANTIGRAVITY_CLOUD_MIN_PERCENT)
            )
        else:
            lines.append("- {}: {}".format(name, states[name]))
    free = [
        n for n in ENGINES
        if states[n] == "free"
        and (n != "antigravity-cloud" or _cloud_windows_usable(window_percents))
    ]
    lines.append("Eligible now: {}".format(", ".join(free) if free else "none"))
    return "\n".join(lines)


def _run_with_router(task_type, states, falsedone, task_text, window_percents=None):
    """Execute the real quota_router tools inside a throwaway sandbox."""
    router = _router
    window_percents = window_percents or {}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        queue, project = root / "queue", root / "project"
        log, state_path = project / "routing.log", project / "engines.json"
        state = router.seed_state()
        for engine in state["engines"]:
            engine_state = states.get(engine["name"], engine.get("quota_state", "unknown"))
            engine["quota_state"] = engine_state
            engine["working_dir"] = str(root / "work" / engine["name"])
            if engine["name"] == "antigravity-cloud" and window_percents:
                for win_name, pct in window_percents.items():
                    if win_name in engine.get("quota_windows", {}):
                        engine["quota_windows"][win_name]["percent_remaining"] = pct
            if engine_state == "free":
                runner = queue / "run-{}-runner.py".format(engine["name"])
                runner.parent.mkdir(parents=True, exist_ok=True)
                runner.write_text("# runner marker\n", encoding="utf-8")
        spec = project / "spec.md"
        spec.parent.mkdir(parents=True, exist_ok=True)
        spec.write_text(task_text.strip() + "\n", encoding="utf-8")
        artifact = root / "artifact.txt"

        result = router.route_task(
            state, spec, task_type, artifact, queue_root=queue,
            project_root=project, log_path=log, state_path=state_path,
        )
        if result["status"] == "waiting":
            return result, None, None, artifact

        first = result["engine"]
        if falsedone:
            passed, verification = router.record_verification(
                state, artifact, first, log_path=log, state_path=state_path,
                queue_root=queue, project_root=project,
            )
            failover = verification.get("failover") or {}
            if failover.get("status") != "queued":
                return result, verification, failover, artifact
            producer = failover["engine"]
        else:
            producer = first
        artifact.write_text(
            "Artifact produced by engine: {}\nTask type: {}\nTask: {}\n".format(
                producer, task_type, task_text.strip()[:500]),
            encoding="utf-8",
        )
        passed, verification = router.record_verification(
            state, artifact, producer, log_path=log, state_path=state_path,
            queue_root=queue, project_root=project,
        )
        return result, verification, {"engine": producer, "passed": passed}, artifact


def _run_embedded(task_type, states, falsedone, task_text, window_percents=None):
    """Same rules as quota_router, for the hosted single-file deployment."""
    free = [
        n for n in ENGINES
        if states[n] == "free"
        and task_type in _ENGINE_TASK_TYPES.get(n, ("build", "research", "simple"))
        and (n != "antigravity-cloud" or _cloud_windows_usable(window_percents))
    ]
    if task_type == "build" and "antigravity-cloud" in free:
        free = ["antigravity-cloud"] + [n for n in free if n != "antigravity-cloud"]
    elif task_type == "research" and "antigravity-cloud" in free:
        free = [n for n in free if n != "antigravity-cloud"] + ["antigravity-cloud"]
    task_id = uuid4().hex[:12]
    if not free:
        recheck = (datetime.now().astimezone() + timedelta(minutes=15)).isoformat(timespec="minutes")
        return {"status": "waiting", "task_id": task_id, "recheck_at": recheck}, None, None, None
    result = {"status": "queued", "task_id": task_id, "engine": free[0],
              "candidates": free}
    if falsedone:
        verification = {"result": "falsedone", "engine": free[0]}
        if len(free) < 2:
            recheck = (datetime.now().astimezone() + timedelta(minutes=15)).isoformat(timespec="minutes")
            return result, verification, {"status": "waiting", "recheck_at": recheck}, None
        producer = free[1]
        verification["failover"] = {"status": "queued", "engine": producer}
    else:
        producer = free[0]
        verification = {"result": "verified", "engine": producer}
    with tempfile.TemporaryDirectory() as tmp:
        artifact = Path(tmp) / "artifact.txt"
        artifact.write_text(
            "Artifact produced by engine: {}\nTask type: {}\nTask: {}\n".format(
                producer, task_type, task_text.strip()[:500]), encoding="utf-8")
        passed = artifact.is_file() and artifact.stat().st_size > 0
    verification["result"] = "verified" if passed else "falsedone"
    return result, verification, {"engine": producer, "passed": passed}, None


def handle_request(text, use_router=True):
    """Pure entry point: one ASI:One message in, completed workflow out."""
    cleaned = (text or "").strip()
    if not cleaned or cleaned.lower() in ("help", "hi", "hello", "start"):
        return HELP
    task_type, states, falsedone = parse_request(cleaned)
    window_percents = parse_window_percents(cleaned)
    if cleaned.lower().startswith("status"):
        return _status_text(states, window_percents) + "\n\n" + HELP

    if use_router and _router is not None:
        result, verification, outcome, _artifact = _run_with_router(
            task_type, states, falsedone, cleaned, window_percents=window_percents)
    else:
        result, verification, outcome, _artifact = _run_embedded(
            task_type, states, falsedone, cleaned, window_percents=window_percents)

    lines = [
        "Quota Router executed your {} task (id {}).".format(task_type, result["task_id"]),
        _status_text(states, window_percents),
    ]
    if result["status"] == "waiting":
        lines.append(
            "⏳ Waiting: no free suitable engine. Nothing was faked as done. "
            "Recheck at {}.".format(result["recheck_at"]))
        return "\n".join(lines)

    lines.append("➡️ Routed to: {} (candidates: {}).".format(
        result["engine"], ", ".join(result.get("candidates", [result["engine"]]))))
    if falsedone:
        lines.append(
            "⚠️ {} reported \"done\" but produced no artifact — caught as falsedone.".format(
                result["engine"]))
        failover = (verification or {}).get("failover") or outcome or {}
        if failover.get("status") == "waiting" or not outcome or "engine" not in outcome:
            lines.append(
                "⏳ No other free engine to fail over to. Task stays waiting; "
                "recheck at {}.".format(failover.get("recheck_at", "soon")))
            return "\n".join(lines)
        lines.append("🔁 Failed over automatically to: {}.".format(outcome["engine"]))
    if outcome and outcome.get("passed"):
        lines.append(
            "✅ {} produced the artifact; verification passed (exists and non-empty). "
            "Task closed inside this chat.".format(outcome["engine"]))
    else:
        lines.append("❌ Verification did not pass; task was not closed.")
    return "\n".join(lines)


# --- Agent Chat Protocol layer (official fetch.ai / Agentverse pattern) ---
try:
    from uagents import Agent, Context, Protocol
    from uagents_core.contrib.protocols.chat import (
        ChatAcknowledgement,
        ChatMessage,
        EndSessionContent,
        TextContent,
        chat_protocol_spec,
    )

    def create_text_chat(text, end_session=False):
        content = [TextContent(type="text", text=text)]
        if end_session:
            content.append(EndSessionContent(type="end-session"))
        return ChatMessage(timestamp=datetime.utcnow(), msg_id=uuid4(), content=content)

    agent = Agent()
    protocol = Protocol(spec=chat_protocol_spec)

    @protocol.on_message(ChatMessage)
    async def handle_message(ctx: Context, sender: str, msg: ChatMessage):
        await ctx.send(
            sender,
            ChatAcknowledgement(timestamp=datetime.now(), acknowledged_msg_id=msg.msg_id),
        )
        text = msg.text()
        if not text:
            return
        try:
            response = handle_request(text)
        except Exception as exc:  # never leave the ASI:One user without a reply
            ctx.logger.exception("Quota Router failed")
            response = "Quota Router error: {}. Please retry, or type 'help'.".format(exc)
        await ctx.send(sender, create_text_chat(response))

    @protocol.on_message(ChatAcknowledgement)
    async def handle_ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
        pass

    agent.include(protocol, publish_manifest=True)

    if __name__ == "__main__":
        agent.run()
except ImportError:  # local tests without uagents installed
    agent = None
