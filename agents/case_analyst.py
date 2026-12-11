"""Case Analyst (LLM, decides) - spec §7.5. LangGraph: gather -> retrieve -> decide -> record.

- gather: user profile + recent events (ProfileStore; 48 h in Meko mode, the whole history in baseline).
- retrieve: Meko mode -> this run's signals for the account (in process), every fingerprint in
  si-patterns (promoted list + drafts, listed once per sim hour) matched locally on the latest login's
  infra, and ONE context_search on si-playbooks (top 3 features), cached per run, sim day and query.
  Baseline mode -> no Meko search: every prior signal and the full kb/ text (§11), cut to the
  baseline prompt cap in `decide` (agents.prompts.baseline_prompt_budget, 3,500 by default).
- decide: ONE `llm.complete(json_mode=True, schema=CaseDecision)` (the router does the one repair
  retry). Invalid output / LLM down -> `fallback` forces STEP_UP with llm_error (never ALLOW).
- record: track_token_usage, artifact_put of the case file for non-ALLOW, optional decisions row.

Runs as the LIBRARIAN Meko identity (§6 two-identity table: Aditi's account runs the Librarian and
the Case Analyst), so it can also see draft fingerprints; drafts are labelled and the prompt never
lets a draft justify BLOCK.

Replay and resume (§7): every node writes a conversation turn (content, reasoning, plan, and in
metadata the completed steps plus the node's output). `resume_case` rebuilds the state from
`conversation_get` and re-runs the graph; nodes whose output is restored are skipped, so a decided
case is never sent to the LLM again. `arm_chaos(step)` (or env CASE_ANALYST_KILL_AFTER) kills the
next case right after that step.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import operator
import os
import re
import time
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict, cast

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from pydantic import BaseModel, ValidationError

from agents.config import AgentsConfig
from agents.contracts import Case, CaseDecision, DecisionRecord, Signal
from agents.ports import LLMPort, MekoPort, ProfileStore
from agents.prompts import (
    Evidence,
    activity_summary,
    baseline_prompt_budget,
    build_messages,
    meko_activity_summary_on,
)
from data.schema import Event, UserProfile
from llm.models import LLMClient, LLMError, LLMOutputError
from meko.client import MekoClient, MekoError
from meko.models import Conversation, band, datapack

log = logging.getLogger(__name__)

Step = Literal["gather", "retrieve", "decide", "fallback", "record"]
Mode = Literal["meko", "baseline"]
STEPS: tuple[Step, ...] = ("gather", "retrieve", "decide", "record")
KB_DIR = Path(__file__).resolve().parent.parent / "kb"
MEKO_PROMPT_BUDGET = 6_000  # §8: hard cap on Case Analyst input tokens in Meko mode
BASELINE_HISTORY_HOURS = 24 * 365  # "all of the account's events"
SIGNAL_LIMIT = 10
PATTERN_PLAYBOOK_LIMIT = 10
# Hard deadline per analyst context_search, retries included (MekoClient alone: 30 s x 4 tries).
# ponytail: one env knob; per-datapack deadlines if real Meko latency differs a lot by datapack.
SEARCH_DEADLINE_S = float(os.getenv("CASE_ANALYST_SEARCH_TIMEOUT_S", "8"))


# Per-process retrieval caches (see `retrieve`). Keys start with the run id, so runs never share entries.
_PLAYBOOKS: dict[tuple[str, str, str], list[Evidence]] = {}  # (run, sim date, query) -> passages
_FINGERPRINTS: dict[tuple[str, int], list[tuple[Any, bool]]] = {}  # (run, sim-hour bucket) -> list


def clear_retrieval_caches() -> None:
    """Drop the playbook and fingerprint caches (tests; a long-lived process that reuses a run id)."""
    _PLAYBOOKS.clear()
    _FINGERPRINTS.clear()


async def listed_fingerprints(
    meko: MekoClient, run_id: str, at: datetime, cfg: AgentsConfig
) -> list[tuple[Any, bool]]:
    """(Fingerprint, promoted) for every fingerprint in si-patterns: the promoted list plus the
    librarian's private drafts, read once per sim-hour bucket (pattern_cache.ttl_sim_hours) per run.
    Listing is memory_get_all, not a search. A promoted entry wins over a draft with the same id."""
    from agents.pipeline import fingerprint_of, promoted_fingerprints

    key = (run_id, int(at.timestamp() // (3600 * cfg.pattern_cache.ttl_sim_hours)))
    if key not in _FINGERPRINTS:
        pack = datapack("patterns")
        promoted = await asyncio.wait_for(promoted_fingerprints(meko, pack, run_id), SEARCH_DEADLINE_S)
        drafts: list[Any] = []
        page, pages = 1, 1
        while page <= pages:
            res = await asyncio.wait_for(
                meko.memory_get_all(pack, page=page, page_size=100), SEARCH_DEADLINE_S
            )
            drafts += [fingerprint_of(r.memory_id, r.text, r.metadata) for r in res.memories
                       if _FP_ID.search(r.text)]
            pages, page = res.total_pages, page + 1
        ids = {f.pattern_id for f in promoted}
        for k in [k for k in _FINGERPRINTS if k[0] == run_id]:
            del _FINGERPRINTS[k]  # keep only the current bucket per run
        _FINGERPRINTS[key] = [(f, True) for f in promoted] + [(f, False) for f in drafts
                                                              if f.pattern_id not in ids]
    return _FINGERPRINTS[key]


def playbook_search_pack() -> str:
    """Datapack the Case Analyst's playbook search reads: SI_PLAYBOOK_DATAPACK, else si-playbooks (or
    dev-playbooks). Override it when the searching key can't read the usual pack: on Meko Cloud a
    contributor got 0 hits on knowledge-base documents the pack's owner uploaded (Dec 2026), so the field
    key searches a pack it owns, with the playbooks uploaded under that key."""
    return os.getenv("SI_PLAYBOOK_DATAPACK") or datapack("playbooks")


class ChaosKill(RuntimeError):
    """Raised by the chaos switch after a node completes (§7 replay and resume demo)."""


class CaseState(TypedDict, total=False):
    case: Case  # required input
    run_id: str  # required input
    mode: Mode
    conversation_id: str | None
    profile: UserProfile | None
    events: list[Event]  # gather
    signals: list[Evidence]  # retrieve: si-signals hits (baseline: prior signals)
    pattern_matches: list[Evidence]  # retrieve: si-patterns hits
    playbook_excerpts: list[Evidence]  # retrieve: top si-playbooks passages (baseline: all of kb/)
    meko_searches: int
    retrieval_error: bool
    llm_raw: str | None  # raw LLM text (Phase-1 stub path reads it when no LLM is wired)
    attempts: int
    decision: CaseDecision | None
    llm_error: bool
    llm_failure: Literal["unavailable", "invalid_output"] | None  # why the LLM gave no decision
    llm_model: str | None
    tokens_in: int
    tokens_out: int
    llm_latency_ms: int
    prompt_hash: str | None
    truncated: bool
    record: DecisionRecord | None
    completed_steps: Annotated[list[Step], operator.add]


# ---- state <-> Meko conversation metadata --------------------------------------------------------
_MODELS: dict[str, type[BaseModel]] = {
    "case": Case,
    "profile": UserProfile,
    "events": Event,
    "signals": Evidence,
    "pattern_matches": Evidence,
    "playbook_excerpts": Evidence,
    "decision": CaseDecision,
    "record": DecisionRecord,
}


def _dump(v: Any) -> Any:
    if isinstance(v, Event):
        return v.for_agents()  # never ship ground truth to Meko
    if isinstance(v, BaseModel):
        return v.model_dump(mode="json")
    if isinstance(v, list):
        return [_dump(x) for x in v]
    return v


def _load(key: str, v: Any) -> Any:
    model = _MODELS.get(key)
    if model is None or v is None:
        return v
    if isinstance(v, list):
        return [model.model_validate(x) for x in v]
    return model.model_validate(v)


def restore_state(conv: Conversation) -> CaseState:
    """Replay the conversation's step turns into a CaseState (used by resume and the trace)."""
    meta = conv.metadata
    state: dict[str, Any] = {"conversation_id": conv.conversation_id, "completed_steps": []}
    if "case" in meta:
        state["case"] = _load("case", meta["case"])
    state["run_id"] = meta.get("run_id", "")
    state["mode"] = meta.get("mode", "meko")
    for msg in conv.messages:
        step = msg.metadata.get("step")
        if step is None:
            continue
        for k, v in (msg.metadata.get("patch") or {}).items():
            state[k] = _load(k, v)
        state["completed_steps"].append(step)
    return cast(CaseState, state)


