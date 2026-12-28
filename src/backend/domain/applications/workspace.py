"""A role's workspace: what Richard (and the agents) track on a role beyond the screening data.

Shape (every key optional, unknown keys dropped):
    stage_dates: {<stage>: "YYYY-MM-DD"}      furthest stage reached, with the day of each step
    money:       {offer, want, current}        free text each
    links:       [{kind, url}]                 kind: LinkedIn | Portal | Board | Applied via | Other
    activity:    [{id, date, text, src, kind}] dated log, newest last
    artifacts:   [{id, kind, title, state, src, date, body, to}]  CVs, form answers, emails, messages
    outcome:     Missed | Not even close | Role closed | Withdrew   (set when the process closes)
    standby:     true while an active process is on hold
    doc:         {blocks: [Block], pages: [{id, title, blocks: [Block]}]}
                 Block = {t: p|h|li|todo|q|code|sub, x, done?, page?, role?}

Written whole by the dashboard (PUT /applications/{id}/workspace) and appended to by the
agents (POST /events). Stored in its own column and written on its own, so a whole-row
update from an older snapshot never reverts it.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date
from typing import Any, Optional

from backend.domain.shared.errors import InvalidValueError

STAGES = ("Applied", "Screening", "Technical", "3rd call", "4th+ call", "Founder call", "Offer")
LINK_KINDS = ("LinkedIn", "Portal", "Board", "Applied via", "Other")
SOURCES = ("you", "Claude", "Codex", "Search")
ACTIVITY_KINDS = ("note", "status", "stage", "found", "cv", "form", "email", "message", "page")
ARTIFACT_KINDS = ("CV", "Form answers", "Email", "Message", "Other")
ARTIFACT_STATES = ("draft", "sent", "used")
# How a closed process ended (application_stage Closed), and whether an active one is on hold.
OUTCOMES = ("Missed", "Not even close", "Role closed", "Withdrew")
BLOCK_TYPES =("p", "h", "li", "todo", "q", "code", "sub")

MAX_BYTES = 400_000
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _text(value: Any, limit: int = 20_000) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _day(value: Any) -> Optional[str]:
    if isinstance(value, str) and _DATE.match(value):
        try:
            date.fromisoformat(value)
            return value
        except ValueError:
            return None
    return None


def _pick(value: Any, allowed: tuple[str, ...], default: str) -> str:
    return value if value in allowed else default


def _id(value: Any) -> str:
    return value[:64] if isinstance(value, str) and value else uuid.uuid4().hex[:12]


def _blocks(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for b in raw if isinstance(raw, list) else []:
        if not isinstance(b, dict):
            continue
        block: dict[str, Any] = {"t": _pick(b.get("t"), BLOCK_TYPES, "p"), "x": _text(b.get("x"))}
        if b.get("done") is True:
            block["done"] = True
        for key in ("page", "role"):
            if isinstance(b.get(key), str) and b[key]:
                block[key] = b[key][:64]
        out.append(block)
    return out


def normalize_workspace(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise InvalidValueError("workspace must be an object")
    ws: dict[str, Any] = {}

    stage_dates = raw.get("stage_dates")
    if isinstance(stage_dates, dict):
        ws["stage_dates"] = {s: d for s in STAGES if (d := _day(stage_dates.get(s)))}

    money = raw.get("money")
    if isinstance(money, dict):
        ws["money"] = {k: _text(money.get(k), 200) for k in ("offer", "want", "current")}

    links = raw.get("links")
    if isinstance(links, list):
        ws["links"] = [
            {"kind": _pick(l.get("kind"), LINK_KINDS, "Other"), "url": _text(l.get("url"), 2000)}
            for l in links
            if isinstance(l, dict)
        ]

    activity = raw.get("activity")
    if isinstance(activity, list):
        ws["activity"] = [
            {
                "id": _id(e.get("id")),
                "date": _day(e.get("date")) or date.today().isoformat(),
                "text": _text(e.get("text"), 2000),
                "src": _pick(e.get("src"), SOURCES, "you"),
                "kind": _pick(e.get("kind"), ACTIVITY_KINDS, "note"),
            }
            for e in activity
            if isinstance(e, dict) and _text(e.get("text"))
        ]

    artifacts = raw.get("artifacts")
    if isinstance(artifacts, list):
        ws["artifacts"] = [
            {
                "id": _id(a.get("id")),
                "kind": _pick(a.get("kind"), ARTIFACT_KINDS, "Other"),
                "title": _text(a.get("title"), 300),
                "state": _pick(a.get("state"), ARTIFACT_STATES, "draft"),
                "src": _pick(a.get("src"), SOURCES, "you"),
                "date": _day(a.get("date")) or date.today().isoformat(),
                "body": _text(a.get("body"), 50_000),
                "to": _text(a.get("to"), 300),
            }
            for a in artifacts
            if isinstance(a, dict)
        ]

    doc = raw.get("doc")
    if isinstance(doc, dict):
        pages = doc.get("pages") if isinstance(doc.get("pages"), list) else []
        ws["doc"] = {
            "blocks": _blocks(doc.get("blocks")),
            "pages": [
                {"id": _id(p.get("id")), "title": _text(p.get("title"), 300) or "Untitled", "blocks": _blocks(p.get("blocks"))}
                for p in pages
                if isinstance(p, dict)
            ],
        }

    if raw.get("outcome") in OUTCOMES:
        ws["outcome"] = raw["outcome"]
    if raw.get("standby") is True:
        ws["standby"] = True

    if len(json.dumps(ws)) > MAX_BYTES:
        raise InvalidValueError(f"workspace is larger than {MAX_BYTES} bytes")
    return ws


def append_event(
    workspace: dict[str, Any],
    *,
    text: str,
    kind: str = "note",
    src: str = "you",
    day: Optional[str] = None,
    stage: Optional[str] = None,
    artifact: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Return a new workspace with one activity entry added (and a stage date or an
    artifact when given). Raises InvalidValueError for an unknown stage or empty text."""
    if not isinstance(text, str) or not text.strip():
        raise InvalidValueError("event text is required")
    ws = normalize_workspace(workspace or {})
    when = _day(day) or date.today().isoformat()
    if stage is not None:
        if stage not in STAGES:
            raise InvalidValueError(f"unknown stage {stage!r}; use one of {', '.join(STAGES)}")
        dates = ws.setdefault("stage_dates", {})
        dates[stage] = when
        # Reaching a stage means every earlier one happened too.
        for earlier in STAGES[: STAGES.index(stage)]:
            dates.setdefault(earlier, when)
        kind = "stage"
    ws.setdefault("activity", []).append(
        {"id": uuid.uuid4().hex[:12], "date": when, "text": text, "src": src, "kind": kind}
    )
    if artifact:
        ws.setdefault("artifacts", []).append({**artifact, "date": artifact.get("date") or when, "src": artifact.get("src") or src})
    return normalize_workspace(ws)
