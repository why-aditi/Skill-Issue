"""Per-run event pipeline: signal agents -> aggregator -> case opening -> Case Analyst (spec §3).

`pipeline(run_id, mode, bus, ...)` matches `api.hooks.pipeline(run_id, mode, bus) -> OnEvent | None`;
`build_pipeline_from_env` is what api/hooks.py calls (Postgres, both Meko identities, LLMRouter).

Per event (awaited by the replayer before the next one):
  1. each signal agent that accepts the event scores it; when base >= 0.2 (Meko mode) it runs the
     si-patterns pattern check (field identity, promoted list read once per sim hour, local match)
     and rescores with the hits (pattern boost);
  2. `scores` row + `event_scored`; final >= 0.4 -> si-signals memory (field identity) +
     `signal_written`; the signal joins the account's 24 h risk window;
  3. account risk >= 0.6 and no active case -> `cases` row + `case_opened` -> case_analyst.decide_case
     (librarian identity) -> `decision`;
  4. benchmark mode: a case whose account has ground-truth attack events is marked confirmed and fed
     to librarian.on_confirmed_case; drafts due for auto-approval are approved as event time passes.
`day_end` on the bus -> librarian.nightly_selflearn, finished before the next day's first event.

Baseline mode (§11): no Meko at all (no pattern check, no signal memories, no Librarian); the Case
Analyst gets the raw history instead. Ground truth (`event.truth`) is read here only for benchmark
confirmation; scorers and the analyst never see it.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from agents import case_analyst, librarian
from agents.aggregator import Aggregator, should_open_case
from agents.config import AgentsConfig, get_config
from agents.contracts import AccountRisk, Case, PatternHit, ScoredEvent, Signal
from agents.librarian import InMemoryLibrarianRepo, LibrarianRepo
from agents.ports import ProfileStore
from agents.scorers import ScoreContext, Scorer, device, login_sentinel, support_channel, transaction
from agents.store import InMemoryStore
from api.schemas import CaseSummary, DecisionEvent, ScoreOut, SignalWritten
from data.schema import Event
from llm.models import LLMClient
from meko import FakeMeko, MekoClient, MekoError
from meko.models import Identity, band, datapack
from sim.bus import EventBus, Message

INFRA_FIELDS = ("asn", "ip_prefix", "ua_family", "device_fp")
_INFRA_KV = re.compile(r"\b(asn|ip_prefix|ua_family|device_fp)=([^,|\n]+)")  # values may hold spaces
log = logging.getLogger(__name__)

SCORERS: tuple[Scorer, ...] = (login_sentinel, device, transaction, support_channel)
Mode = Literal["meko", "baseline"]
SessionFactory = Callable[[], Any]  # sqlalchemy sessionmaker (context-manager sessions)
HISTORY_HOURS = 48  # scorer history kept per user; covers every scorer window (max 24 h)
AUTO_APPROVE_EVERY = timedelta(minutes=10)  # benchmark auto-approve check cadence (event time)


def ip_prefix24(ip: str | None) -> str | None:
    try:
        addr = ipaddress.ip_address(ip or "")
    except ValueError:
        return None
    return str(ipaddress.ip_network(f"{addr}/24", strict=False)) if addr.version == 4 else None


def infra_of(event: Event) -> dict[str, object]:
    """Event infrastructure in the fingerprint's key names (asn, ip_prefix, ua_family, device_fp)."""
    vals = {"asn": event.asn, "ip_prefix": ip_prefix24(event.ip), "ua_family": event.ua_family,
            "device_fp": event.device_fp}
    return {k: v for k, v in vals.items() if v is not None}


def pattern_query(infra: dict[str, object]) -> str:
    """Same shape as the Librarian's fingerprint_query, so hybrid search matches key=value tokens."""
    return "ATTACKER FINGERPRINT infrastructure: " + " ".join(f"{k}={v}" for k, v in infra.items())