# ---- helpers ---------------------------------------------------------------------------------------
_FEATURES = re.compile(r"^features:\s*(.*)$", re.M)
_KV = re.compile(r"(\w+)=([^,\n]+)")
_SCORE = re.compile(r"\bscore=([0-9.]+)")
_FP_ID = re.compile(r"ATTACKER FINGERPRINT (\S+)")


def _features(text: str) -> list[tuple[str, str]]:
    m = _FEATURES.search(text)
    return [(k, v.strip()) for k, v in _KV.findall(m.group(1))] if m else []


def _risk(text: str) -> float | None:
    m = _SCORE.search(text)
    return float(m.group(1)) if m else None


def playbook_query(signals: Sequence[Evidence], events: Sequence[Event], top: int) -> str:
    """si-playbooks query in plain words from the strongest features (e.g. "new country new asn"), so
    false-positive guidance ranks as well as attack typology; event types only when there are none."""
    words: list[str] = []
    for s in sorted(signals, key=lambda s: s.score or 0.0, reverse=True):
        for k, _ in _features(s.text):
            w = k.replace("_", " ")
            if len(words) < top and w not in words:
                words.append(w)
    if not words:  # no signal features: fall back to what the account did
        words = sorted({e.type for e in events})
    return " ".join(words)


def kb_sections(kb_dir: Path = KB_DIR) -> list[Evidence]:
    """Full playbook text for baseline mode, one Evidence per `## ` section (id `<file>#<n>`)."""
    out: list[Evidence] = []
    for path in sorted(kb_dir.glob("*.md")):
        if path.name.lower() == "readme.md":
            continue
        chunks = re.split(r"(?m)^(?=## )", path.read_text(encoding="utf-8"))
        out += [
            Evidence(id=f"{path.name}#{i}", kind="playbook", text=c.strip())
            for i, c in enumerate(chunks)
            if c.strip()
        ]
    return out


