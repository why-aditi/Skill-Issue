"""Plain-English case trace (spec §10 "2-minute explain view") and case-file fetch, for the API hooks.

`meko_trace(case_id, meko_conversation_id)` and `case_artifact(case_id, meko_artifact_hash)` match
api/hooks.py (sync). The trace is built from the Meko conversation (`conversation_get`); if Meko is
unavailable it falls back to Postgres rows only; None means the API's own fallback applies.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from agents.case_analyst import case_conversation_id, default_meko, restore_state, run_sync
from agents.contracts import CaseDecision, DecisionRecord
from agents.prompts import Evidence
from api.schemas import CaseTrace, EvidenceBullet
from meko.client import MekoClient, MekoError
from meko.models import Conversation

log = logging.getLogger(__name__)

VERB = {"ALLOW": "Allowed", "STEP_UP": "Stepped up", "BLOCK": "Blocked"}
_SUMMARY = re.compile(r"^summary:\s*(.*)$", re.M)
_HEAD = re.compile(r"^(RISK SIGNAL|ATTACKER FINGERPRINT)[^\n]*", re.M)


def _first_sentence(text: str) -> str:
    text = " ".join(text.split())
    m = re.match(r"(.+?[.!?])(\s|$)", text)
    return m.group(1) if m else text


def verdict_sentence(d: CaseDecision, user_id: str) -> str:
    verb = VERB[d.action]
    first = _first_sentence(d.why_plain)
    if first.lower().startswith(verb.lower()):
        return first
    return f"{verb} {user_id}: {first}"


def plain(x: Evidence) -> str:
    """One evidence bullet in plain words."""
    if x.kind == "fingerprint":
        typ = re.search(r"type=(\S+)", x.text)
        status = "a confirmed" if x.promoted else "an unconfirmed (draft)"
        return (
            f"Matches {status} attacker fingerprint {x.id}"
            + (f" ({typ.group(1).replace('_', ' ')})" if typ else "")
            + f" at the {x.band or 'low'} band ({(x.score or 0):.2f})."
        )
    if x.kind == "signal":
        m = _SUMMARY.search(x.text)
        agent = re.search(r"agent=(\S+)", x.text)
        body = m.group(1) if m else _HEAD.sub("", x.text).strip().splitlines()[0]
        who = agent.group(1).replace("_", " ") if agent else "a signal agent"
        return f"{who} flagged: {body}" + (f" (risk {x.score:.2f})." if x.score is not None else ".")
    if x.kind == "playbook":
        lines = [ln.strip("# ").strip() for ln in x.text.splitlines() if ln.strip()]
        head = lines[0] if lines else x.id
        rest = _first_sentence(" ".join(lines[1:]))[:180] if len(lines) > 1 else ""
        return f"Playbook - {head}" + (f": {rest}" if rest else ".")
    return _first_sentence(x.text)[:200]


def degraded_notes(st: Any) -> list[str]:
    """Plain-English notes for anything that failed or came back empty (failure drills, §15)."""
    notes = []
    if st.get("retrieval_error"):
        notes.append(
            "Degraded: Meko retrieval failed or timed out, so no signals, fingerprints or playbook "
            "passages were retrieved; the decision used the gathered events only."
        )
    elif st.get("mode") == "meko" and "retrieve" in st.get("completed_steps", []):
        if not st.get("signals") and not st.get("pattern_matches"):
            notes.append("No matching attacker fingerprints or prior signals were found in Meko.")
        elif not st.get("pattern_matches"):
            notes.append("No matching attacker fingerprints were found in Meko.")
    if st.get("llm_error"):
        notes.append(
            "Degraded: the AI model was unavailable, so the safe default (STEP_UP) was used."
            if st.get("llm_failure") == "unavailable"
            else "Degraded: the AI model returned invalid decision JSON twice, so the safe default "
            "(STEP_UP) was used."
        )
    return notes


def build_trace(conv: Conversation, artifact_hash: str | None = None) -> CaseTrace | None:
    """CaseTrace from the analyst's conversation turns; None if the case has no decision yet."""
    st = restore_state(conv)
    rec: DecisionRecord | None = st.get("record")
    d = rec.decision if rec else st.get("decision")
    case = st.get("case")
    user = case.user_id if case else str(conv.metadata.get("user_id", "this account"))
    if d is None:
        return CaseTrace(
            verdict_sentence=f"Case on {user} is still being analysed "
            f"(completed: {', '.join(st.get('completed_steps', [])) or 'nothing yet'}).",
            evidence=[],
            steps_considered=list(st.get("completed_steps", [])),
            what_would_change_my_mind="",
            cost=_cost(st, rec),
            technical=_technical(conv, st, rec, artifact_hash),
        )
    items: list[Evidence] = [
        *st.get("pattern_matches", []),
        *st.get("signals", []),
        *st.get("playbook_excerpts", []),
    ]
    by_id = {x.id: x for x in items}
    for e in st.get("events", []):
        by_id.setdefault(
            e.event_id,
            Evidence(
                id=e.event_id,
                kind="event",
                text=f"{e.type} event on day {e.day} at {e.ts:%H:%M}"
                + (f" from ASN {e.asn}" if e.asn else "")
                + (f" ({e.country})" if e.country else "")
                + (f" using {e.ua_family}" if e.ua_family else "")
                + ".",
            ),
        )
    chosen = [by_id[i] for i in dict.fromkeys(d.evidence_ids) if i in by_id][:3]
    ranked = sorted(
        [x for x in items if x.kind != "playbook"], key=lambda x: (x.kind != "fingerprint", -(x.score or 0))
    )
    for x in [*ranked, *items]:
        if len(chosen) >= 3:
            break
        if x not in chosen:
            chosen.append(x)
    return CaseTrace(
        verdict_sentence=verdict_sentence(d, user),
        evidence=[EvidenceBullet(text=plain(x), source_kind=x.kind, source_id=x.id) for x in chosen],
        steps_considered=[*d.steps_considered, *degraded_notes(st)],
        what_would_change_my_mind=d.what_would_change_my_mind,
        cost=_cost(st, rec),
        technical=_technical(conv, st, rec, artifact_hash),
        llm_error=bool(st.get("llm_error", False)),
    )