@dataclass(frozen=True)
class Fingerprint:
    pattern_id: str
    memory_id: str
    text: str
    infra: frozenset[tuple[str, str]]  # key=value pairs, incl. Librarian-recorded variants


def this_run_pattern_ids(run_id: str) -> set[str] | None:
    """Gate runs only (SI_FINGERPRINTS_THIS_RUN=1): ids of fingerprints this run drafted, from Postgres.
    Meko can't delete promoted memories over MCP (GH #314), so every earlier run's fingerprints are
    still listed and would block the next run's originals on day 1. None: no filter."""
    if not librarian.fingerprints_this_run():
        return None
    from sqlalchemy import select

    from api.db import Pattern, SessionLocal

    with SessionLocal() as s:
        return set(s.scalars(select(Pattern.pattern_id).where(Pattern.features["run_id"].astext == run_id)))


async def promoted_fingerprints(meko: Any, patterns_dp: str, run_id: str | None = None) -> list[Fingerprint]:
    """Every promoted fingerprint in si-patterns. Meko's context_search never returns promoted memories
    (live check, Nov 2026) but memory_get_all(promoted=True) lists them for every member. With `run_id`
    on a gate run, only the fingerprints that run drafted (see this_run_pattern_ids)."""
    rows: list[Any] = []
    page, pages = 1, 1
    while page <= pages:
        res = await meko.memory_get_all(patterns_dp, promoted=True, page=page, page_size=100)
        rows += res.memories
        pages, page = res.total_pages, page + 1
    fps = [fingerprint_of(m.memory_id, m.text, m.metadata) for m in rows]
    keep = this_run_pattern_ids(run_id) if run_id else None
    return fps if keep is None else [f for f in fps if f.pattern_id in keep]


def fingerprint_of(memory_id: str, text: str, metadata: dict[str, Any] | None = None) -> Fingerprint:
    """Parse a fingerprint memory (draft or promoted): id from metadata, else from the text."""
    fp = case_analyst._FP_ID.search(text)
    pid = str((metadata or {}).get("pattern_id") or (fp.group(1) if fp else memory_id))
    kv = frozenset((k, v.strip()) for k, v in _INFRA_KV.findall(text))
    return Fingerprint(pid, memory_id, text, kv)


def match_fingerprints(
    fps: Sequence[Fingerprint], infra: dict[str, object]
) -> list[tuple[Fingerprint, float]]:
    """(fingerprint, quality) for each one sharing any field; quality = matched fields / all 4 infra
    fields (4/4 or 3/4 High, 2/4 Mid, 1/4 Low), best first."""
    mine = {(k, str(v)) for k, v in infra.items()}
    if not mine:
        return []
    # Fixed denominator: an event carrying only 1-2 infra fields must not reach High on them alone
    # (High gates BLOCK); 3 of the 4 fields is the minimum for High.
    hits = [(f, round(len(mine & f.infra) / len(INFRA_FIELDS), 4)) for f in fps]
    return sorted((h for h in hits if h[1] > 0), key=lambda h: -h[1])