_AGENT = re.compile(r"\bagent=(\w+)")
STRONG_SIGNAL = 0.4  # §6/§7: the signal-write threshold


FINGERPRINT_REASON = "promoted fingerprint at High band"
MONEY_REASON = "money movement after strong signals from independent agents"


def promoted_high_ids(patterns: Sequence[Evidence]) -> list[str]:
    """Ids of the promoted fingerprints the analyst saw at the High band (sorted, deduplicated)."""
    return sorted({p.id for p in patterns if p.promoted and p.band == "high"})


def block_reason(patterns: Sequence[Evidence], signals: Sequence[Evidence]) -> str | None:
    """Why BLOCK is allowed (kb/step-up-policy.md, prompts.SYSTEM), or None. Enforced in code because
    the prompt alone does not bind the LLM: a promoted fingerprint at High band, OR money movement
    (a transaction signal) on top of strong signals from at least two independent agents.
    The fingerprint reason wins when both hold; it is the one the bench credits to memory."""
    if promoted_high_ids(patterns):
        return FINGERPRINT_REASON
    agents = {
        m.group(1) for s in signals if (s.score or 0.0) >= STRONG_SIGNAL and (m := _AGENT.search(s.text))
    }
    if "transaction" in agents and len(agents) >= 2:
        return MONEY_REASON
    return None


def enforce_block_policy(
    d: CaseDecision, patterns: Sequence[Evidence], signals: Sequence[Evidence]
) -> CaseDecision:
    """Downgrade a BLOCK the evidence does not support to STEP_UP (never to ALLOW)."""
    if d.action != "BLOCK" or block_reason(patterns, signals):
        return d
    note = ("Policy check: BLOCK needs a promoted High-band fingerprint or money movement after strong "
            "signals from two agents; neither is in the evidence, so the account is stepped up instead.")
    why = d.why_plain.removeprefix("Blocked:").strip()
    return d.model_copy(update={
        "action": "STEP_UP",
        "why_plain": f"Stepped up: {why}" if why else "Stepped up: BLOCK was not supported by the evidence.",
        "steps_considered": [*d.steps_considered, note],
    })


def _signal_evidence(s: Signal) -> Evidence:
    return Evidence(
        id=s.meko_memory_id or f"sig_{s.scored.event_id}",
        kind="signal",
        text=s.memory_text(),
        score=s.scored.score.final,
    )


def fallback_decision(reason: Literal["unavailable", "invalid_output"] | None = None) -> CaseDecision:
    """§7.5 guardrail: LLM down or second validation failure -> STEP_UP (the safe default)."""
    if reason == "unavailable":
        why = "the AI model was unavailable, so the safe default was used"
        step = "llm_error: model unavailable (every provider failed); safe default STEP_UP applied"
    else:
        why = "the automated analyst could not produce a valid decision, so the safe default was used"
        step = "llm_error: decision JSON failed validation twice; safe default STEP_UP applied"
    return CaseDecision(
        action="STEP_UP",
        confidence=0.0,
        why_plain=f"Stepped up: {why} and the account is asked to verify itself as a precaution.",
        evidence_ids=[],
        steps_considered=[step],
        what_would_change_my_mind="A valid analyst decision on retry.",
    )


def parse_decision(raw: str | dict[str, Any] | None) -> CaseDecision | None:
    if raw is None:
        return None
    try:
        if isinstance(raw, dict):
            return CaseDecision.model_validate(raw)
        return CaseDecision.model_validate_json(raw)
    except ValidationError:
        return None