def _cost(st: Any, rec: DecisionRecord | None) -> dict[str, float]:
    return {
        "tokens": float(st.get("tokens_in", 0) + st.get("tokens_out", 0)),
        "meko_searches": float(st.get("meko_searches", 0)),
        "latency_ms": float(rec.latency_ms if rec else st.get("llm_latency_ms", 0)),
    }


def _technical(
    conv: Conversation, st: Any, rec: DecisionRecord | None, artifact_hash: str | None
) -> dict[str, Any]:
    mem = [*st.get("signals", []), *st.get("pattern_matches", [])]
    return {
        "source": "meko_conversation",
        "meko_conversation_id": conv.conversation_id,
        "meko_artifact_hash": artifact_hash or (rec.meko_artifact_hash if rec else None),
        "prompt_hash": st.get("prompt_hash"),
        "mode": st.get("mode"),
        "model": st.get("llm_model"),
        "completed_steps": list(st.get("completed_steps", [])),
        "truncated": bool(st.get("truncated", False)),
        "raw_memory_text": {x.id: x.text for x in mem},
        "playbook_ids": [x.id for x in st.get("playbook_excerpts", [])],
        "retrieval_error": bool(st.get("retrieval_error", False)),
        "llm_failure": st.get("llm_failure"),
        "degraded": degraded_notes(st),
    }


async def abuild_trace(meko: MekoClient, conversation_id: str) -> CaseTrace | None:
    return build_trace(await meko.conversation_get(conversation_id))


def postgres_trace(case_id: str) -> CaseTrace | None:
    """Postgres-only trace (no Meko): reuses the API's row-based builder. None if no DB/case."""
    try:
        from api import main as api_main
        from api.db import Case, SessionLocal

        with SessionLocal() as s:
            c = s.get(Case, case_id)
            if c is None:
                return None
            d = api_main._latest_decision(s, case_id)
            return api_main._fallback_trace(c, d, api_main._signals(s, c, d))
    except Exception as exc:  # noqa: BLE001 - no DB -> the API falls back on its own
        log.info("postgres trace for %s unavailable: %s", case_id, exc)
        return None


def meko_trace(
    case_id: str, meko_conversation_id: str | None, *, meko: MekoClient | None = None
) -> CaseTrace | None:
    """api.hooks.meko_trace: Meko conversation first, Postgres rows second."""
    conv_id = meko_conversation_id or case_conversation_id(case_id)
    client = meko or default_meko()
    if conv_id and client is not None:
        try:
            trace = run_sync(abuild_trace(client, conv_id))
            if trace is not None:
                return trace
        except MekoError as exc:
            log.warning("trace for %s: conversation_get failed: %s", case_id, exc)
    return postgres_trace(case_id)


async def acase_artifact(meko: MekoClient, meko_artifact_hash: str) -> dict[str, Any]:
    a = await meko.artifact_get(meko_artifact_hash)
    try:
        body: dict[str, Any] = json.loads(a.content)
    except json.JSONDecodeError:
        body = {"content": a.content}
    return {"source": "meko", "hash": a.hash, "name": a.name, **body}


def case_artifact(
    case_id: str, meko_artifact_hash: str | None, *, meko: MekoClient | None = None
) -> dict[str, Any] | None:
    """api.hooks.case_artifact: the case file via artifact_get. None -> API builds it from Postgres."""
    client = meko or default_meko()
    if not meko_artifact_hash or client is None:
        return None
    try:
        return run_sync(acase_artifact(client, meko_artifact_hash))
    except MekoError as exc:
        log.warning("case file for %s: artifact_get failed: %s", case_id, exc)
        return None