class Pipeline:
    """The per-run OnEvent coroutine (an instance is awaited with each Event)."""

    def __init__(
        self,
        run_id: str,
        mode: str,
        bus: EventBus,
        *,
        cfg: AgentsConfig | None = None,
        store: ProfileStore | None = None,
        meko: MekoClient | None = None,
        field_meko: MekoClient | None = None,
        librarian_meko: MekoClient | None = None,
        llm: LLMClient | None = None,
        db: SessionFactory | None = None,
        repo: LibrarianRepo | None = None,
        benchmark: bool = False,
        trace_turns: bool = True,
        playbook_writes: bool = True,
        playbook_search: str = "librarian",
    ) -> None:
        if playbook_search not in ("librarian", "field"):
            raise ValueError(f"playbook_search must be librarian or field, not {playbook_search!r}")
        if mode not in ("meko", "baseline"):
            raise ValueError(f"mode must be meko or baseline, not {mode!r}")
        self.run_id, self.bus = run_id, bus
        self.mode: Mode = "meko" if mode == "meko" else "baseline"
        self.cfg = cfg or get_config()
        self.store: ProfileStore = store if store is not None else InMemoryStore()
        meko_on = self.mode == "meko"
        field, lib = identities(meko, field_meko, librarian_meko) if meko_on else (None, None)
        self.field, self.lib = field, lib
        self.llm, self.db, self.benchmark = llm, db, benchmark
        self.trace_turns = trace_turns  # Case Analyst per-step Meko conversation turns (4 writes per case)
        self.playbook_writes = playbook_writes  # night shift uploads playbook gap fills to Meko
        # Which key runs the Case Analyst's playbook context_search (Meko counts it per key, lifetime).
        self.playbook_search = playbook_search
        self.repo: LibrarianRepo = repo if repo is not None else InMemoryLibrarianRepo()
        self.agg = Aggregator(self.cfg)
        self.history: dict[str, list[Event]] = {}
        self.risky_logins: dict[str, list[datetime]] = {}
        self.devices: dict[tuple[int, str], set[str]] = {}  # (day, device_fp) -> users
        self.attack_users: set[str] = set()  # ground truth, benchmark confirmation only
        self.matched: dict[str, set[str]] = {}  # user -> pattern ids over this run's scores
        self.pattern_cache: dict[int, list[Fingerprint]] = {}  # ponytail: current sim hour only
        self.n_cases = 0
        self.high_events: set[str] = set()  # events matching a promoted fingerprint at the High band
        self.actions: dict[str, str] = {}  # case_id -> decided action
        self.escalated: dict[str, datetime] = {}  # user -> last escalation (at most one per window)
        self.next_auto_approve: datetime | None = None
        self._queue: asyncio.Queue[Message] | None = None
        self._watcher: asyncio.Task[None] | None = None
        self._warm = self.lib is not None  # librarian client not used yet: warm it on the first event

    # ---- bus watcher: day_end -> nightly self-learning ---------------------------
    async def _watch(self, q: asyncio.Queue[Message]) -> None:
        while True:
            name, data = await q.get()
            try:
                if name == "day_end":
                    await self.nightly(int(data["day"]))
                if name == "run_end":
                    return
            finally:
                q.task_done()

    async def nightly(self, day: int) -> None:
        if self.lib is None or self.llm is None:
            return
        try:
            await librarian.nightly_selflearn(
                self.run_id, day, cfg=self.cfg, meko=self.lib, llm=self.llm, store=self.store,
                repo=self.repo, bus=self.bus,
                replay_sleep_s=0 if self.benchmark else None,  # bench runs on local Meko: no rate limit
                playbook_writes=self.playbook_writes,
            )
        except Exception:  # noqa: BLE001 - the night shift must not stop the replay
            log.exception("nightly_selflearn day %d failed", day)

    async def _sync_bus(self) -> None:
        """Start the watcher on first use; wait until it has handled everything published so far
        (so a day's self-learning finishes before the next day is scored)."""
        if self._queue is None:
            self._queue = self.bus.subscribe(replay=False)
            self._watcher = asyncio.create_task(self._watch(self._queue))
        if self._watcher is not None and not self._watcher.done():
            await self._queue.join()

    async def aclose(self) -> None:
        if self._watcher is not None:
            self._watcher.cancel()
            try:
                await self._watcher
            except asyncio.CancelledError:
                pass
        if self._queue is not None:
            self.bus.unsubscribe(self._queue)

    async def warm_librarian(self) -> None:
        """Open the librarian client's session, datapack ids and working conversation now. Cold, that is
        ~11-15 s on Meko Cloud (datapack_list ~8.5 s, conversation_create ~2.6 s, Dec 2026); its first use
        was the Case Analyst's fingerprint listing on case 1, inside the 8 s search deadline, so case 1
        lost retrieval in every benchmark seed. Same calls, moved out of the deadline."""
        assert self.lib is not None
        try:
            await self.lib.datapack_list()
            await self.lib.working_conversation()
        except MekoError as exc:  # not fatal: the first case retries them under its deadline
            log.warning("librarian warm-up failed: %s", exc)

    # ---- Meko: pattern check + signal memory --------------------------------------
    async def pattern_hits(self, event: Event) -> list[PatternHit]:
        """si-patterns check: the promoted list (read once per sim hour) matched on the event's infra."""
        if self.field is None:
            return []
        infra = infra_of(event)
        if not infra:
            return []
        bucket = int(event.ts.timestamp() // (3600 * self.cfg.pattern_cache.ttl_sim_hours))
        if bucket not in self.pattern_cache:
            try:
                fps = await promoted_fingerprints(self.field, datapack("patterns"), self.run_id)
                self.pattern_cache = {bucket: fps}
            except MekoError as exc:
                log.warning("pattern check failed for %s: %s", event.event_id, exc)
                return []  # not cached: retry next time
        return [
            PatternHit(pattern_id=f.pattern_id, meko_memory_id=f.memory_id, match_quality=q, band=band(q))
            for f, q in match_fingerprints(self.pattern_cache[bucket], infra)
        ]

    async def write_signal(self, sig: Signal) -> Signal:
        if self.field is None:
            return sig
        s = sig.scored
        try:
            mem = await self.field.memory_add(
                datapack("signals"),
                sig.memory_text(),
                metadata={"kind": "signal", "run_id": self.run_id, "event_id": s.event_id,
                          "user_id": s.user_id, "agent": s.agent, "day": s.day, "score": s.score.final},
                agent_id=s.agent,
            )
        except MekoError as exc:
            log.warning("signal memory for %s not written: %s", s.event_id, exc)
            return sig
        return sig.model_copy(update={"meko_memory_id": mem.memory_id})

    # ---- Postgres ---------------------------------------------------------------
    def _write(self, rows: Sequence[Any]) -> None:
        if self.db is None or not rows:
            return
        try:
            with self.db() as s:
                for r in rows:
                    s.merge(r)
                s.commit()
        except Exception as exc:  # noqa: BLE001 - a DB hiccup must not stop the replay
            log.warning("pipeline rows not written: %s", exc)

    def _set_case_status(self, case: Case) -> None:
        if self.db is None:
            return
        from api.db import Case as CaseRow

        try:
            with self.db() as s:
                if (row := s.get(CaseRow, case.case_id)) is not None:
                    row.status = case.status
                    s.commit()
        except Exception as exc:  # noqa: BLE001
            log.warning("case %s status not written: %s", case.case_id, exc)

    # ---- per event --------------------------------------------------------------
    def context(self, event: Event) -> ScoreContext:
        others = self.devices.get((event.day, event.device_fp or ""), set()) - {event.user_id}
        return ScoreContext(
            risky_logins=tuple(self.risky_logins.get(event.user_id, ())),
            device_other_users=len(others) if event.device_fp else 0,
        )

    async def score_event(self, event: Event, history: Sequence[Event]) -> list[Signal]:
        from api.db import ScoreRow

        profile = self.store.get_user_profile(event.user_id)
        ctx = self.context(event)
        rows, signals = [], []
        for mod in SCORERS:
            if not mod.accepts(event, profile):
                continue
            s = mod.score(event, profile, [], history, self.cfg, ctx)
            if self.field is not None and s.base >= self.cfg.thresholds.pattern_check_min_base:
                hits = await self.pattern_hits(event)
                if hits:
                    s = mod.score(event, profile, hits, history, self.cfg, ctx)
                    if any(h.band == "high" for h in hits):
                        self.high_events.add(event.event_id)
            scored = ScoredEvent(run_id=self.run_id, event_id=event.event_id, user_id=event.user_id,
                                 agent=mod.AGENT, ts=event.ts, day=event.day, score=s)
            out = ScoreOut(event_id=event.event_id, agent=mod.AGENT, base_score=s.base,
                           pattern_boost=s.boost, final_score=s.final, features=s.features,
                           matched_pattern_ids=s.matched_pattern_ids)
            rows.append(ScoreRow(run_id=self.run_id, **out.model_dump()))
            self.bus.publish("event_scored", out.model_dump(mode="json"))
            self.matched.setdefault(event.user_id, set()).update(s.matched_pattern_ids)
            if s.final < self.cfg.thresholds.signal_write:
                continue
            if mod.AGENT == "login_sentinel":  # "risky login" = login signal >= 0.4 (our definition)
                self.risky_logins.setdefault(event.user_id, []).append(event.ts)
            sig = await self.write_signal(Signal(scored=scored, summary="; ".join(s.reasons)))
            self.bus.publish("signal_written", SignalWritten(
                event_id=event.event_id, user_id=event.user_id, agent=mod.AGENT, final_score=s.final,
                meko_memory_id=sig.meko_memory_id).model_dump(mode="json"))
            signals.append(sig)
        self._write(rows)
        return signals

    def _remember(self, event: Event) -> None:
        cutoff = event.ts - timedelta(hours=HISTORY_HOURS)
        h = [e for e in self.history.get(event.user_id, []) if e.ts > cutoff]
        h.append(event)
        self.history[event.user_id] = h
        rl = self.risky_logins.get(event.user_id)
        if rl:
            self.risky_logins[event.user_id] = [t for t in rl if t > cutoff]
        if event.device_fp:
            self.devices.setdefault((event.day, event.device_fp), set()).add(event.user_id)
        if event.truth.is_attack:
            self.attack_users.add(event.user_id)

    async def open_case(self, event: Event, risk: float) -> Case:
        from api.db import Case as CaseRow

        self.n_cases += 1
        case = Case(case_id=f"c_{self.run_id}_{self.n_cases:03d}", run_id=self.run_id, user_id=event.user_id,
                    opened_at=event.ts, trigger_event_id=event.event_id, risk_at_open=risk)
        self.agg.set_case(case)
        self._write([CaseRow(**case.model_dump())])
        self.bus.publish("case_opened", CaseSummary(
            case_id=case.case_id, run_id=self.run_id, user_id=case.user_id, opened_at=case.opened_at,
            day=event.day, risk_at_open=risk, status="open", action=None,
            matched_pattern_ids=sorted(self.matched.get(case.user_id, set()))).model_dump(mode="json"))
        return case

    async def decide(self, case: Case) -> Case:
        if self.llm is None:
            log.warning("case %s left open: no LLM configured", case.case_id)
            return case
        try:
            rec = await case_analyst.decide_case(
                case, mode=self.mode, cfg=self.cfg, meko=self.lib, llm=self.llm, store=self.store,
                run_id=self.run_id, prior_signals=list(self.agg.signals.get(case.user_id, [])), db=self.db,
                trace_turns=self.trace_turns,
                search_meko=self.field if self.playbook_search == "field" else None,
            )
        except case_analyst.ChaosKill:  # chaos switch: the case stays open until POST /cases/{id}/resume
            log.warning("case %s killed mid-workflow (chaos switch); left open for resume", case.case_id)
            return case
        d = rec.decision
        self.bus.publish("decision", DecisionEvent(
            decision_id=f"d_{case.case_id}", case_id=case.case_id, user_id=case.user_id, action=d.action,
            confidence=d.confidence, decided_at=rec.decided_at, meko_conversation_id=rec.meko_conversation_id,
            meko_artifact_hash=rec.meko_artifact_hash, tokens_in=rec.tokens_in, tokens_out=rec.tokens_out,
            latency_ms=rec.latency_ms).model_dump(mode="json"))
        case = case.model_copy(update={"status": "decided"})
        self.actions[case.case_id] = d.action
        self.agg.set_case(case)
        return case

    async def confirm(self, case: Case, now: datetime) -> None:
        """Benchmark mode: ground truth confirms the takeover -> Librarian Trigger A."""
        case = case.model_copy(update={"status": "confirmed"})
        self.agg.set_case(case)
        self._set_case_status(case)
        if isinstance(self.repo, InMemoryLibrarianRepo):
            self.repo.cases[case.case_id] = case
        if self.lib is None or self.llm is None:
            return
        try:
            await librarian.on_confirmed_case(
                case, cfg=self.cfg, meko=self.lib, llm=self.llm, store=self.store, repo=self.repo,
                bus=self.bus, run_id=self.run_id, mode=self.mode, benchmark=True, confirmed_at=now,
            )
        except Exception:  # noqa: BLE001 - learning must not stop detection
            log.exception("on_confirmed_case %s failed", case.case_id)

    async def auto_approve(self, now: datetime) -> None:
        if not self.benchmark or self.lib is None:
            return
        if self.next_auto_approve is not None and now < self.next_auto_approve:
            return
        self.next_auto_approve = now + AUTO_APPROVE_EVERY
        try:
            await librarian.auto_approve_due(now, cfg=self.cfg, meko=self.lib, repo=self.repo, bus=self.bus)
        except Exception:  # noqa: BLE001
            log.exception("auto_approve_due failed")

    def escalate(self, event: Event, risk: AccountRisk) -> bool:
        """kb/step-up-policy.md "Escalation within one account": after a STEP_UP, an event on a promoted
        fingerprint at the High band opens a second case inside the 24 h window (once per window), so
        memory learned after the first case can still BLOCK before the takeover."""
        uid, prev = event.user_id, self.agg.cases.get(event.user_id)
        last = self.escalated.get(uid)
        if (prev is None or event.event_id not in self.high_events
                or (last is not None and event.ts < last + self.agg.window)
                or self.actions.get(prev.case_id) != "STEP_UP" or not should_open_case(risk, self.cfg)):
            return False
        self.escalated[uid] = event.ts
        return True

    async def __call__(self, event: Event) -> None:
        await self._sync_bus()
        if self._warm:
            self._warm = False
            await self.warm_librarian()
        await self.auto_approve(event.ts)
        if isinstance(self.store, InMemoryStore):
            self.store.add_event(event)  # the analyst's gather step reads it back
        history = list(self.history.get(event.user_id, []))
        signals = await self.score_event(event, history)
        self._remember(event)
        if not signals:
            return
        risk = None
        for sig in signals:
            risk = self.agg.add(sig)
        assert risk is not None
        if not (self.agg.should_open(risk) or self.escalate(event, risk)):
            return
        case = await self.decide(await self.open_case(event, risk.risk))
        if self.benchmark and case.user_id in self.attack_users:
            await self.confirm(case, event.ts)


def _sibling(c: MekoClient, identity: Identity) -> MekoClient:
    """The other Meko identity next to `c`: same backend for FakeMeko, same URL + env key otherwise."""
    if isinstance(c, FakeMeko):
        return FakeMeko(identity, c.backend, logger=c.logger, meter=c.meter, run_id=c.run_id)
    return MekoClient.from_env(identity, logger=c.logger, meter=c.meter, run_id=c.run_id)


def identities(
    meko: MekoClient | None, field: MekoClient | None = None, lib: MekoClient | None = None
) -> tuple[MekoClient | None, MekoClient | None]:
    """(field, librarian) clients. `meko` may be either identity (the bench passes the field one);
    the missing one is derived from it. Signal agents use field, Case Analyst + Librarian librarian."""
    if meko is not None:
        if meko.identity == "field":
            field = field or meko
        else:
            lib = lib or meko
    if field is None and lib is not None:
        field = _sibling(lib, "field")
    if lib is None and field is not None:
        lib = _sibling(field, "librarian")
    return field, lib


def pipeline(
    run_id: str,
    mode: str,
    bus: EventBus,
    *,
    cfg: AgentsConfig | None = None,
    meko: MekoClient | None = None,
    llm: LLMClient | None = None,
    store: ProfileStore | None = None,
    field_meko: MekoClient | None = None,
    librarian_meko: MekoClient | None = None,
    db: SessionFactory | None = None,
    repo: LibrarianRepo | None = None,
    benchmark: bool = False,
    trace_turns: bool = True,
    playbook_writes: bool = True,
    playbook_search: str = "librarian",
) -> Pipeline:
    """The per-event coroutine for this run. Every dependency is injected (all None = score only:
    no Meko, no DB, cases left undecided); `llm` is used as given, never rebuilt. `benchmark`: ground
    truth confirms cases for the Librarian (off: confirmation comes from the analyst button).
    `trace_turns` off: the Case Analyst writes no Meko conversation (no replay/resume trace; the Why
    view falls back to Postgres), which saves Meko's conversation-write quota on gate and bench runs.
    `playbook_writes` off: the night shift records playbook gaps but uploads no fills (gate runs).
    `playbook_search` "field": the Case Analyst's playbook search runs on the field key, not the
    librarian's (each key has its own lifetime context_search quota; the field account must be a member
    of si-playbooks). Its weak searches then land in the field key's log, which the night shift, reading
    the librarian's, does not see."""
    return Pipeline(run_id, mode, bus, cfg=cfg, store=store, meko=meko, field_meko=field_meko,
                    librarian_meko=librarian_meko, llm=llm, db=db, repo=repo, benchmark=benchmark,
                    trace_turns=trace_turns, playbook_writes=playbook_writes,
                    playbook_search=playbook_search)


def build_pipeline_from_env(
    run_id: str,
    mode: str,
    bus: EventBus,
    *,
    cfg: AgentsConfig | None = None,
    meko: MekoClient | None = None,
    llm: LLMClient | None = None,
    benchmark: bool | None = None,
    trace_turns: bool | None = None,
    playbook_writes: bool | None = None,
    playbook_search: str | None = None,
) -> Pipeline:
    """Production wiring (api/hooks.py, bench): Postgres via api.db.SessionLocal (profiles, events,
    scores/cases/decisions/patterns rows), both Meko identities (from `meko` or MEKO_URL + keys; none
    in baseline), `llm` or LLMRouter.from_env(). `benchmark` defaults to SI_BENCHMARK (on unless 0),
    `trace_turns` to SI_TRACE_TURNS and `playbook_writes` to SI_PLAYBOOK_WRITES (each on unless 0;
    bench.run_e2e turns both off). `playbook_search` defaults to SI_PLAYBOOK_SEARCH (librarian | field;
    librarian unless set)."""
    from agents.librarian import SqlLibrarianRepo
    from agents.store import SqlProfileStore
    from api.db import SessionLocal

    if mode == "meko" and meko is None:
        meko = MekoClient.from_env("librarian", run_id=run_id)
    if llm is None:
        from llm.router import LLMRouter

        llm = LLMRouter.from_env()
    if benchmark is None:
        benchmark = os.getenv("SI_BENCHMARK", "1").lower() not in ("0", "false", "no")
    if trace_turns is None:
        trace_turns = os.getenv("SI_TRACE_TURNS", "1").lower() not in ("0", "false", "no")
    if playbook_writes is None:
        playbook_writes = os.getenv("SI_PLAYBOOK_WRITES", "1").lower() not in ("0", "false", "no")
    if playbook_search is None:
        playbook_search = os.getenv("SI_PLAYBOOK_SEARCH", "librarian").lower()
    return pipeline(
        run_id, mode, bus, cfg=cfg, meko=meko if mode == "meko" else None, llm=llm,
        store=SqlProfileStore(SessionLocal), db=SessionLocal, repo=SqlLibrarianRepo(SessionLocal),
        benchmark=benchmark, trace_turns=trace_turns, playbook_writes=playbook_writes,
        playbook_search=playbook_search,
    )