def render_case_file(state: CaseState, rec: DecisionRecord) -> dict[str, Any]:
    """Case file for non-ALLOW decisions: JSON + rendered markdown (§6 artifact_put)."""
    case, d = state["case"], rec.decision
    items = [
        *state.get("signals", []),
        *state.get("pattern_matches", []),
        *state.get("playbook_excerpts", []),
    ]
    cited = [x for x in items if x.id in d.evidence_ids]
    md = "\n".join(
        [
            f"# Case {case.case_id}: {d.action}",
            "",
            f"- Account: {case.user_id}",
            f"- Opened: {case.opened_at.isoformat()} (risk {case.risk_at_open:.2f})",
            f"- Decision: **{d.action}** at {d.confidence:.0%} confidence"
            + (" (llm_error fallback)" if rec.llm_error else ""),
            f"- Mode: {state.get('mode', 'meko')}",
            "",
            "## Why",
            d.why_plain,
            "",
            "## Evidence",
            *[f"- `{x.id}` ({x.kind}): {x.text.splitlines()[0]}" for x in cited],
            *([] if cited else ["- (none cited)"]),
            "",
            "## Steps considered",
            *[f"- {s}" for s in d.steps_considered],
            "",
            "## What would change my mind",
            d.what_would_change_my_mind,
        ]
    )
    return {
        "case": case.model_dump(mode="json"),
        "decision": rec.model_dump(mode="json"),
        "mode": state.get("mode", "meko"),
        "evidence": [x.model_dump(mode="json") for x in cited],
        "prompt_hash": state.get("prompt_hash"),
        "truncated": state.get("truncated", False),
        "markdown": md,
    }


# ---- runtime registry (resume + hooks) -------------------------------------------------------------
@dataclass
class _CaseCtx:
    case: Case
    mode: Mode
    cfg: AgentsConfig
    meko: MekoClient | None
    llm: LLMClient | None
    store: ProfileStore | None
    run_id: str
    prior_signals: Sequence[Signal] = ()
    db: Callable[[], Any] | None = None
    kill_after: Step | None = None
    conversation_id: str | None = None
    loop: asyncio.AbstractEventLoop | None = None
    t0: float = field(default_factory=time.perf_counter)
    record: DecisionRecord | None = None
    search_meko: MekoClient | None = None  # playbook context_search only (None: `meko`)


_CASES: dict[str, _CaseCtx] = {}
_chaos: list[Step] = []
_default_meko: list[MekoClient] = []
if (_env_kill := os.getenv("CASE_ANALYST_KILL_AFTER")) in STEPS:
    _chaos.append(_env_kill)


def arm_chaos(step: Step | None) -> None:
    """Chaos switch: kill the NEXT case right after `step` completes (one-shot). None disarms."""
    _chaos.clear()
    if step is not None:
        _chaos.append(step)


def default_meko() -> MekoClient | None:
    """Librarian-identity client for the API hooks: the one the analyst last used, else from env."""
    if _default_meko:
        return _default_meko[-1]
    if os.getenv("MEKO_URL") or os.getenv("MEKO_LIBRARIAN_API_KEY"):
        return MekoClient.from_env("librarian")
    return None


def case_conversation_id(case_id: str) -> str | None:
    ctx = _CASES.get(case_id)
    return ctx.conversation_id if ctx else None


def run_sync[T](coro: Coroutine[Any, Any, T], loop: asyncio.AbstractEventLoop | None = None) -> T:
    """Run an agent coroutine from a sync hook: on the run's own loop when it is alive in another
    thread (clients bound to it stay valid), else on a fresh loop."""
    if loop is not None and loop.is_running():
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is not loop:
            return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=300)
    return asyncio.run(coro)


# ---- the graph -------------------------------------------------------------------------------------
def build_case_analyst(
    cfg: AgentsConfig,
    *,
    meko: MekoPort | MekoClient | None = None,
    llm: LLMPort | LLMClient | None = None,
    store: ProfileStore | None = None,
    ctx: _CaseCtx | None = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Compile the Case Analyst graph. With no deps it is the Phase-1 stub (decide validates llm_raw)."""
    m = cast(MekoClient | None, ctx.meko if ctx else meko)
    search_m = (ctx.search_meko if ctx else None) or m  # client for the one playbook context_search
    lm = cast(LLMClient | None, ctx.llm if ctx else llm)
    st = ctx.store if ctx else store
    ca = cfg.case_analyst

    async def turn(step: Step, state: CaseState, out: dict[str, Any], content: str, reasoning: str) -> None:
        conv = state.get("conversation_id")
        if m is None or conv is None:
            return
        done = [*state.get("completed_steps", []), *out.get("completed_steps", [])]
        nxt = [s for s in STEPS if s not in done]
        patch = {k: _dump(v) for k, v in out.items() if k != "completed_steps"}
        try:
            await m.conversation_add_message(
                conv,
                f"step: {step}",  # Meko turns are input/output pairs; the step name is the "input"
                content,
                reasoning=reasoning,
                plan="Plan: " + " -> ".join(STEPS) + ". Next: " + (" -> ".join(nxt) or "done"),
                metadata={"step": step, "completed_steps": done, "patch": patch},
            )
        except MekoError as exc:
            log.warning("case %s: conversation turn %s not written: %s", state["case"].case_id, step, exc)

    def chaos(step: Step) -> None:
        if ctx is not None and ctx.kill_after == step:
            ctx.kill_after = None
            raise ChaosKill(f"chaos switch: killed case {ctx.case.case_id} after {step}")

    async def gather(state: CaseState) -> dict[str, Any]:
        if "gather" in state.get("completed_steps", []):
            return {}
        case, mode = state["case"], state.get("mode", "meko")
        hours = ca.gather_hours if mode == "meko" else BASELINE_HISTORY_HOURS
        profile = st.get_user_profile(case.user_id) if st else None
        events = list(st.recent_events(case.user_id, hours, until=case.opened_at)) if st else []
        out = {"profile": profile, "events": events, "completed_steps": ["gather"]}
        await turn(
            "gather",
            state,
            out,
            f"Gathered profile ({'found' if profile else 'missing'}) and {len(events)} events "
            f"for {case.user_id} ({f'last {hours} h' if mode == 'meko' else 'full history'}).",
            "Start from what the account normally looks like and what it did recently.",
        )
        chaos("gather")
        return out

    async def retrieve(state: CaseState) -> dict[str, Any]:
        if "retrieve" in state.get("completed_steps", []):
            return {}
        case, mode = state["case"], state.get("mode", "meko")
        events = state.get("events", [])
        signals: list[Evidence] = []
        patterns: list[Evidence] = []
        playbooks: list[Evidence] = []
        searches, error = 0, False
        if mode == "baseline":
            mine = [s for s in (ctx.prior_signals if ctx else ()) if s.scored.user_id == case.user_id]
            signals = [_signal_evidence(s) for s in sorted(mine, key=lambda s: s.scored.ts)]
            playbooks = kb_sections()
            how = ("baseline: raw history, every prior signal and the full playbook text, cut to the "
                   "prompt cap (no Meko search)")
        elif m is not None:
            meko = m
            # Search budget (Meko Cloud counts retrievals; ~273 per full run before Dec 2026): one
            # context_search per case at most, for playbooks, cached per run, sim day and query.
            # Signals come from this run's in-process signals (what the si-signals search returned, minus
            # other runs' leftovers). Fingerprints, drafts and promoted, are listed once per sim hour and
            # matched locally on infra: context_search never returns promoted memories, and its
            # similarity score rated the shared text template rather than the values (Nov 2026).
            mine = [s for s in (ctx.prior_signals if ctx else ()) if s.scored.user_id == case.user_id]
            signals = [_signal_evidence(s) for s in sorted(mine, key=lambda s: s.scored.ts)][-SIGNAL_LIMIT:]
            try:
                from agents.pipeline import infra_of, match_fingerprints

                login = next((e for e in reversed(events) if e.type == "login"), None)
                infra = infra_of(login) if login is not None else {}
                for fp, promoted in await listed_fingerprints(meko, state["run_id"], case.opened_at, cfg):
                    q = next((q for _, q in match_fingerprints([fp], infra)), 0.0)
                    if band(q) in ("high", "mid"):  # Low = one shared field: noise, not shown
                        patterns.append(Evidence(id=fp.pattern_id, kind="fingerprint", text=fp.text,
                                                 score=q, band=band(q), promoted=promoted))
                patterns = sorted(patterns, key=lambda p: -(p.score or 0.0))[:PATTERN_PLAYBOOK_LIMIT]
                query = playbook_query(signals, events, ca.query_top_features)
                key = (state["run_id"], case.opened_at.date().isoformat(), query)
                pack = playbook_search_pack()
                if key not in _PLAYBOOKS and search_m is not None:
                    # Knowledge-base route, not "auto": with auto, Meko's router rarely returned the
                    # playbook chunks (8 of 31 searches had hits in run e2e_6441c636), while the live smoke
                    # test finds them with force_source="knowledge". Still a context_search, so Meko's
                    # self-learning logs it (under the identity that searched).
                    res = await asyncio.wait_for(
                        search_m.context_search(query, [pack], force_source="knowledge",
                                                limit=ca.playbook_excerpts),
                        SEARCH_DEADLINE_S,
                    )
                    searches += 1
                    _PLAYBOOKS[key] = [
                        Evidence(id=h.id, kind="playbook", text=h.text, score=h.score)
                        for h in res.hits
                        if h.datapack == pack
                    ][: ca.playbook_excerpts]
                playbooks = list(_PLAYBOOKS.get(key, []))
            except (MekoError, TimeoutError) as exc:
                # `retrieval_failure` is read by bench.run (RetrievalFailures) for the seed record.
                log.warning("case %s: retrieval failed: %s", case.case_id, exc or type(exc).__name__,
                            extra={"retrieval_failure": {"case_id": case.case_id, "error": type(exc).__name__,
                                                         "detail": str(exc)[:200]}})
                error = True
            how = (f"{searches} context_search call(s) (si-playbooks; 0 = cached), this run's signals, "
                   "and the listed fingerprints matched on infra")
        else:
            how = "no Meko client: no retrieval"
        out = {
            "signals": signals,
            "pattern_matches": patterns,
            "playbook_excerpts": playbooks,
            "meko_searches": searches,
            "retrieval_error": error,
            "completed_steps": ["retrieve"],
        }
        best = max((p.score or 0.0 for p in patterns), default=0.0)
        await turn(
            "retrieve",
            state,
            out,
            f"Retrieved {len(signals)} signals, {len(patterns)} fingerprint matches (best {best:.2f}, "
            f"band {band(best)}), {len(playbooks)} playbook passages via {how}.",
            "Look for a known attacker fingerprint and the playbook rule that fits these signals.",
        )
        chaos("retrieve")
        return out

    async def decide(state: CaseState) -> dict[str, Any]:
        if state.get("decision") is not None:
            return {}  # restored from the trace: never call the LLM twice for one decision
        attempts = state.get("attempts", 0) + 1
        out: dict[str, Any] = {"attempts": attempts, "completed_steps": ["decide"]}
        if lm is None:  # Phase-1 stub path: validate whatever text was handed in
            out["decision"] = parse_decision(state.get("llm_raw"))
        else:
            case, mode = state["case"], state.get("mode", "meko")
            events = state.get("events", [])
            trigger = next((e for e in events if e.event_id == case.trigger_event_id), None)
            notes = ["retrieval failed: context is incomplete"] if state.get("retrieval_error") else []
            activity = None
            if mode == "meko" and meko_activity_summary_on():
                activity = activity_summary(
                    events, state.get("profile"), amount_avg_multiple=cfg.transaction.amount_avg_multiple,
                    test_amount_max=cfg.transaction.test_amount_max, hours=ca.gather_hours,
                )
            msgs, truncated = build_messages(
                case_id=case.case_id,
                user_id=case.user_id,
                profile=state.get("profile"),
                trigger=trigger,
                events=events,
                signals=state.get("signals", []),
                patterns=state.get("pattern_matches", []),
                playbooks=state.get("playbook_excerpts", []),
                mode=mode,
                budget=MEKO_PROMPT_BUDGET if mode == "meko" else baseline_prompt_budget(),
                notes=notes,
                recent_after=case.opened_at - timedelta(hours=ca.gather_hours),
                activity=activity,
            )
            out["truncated"] = truncated
            out["prompt_hash"] = hashlib.sha256(json.dumps(msgs, sort_keys=True).encode()).hexdigest()
            try:
                res = await lm.complete(
                    msgs,
                    purpose="case_analyst",
                    json_mode=True,
                    schema=CaseDecision,
                    run_id=state["run_id"],
                )
            except LLMError as exc:
                # LLMOutputError already includes the router's one repair retry; any LLM failure ends
                # the attempts here so `fallback` forces STEP_UP.
                log.warning("case %s: LLM failed (%s): %s", case.case_id, type(exc).__name__, exc)
                out.update(
                    decision=None, attempts=ca.json_retries + 1, llm_raw=None, llm_failure="unavailable"
                )
                if isinstance(exc, LLMOutputError):
                    out.update(llm_raw=str(exc)[:2000], llm_failure="invalid_output")
            else:
                out.update(
                    llm_raw=res.text,
                    decision=parse_decision(res.parsed if res.parsed is not None else res.text),
                    llm_model=res.model,
                    tokens_in=state.get("tokens_in", 0) + res.prompt_tokens,
                    tokens_out=state.get("tokens_out", 0) + res.completion_tokens,
                    llm_latency_ms=state.get("llm_latency_ms", 0) + res.latency_ms,
                )
                if out["decision"] is None:
                    out["llm_failure"] = "invalid_output"
                else:
                    guarded = enforce_block_policy(
                        out["decision"], state.get("pattern_matches", []), state.get("signals", [])
                    )
                    if guarded is not out["decision"]:
                        out.update(decision=guarded, block_downgraded=True)
        d = out.get("decision")
        await turn(
            "decide",
            state,
            out,
            f"Decision: {d.action} ({d.confidence:.2f}). {d.why_plain}"
            if d
            else f"Attempt {attempts}: no valid decision JSON.",
            "; ".join(d.steps_considered) if d else "Output failed the strict JSON contract.",
        )
        chaos("decide")
        return out

    def route(state: CaseState) -> Literal["record", "decide", "fallback"]:
        if state.get("decision") is not None:
            return "record"
        if state.get("attempts", 0) <= ca.json_retries:
            return "decide"
        return "fallback"

    async def fallback(state: CaseState) -> dict[str, Any]:
        out = {
            "decision": fallback_decision(state.get("llm_failure")),
            "llm_error": True,
            "completed_steps": ["fallback"],
        }
        await turn(
            "fallback",
            state,
            out,
            "Fallback: STEP_UP with llm_error (never ALLOW on failure).",
            "No valid decision after the retry; the policy default is STEP_UP.",
        )
        chaos("fallback")
        return out

    async def record(state: CaseState) -> dict[str, Any]:
        case, decision = state["case"], state.get("decision")
        assert decision is not None  # route/fallback guarantee a decision before record
        conv = state.get("conversation_id")
        patterns, signals = state.get("pattern_matches", []), state.get("signals", [])
        rec = DecisionRecord(
            case_id=case.case_id,
            run_id=state["run_id"],
            decision=decision,
            # Scoring needs the policy reason and the fingerprint behind a BLOCK (bench/run_e2e.py).
            # The promoted High-band ids are kept for every action, so a STEP_UP that had one shows up.
            block_reason=block_reason(patterns, signals) if decision.action == "BLOCK" else None,
            matched_pattern_ids=promoted_high_ids(patterns),
            llm_error=state.get("llm_error", False),
            decided_at=case.opened_at,  # simulated time: the case opens on the triggering event
            meko_conversation_id=conv,
            tokens_in=state.get("tokens_in", 0),
            tokens_out=state.get("tokens_out", 0),
            latency_ms=int((time.perf_counter() - ctx.t0) * 1000) if ctx else state.get("llm_latency_ms", 0),
        )
        if m is not None:
            try:
                if conv is not None and state.get("llm_model"):
                    await m.track_token_usage(
                        state["llm_model"] or "",
                        rec.tokens_in,
                        rec.tokens_out,
                        conversation_id=conv,  # the case conversation carries case_id / run_id
                        name="case_analyst LLM Response",
                    )
                if decision.action != "ALLOW":
                    ref = await m.artifact_put(
                        datapack("ops"),
                        f"case-{case.case_id}.json",
                        json.dumps(render_case_file(state, rec)),  # Meko artifacts carry no metadata
                    )
                    rec = rec.model_copy(update={"meko_artifact_hash": ref.hash})
            except MekoError as exc:
                log.warning("case %s: Meko record step failed: %s", case.case_id, exc)
        if ctx is not None and ctx.db is not None:
            _write_decision_row(ctx.db, rec)
        out = {"record": rec, "completed_steps": ["record"]}
        await turn(
            "record",
            state,
            out,
            f"Recorded {decision.action}"
            + (f"; case file {rec.meko_artifact_hash[:12]}" if rec.meko_artifact_hash else "")
            + ".",
            "Persist the decision, token usage and (for non-ALLOW) the case file.",
        )
        return out

    g = StateGraph(CaseState)
    g.add_node("gather", gather)
    g.add_node("retrieve", retrieve)
    g.add_node("decide", decide)
    g.add_node("fallback", fallback)
    g.add_node("record", record)
    g.add_edge(START, "gather")
    g.add_edge("gather", "retrieve")
    g.add_edge("retrieve", "decide")
    g.add_conditional_edges("decide", route, {"record": "record", "decide": "decide", "fallback": "fallback"})
    g.add_edge("fallback", "record")
    g.add_edge("record", END)
    return g.compile()


def _write_decision_row(db: Callable[[], Any], rec: DecisionRecord) -> None:
    """§5 decisions row (+ cases.status=decided). `db` is a sessionmaker; failures are logged only."""
    try:
        from api.db import Case as CaseRow
        from api.db import Decision

        with db() as s:
            s.merge(
                Decision(
                    decision_id=f"d_{rec.case_id}",
                    case_id=rec.case_id,
                    run_id=rec.run_id,
                    action=rec.decision.action,
                    confidence=rec.decision.confidence,
                    decided_at=rec.decided_at,
                    meko_conversation_id=rec.meko_conversation_id,
                    meko_artifact_hash=rec.meko_artifact_hash,
                    tokens_in=rec.tokens_in,
                    tokens_out=rec.tokens_out,
                    latency_ms=rec.latency_ms,
                    block_reason=rec.block_reason,
                    matched_pattern_ids=list(rec.matched_pattern_ids),
                )
            )
            if (row := s.get(CaseRow, rec.case_id)) is not None and row.status == "open":
                row.status = "decided"
            s.commit()
    except Exception as exc:  # noqa: BLE001 - a DB hiccup must not lose the decision
        log.warning("decisions row for %s not written: %s", rec.case_id, exc)


async def _run(ctx: _CaseCtx, state: CaseState) -> DecisionRecord:
    out = await build_case_analyst(ctx.cfg, ctx=ctx).ainvoke(state)
    rec: DecisionRecord = out["record"]
    ctx.record = rec
    return rec


async def decide_case(
    case: Case,
    *,
    mode: Mode,
    cfg: AgentsConfig,
    meko: MekoClient | None,
    llm: LLMClient,
    store: ProfileStore | None,
    run_id: str,
    prior_signals: Sequence[Signal] = (),
    db: Callable[[], Any] | None = None,
    kill_after: Step | None = None,
    trace_turns: bool = True,
    search_meko: MekoClient | None = None,
) -> DecisionRecord:
    """Decide one case (§7.5). `meko` is the LIBRARIAN identity client (None: no Meko, e.g. a pure
    baseline run). `prior_signals`: the account's signals this run (baseline prompt; Meko-mode
    fallback if si-signals returns nothing). `db`: sessionmaker for the decisions row.
    `kill_after` (or a one-shot `arm_chaos`) raises ChaosKill after that step; `resume_case` finishes.
    `trace_turns` off: no case conversation, so no per-step turns (4 conversation writes per case, which
    Meko caps per account) and no token tracking on it; resume then re-runs the graph from the start.
    `search_meko`: the client for the one playbook context_search per case (None: `meko`). Meko counts
    context_search per key for its lifetime, so the search can run on the field key when the librarian
    key's quota is spent; that key must be able to read si-playbooks."""
    if kill_after is None and _chaos:
        kill_after = _chaos.pop()
    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    ctx = _CaseCtx(case, mode, cfg, meko, llm, store, run_id, prior_signals, db, kill_after, loop=loop,
                   search_meko=search_meko)
    _CASES[case.case_id] = ctx
    if meko is not None:
        if not _default_meko or _default_meko[-1] is not meko:
            _default_meko[:] = [meko]
    if meko is not None and trace_turns:
        try:
            conv = await meko.conversation_create(
                datapack("ops"),
                f"Case {case.case_id}",
                metadata={
                    "case_id": case.case_id,
                    "run_id": run_id,
                    "user_id": case.user_id,
                    "mode": mode,
                    "agent": "case_analyst",
                    "case": case.model_dump(mode="json"),
                },
            )
            ctx.conversation_id = conv.conversation_id
        except MekoError as exc:
            log.warning("case %s: conversation_create failed: %s", case.case_id, exc)
    return await _run(
        ctx, {"case": case, "run_id": run_id, "mode": mode, "conversation_id": ctx.conversation_id}
    )


async def aresume_case(case_id: str) -> dict[str, Any] | None:
    """Finish a killed case from its Meko trace: restore completed steps, skip them, never repeat a
    completed LLM call. None if the case is unknown to this process."""
    ctx = _CASES.get(case_id)
    if ctx is None:
        return None
    if ctx.record is not None:
        return {
            "case_id": case_id,
            "resumed": False,
            "skipped_steps": [],
            "record": ctx.record.model_dump(mode="json"),
        }
    ctx.kill_after = None
    state: CaseState = {"case": ctx.case, "run_id": ctx.run_id, "mode": ctx.mode, "conversation_id": None}
    if ctx.meko is not None and ctx.conversation_id is not None:
        state = restore_state(await ctx.meko.conversation_get(ctx.conversation_id))
        state["case"], state["run_id"], state["mode"] = ctx.case, ctx.run_id, ctx.mode
    skipped = list(state.get("completed_steps", []))
    rec = await _run(ctx, state)
    return {
        "case_id": case_id,
        "resumed": True,
        "skipped_steps": skipped,
        "record": rec.model_dump(mode="json"),
    }


def resume_case(case_id: str) -> dict[str, Any] | None:
    """Sync form for `api.hooks.resume_case(case_id)`."""
    ctx = _CASES.get(case_id)
    if ctx is None:
        return None
    return run_sync(aresume_case(case_id), ctx.loop)
