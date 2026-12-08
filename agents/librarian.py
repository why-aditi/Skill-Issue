"""Pattern Librarian (LLM, learns) - spec §7.6 and the §6 self-learning loop.

Trigger A (confirmed case, `on_confirmed_case`): memory_search si-patterns for a fingerprint with
overlapping infrastructure -> match: memory_update (add evidence, record infrastructure variants);
no match: LLM drafts a §6 fingerprint (large tier, temperature 0.2, json) -> memory_add as the
librarian identity (a private draft the field identity cannot see) -> patterns row (status draft)
-> `pattern_drafted`. `approve`: memory_promote -> promoted -> `pattern_promoted` (only once the
§7.6 guardrail `can_promote` holds; until then the row waits as "approved"). `reject`:
memory_delete_by_id -> rejected; later cases on the same infrastructure are not re-drafted.
Benchmark mode stamps `auto_approve_at` (confirmation + 2 h event time); `auto_approve_due` runs it.
Trigger B (end of simulated day): `nightly_selflearn`, implemented in agents/selflearn.py.

Postgres access goes through `LibrarianRepo` (SqlLibrarianRepo in production, InMemoryLibrarianRepo
in tests). The sync functions at the bottom match the api/hooks.py plug points.
"""

from __future__ import annotations

import asyncio
import importlib
import ipaddress
import logging
import os
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol

from agents.config import AgentsConfig, get_config
from agents.contracts import Case, FingerprintDraft, Infrastructure
from agents.ports import ProfileStore
from api.schemas import PatternOut, SelfLearnOut
from data.schema import Event, UserProfile
from llm.models import LLMClient, LLMError
from meko import MekoClient, MekoToolError, datapack
from meko.models import Document, Memory
from sim.bus import EventBus

log = logging.getLogger(__name__)

AGENT = "librarian"  # api.schemas.AgentName
KB_DIR = Path(__file__).resolve().parent.parent / "kb"
MATCH_KEYS = ("asn", "ip_prefix", "device_fp")  # "overlapping infrastructure"; ua_family alone is too common


def fingerprints_this_run() -> bool:
    """SI_FINGERPRINTS_THIS_RUN=1 (bench.run_e2e): a run sees only fingerprints it drafted itself, since
    Meko keeps earlier runs' promoted ones listed (agents.pipeline.this_run_pattern_ids)."""
    return os.getenv("SI_FINGERPRINTS_THIS_RUN", "0") == "1"


def can_promote(draft: FingerprintDraft, cfg: AgentsConfig) -> bool:
    """>= 2 confirmed victims, or 1 plus an attack-IP flag (prevents one FP poisoning every agent).
    Victims, not cases: the aggregator opens one case per account per 24 h, so a two-day attack on one
    account gave 2 cases. Drafts written before evidence_user_ids existed fall back to the case count."""
    lib = cfg.librarian
    n = len(set(draft.evidence_user_ids)) if draft.evidence_user_ids else len(draft.evidence_case_ids)
    return n >= lib.promote_min_cases or (draft.attack_ip_flag and n >= lib.promote_min_cases_with_attack_ip)


# ---- persistence ------------------------------------------------------------
class LibrarianRepo(Protocol):
    """The Postgres rows the Librarian reads and writes (cases, patterns, selflearning)."""

    def get_case(self, case_id: str) -> Case | None: ...
    def confirmed_case_ids(self, run_id: str) -> list[str]: ...
    def get_pattern(self, pattern_id: str) -> PatternOut | None: ...
    def patterns(self, status: str | None = None) -> list[PatternOut]: ...
    def save_pattern(self, p: PatternOut) -> None: ...
    def add_selflearn(self, run_id: str, row: SelfLearnOut) -> None: ...


class InMemoryLibrarianRepo:
    def __init__(self, cases: Iterable[Case] = ()) -> None:
        self.cases: dict[str, Case] = {c.case_id: c for c in cases}
        self.pattern_rows: dict[str, PatternOut] = {}
        self.selflearn_rows: list[tuple[str, SelfLearnOut]] = []

    def get_case(self, case_id: str) -> Case | None:
        return self.cases.get(case_id)

    def confirmed_case_ids(self, run_id: str) -> list[str]:
        return [c.case_id for c in self.cases.values() if c.run_id == run_id and c.status == "confirmed"]

    def get_pattern(self, pattern_id: str) -> PatternOut | None:
        return self.pattern_rows.get(pattern_id)

    def patterns(self, status: str | None = None) -> list[PatternOut]:
        return [p for p in self.pattern_rows.values() if status is None or p.status == status]

    def save_pattern(self, p: PatternOut) -> None:
        self.pattern_rows[p.pattern_id] = p

    def add_selflearn(self, run_id: str, row: SelfLearnOut) -> None:
        self.selflearn_rows.append((run_id, row))


class SqlLibrarianRepo:
    """Over api.db (one short session per call). `session_factory` defaults to api.db.SessionLocal."""

    def __init__(self, session_factory: Callable[[], Any] | None = None) -> None:
        from api import db

        self._db = db
        self._session = session_factory or db.SessionLocal

    def get_case(self, case_id: str) -> Case | None:
        with self._session() as s:
            r = s.get(self._db.Case, case_id)
            if r is None:
                return None
            return Case(
                case_id=r.case_id,
                run_id=r.run_id,
                user_id=r.user_id,
                opened_at=r.opened_at,
                trigger_event_id=r.trigger_event_id,
                risk_at_open=r.risk_at_open,
                status=r.status,
            )

    def confirmed_case_ids(self, run_id: str) -> list[str]:
        from sqlalchemy import select

        C = self._db.Case
        with self._session() as s:
            q = select(C.case_id).where(C.run_id == run_id, C.status == "confirmed").order_by(C.opened_at)
            return list(s.scalars(q))

    def _out(self, r: Any) -> PatternOut:
        return PatternOut(
            pattern_id=r.pattern_id,
            meko_memory_id=r.meko_memory_id,
            status=r.status,
            source_case_ids=list(r.source_case_ids or []),
            features=dict(r.features or {}),
            approved_by=r.approved_by,
            approved_at=r.approved_at,
        )

    def get_pattern(self, pattern_id: str) -> PatternOut | None:
        with self._session() as s:
            r = s.get(self._db.Pattern, pattern_id)
            return None if r is None else self._out(r)

    def patterns(self, status: str | None = None) -> list[PatternOut]:
        from sqlalchemy import select

        P = self._db.Pattern
        q = select(P).order_by(P.pattern_id)
        if status is not None:
            q = q.where(P.status == status)
        with self._session() as s:
            return [self._out(r) for r in s.scalars(q)]

    def save_pattern(self, p: PatternOut) -> None:
        with self._session() as s:
            s.merge(self._db.Pattern(**p.model_dump(exclude={"used_by_agents"})))
            s.commit()

    def add_selflearn(self, run_id: str, row: SelfLearnOut) -> None:
        with self._session() as s:
            s.add(self._db.SelfLearning(run_id=run_id, **row.model_dump()))
            s.commit()


# ---- case evidence -> infrastructure -------------------------------------------
def _prefix24(ip: str | None) -> str | None:
    try:
        addr = ipaddress.ip_address(ip or "")
    except ValueError:
        return None
    return str(ipaddress.ip_network(f"{addr}/24", strict=False)) if addr.version == 4 else None


def _unusual(e: Event, p: UserProfile) -> bool:
    return (
        (e.asn is not None and e.asn not in p.usual_asns)
        or (e.ua_family is not None and e.ua_family not in p.usual_ua_families)
        or (e.device_fp is not None and e.device_fp not in p.known_devices)
        or (e.country is not None and p.home_country is not None and e.country != p.home_country)
    )


def _mode(values: Iterable[Any]) -> Any:
    c = Counter(v for v in values if v is not None)
    return c.most_common(1)[0][0] if c else None


def case_infrastructure(
    events: Sequence[Event], profile: UserProfile | None
) -> tuple[Infrastructure, bool, list[Event]]:
    """(most common unusual infrastructure, any attack-IP flag, the unusual events)."""
    infra_events = [e for e in events if e.asn or e.ip or e.ua_family or e.device_fp]
    sus = [e for e in infra_events if profile is None or _unusual(e, profile)] or infra_events
    infra = Infrastructure(
        asn=_mode(e.asn for e in sus),
        ip_prefix=_mode(_prefix24(e.ip) for e in sus),
        ua_family=_mode(e.ua_family for e in sus),
        device_fp=_mode(e.device_fp for e in sus),
    )
    return infra, any(bool(e.payload.get("is_attack_ip")) for e in sus), sus


def fingerprint_query(infra: Infrastructure) -> str:
    kv = " ".join(f"{k}={v}" for k, v in infra.model_dump(exclude_none=True).items())
    return f"ATTACKER FINGERPRINT infrastructure: {kv}"


def _infra_values(d: FingerprintDraft, variants: dict[str, list[Any]], key: str) -> set[str]:
    vals = {str(v) for v in variants.get(key, [])}
    primary = getattr(d.infrastructure, key)
    return vals | ({str(primary)} if primary is not None else set())


def _overlaps(d: FingerprintDraft, variants: dict[str, list[Any]], infra: Infrastructure) -> bool:
    return any(
        getattr(infra, k) is not None and str(getattr(infra, k)) in _infra_values(d, variants, k)
        for k in MATCH_KEYS
    )


def _memory_text(d: FingerprintDraft, variants: dict[str, list[Any]]) -> str:
    extra = ", ".join(f"{k}={v}" for k, vs in variants.items() for v in vs)
    return d.memory_text() + (f"\nalso_seen: {extra}" if extra else "")


def _new_pattern_id(attack_type: str) -> str:
    abbr = "".join(w[0] for w in attack_type.split("_") if w)[:3] or "x"
    return f"fp_{abbr}_{uuid.uuid4().hex[:6]}"


def _draft_of(p: PatternOut) -> FingerprintDraft:
    return FingerprintDraft.model_validate(p.features["draft"])


def _publish(bus: EventBus | None, name: str, payload: PatternOut | SelfLearnOut) -> None:
    if bus is not None:
        bus.publish(name, payload.model_dump(mode="json"))


# ---- drafting -----------------------------------------------------------------
# The `response` line is policy, not something to learn per campaign: it must agree with the code-level
# BLOCK rule (case_analyst.block_reason) and kb/step-up-policy.md, and the analyst reads it in the
# fingerprint text. The old LLM-written / template line "STEP_UP on first success; BLOCK on payee add"
# steers returning attackers to STEP_UP, and an account gets one case per 24 h, so the payee add
# usually gets no case of its own.
RESPONSE = ("Once promoted: BLOCK at the first event from this infrastructure at the High band; "
            "STEP_UP at the Mid band. As a draft: supporting evidence for STEP_UP only.")

DRAFT_SYSTEM = (
    "You are the Pattern Librarian of a bank's fraud team. From one confirmed account-takeover case, "
    "write a reusable attacker fingerprint so signal agents can recognise the same attacker next time. "
    "Reply with one JSON object only."
)


def _event_line(e: Event, t0: datetime) -> str:
    mins = int((e.ts - t0).total_seconds() // 60)
    payload = ", ".join(f"{k}={v}" for k, v in e.payload.items() if not isinstance(v, dict | list))
    return f"+{mins}min {e.type} asn={e.asn} country={e.country} ua={e.ua_family} {payload}".rstrip()


def _draft_prompt(skeleton: FingerprintDraft, events: Sequence[Event]) -> list[dict[str, str]]:
    evs = sorted(events, key=lambda e: e.ts)[-40:]
    lines = "\n".join(_event_line(e, evs[0].ts) for e in evs) if evs else "(no events)"
    user = (
        "Fill in `type` (snake_case campaign type, e.g. credential_stuffing, sim_swap, fraud_ring, "
        "phishing) and `behaviour` (one line: the event sequence with counts and time windows) in "
        "this JSON object. Keep every other field exactly as given.\n"
        f"{skeleton.model_dump_json()}\n\nCase events, oldest first:\n{lines}"
    )
    return [{"role": "system", "content": DRAFT_SYSTEM}, {"role": "user", "content": user}]


async def _draft(
    skeleton: FingerprintDraft, events: Sequence[Event], llm: LLMClient, run_id: str
) -> FingerprintDraft:
    fixed = skeleton.model_dump(exclude={"type", "behaviour"})  # response stays RESPONSE
    try:
        res = await llm.complete(
            _draft_prompt(skeleton, events),
            purpose=AGENT,
            json_mode=True,
            model_tier="large",
            temperature=0.2,
            schema=FingerprintDraft,
            run_id=run_id,
        )
        d = FingerprintDraft.model_validate({**(res.parsed or {}), **fixed})
    except (LLMError, ValueError) as exc:  # pydantic ValidationError is a ValueError
        log.warning("fingerprint draft LLM failed (%s); using template draft", exc)
        kinds = " -> ".join(dict.fromkeys(e.type for e in sorted(events, key=lambda e: e.ts)))
        d = skeleton.model_copy(
            update={
                "type": "account_takeover",
                "behaviour": f"event sequence: {kinds or 'unknown'}",
                "response": RESPONSE,
            }
        )
    pid = _new_pattern_id(d.type)
    return d.model_copy(update={"pattern_id": pid})


# ---- Trigger A ----------------------------------------------------------------
async def on_confirmed_case(
    case: Case | str,
    *,
    cfg: AgentsConfig,
    meko: MekoClient,
    llm: LLMClient,
    store: ProfileStore,
    repo: LibrarianRepo,
    bus: EventBus | None = None,
    run_id: str | None = None,
    mode: Literal["meko", "baseline"] = "meko",
    benchmark: bool = False,
    confirmed_at: datetime | None = None,
) -> FingerprintDraft | None:
    """Returns the new or merged fingerprint, or None (baseline mode, unknown case, no infrastructure,
    or infrastructure the analyst already rejected). `benchmark` schedules the §7.6 auto-approve."""
    if mode == "baseline":
        return None
    if meko.identity != "librarian":
        raise ValueError("fingerprints are drafted by the librarian identity (owner of si-patterns)")
    c = repo.get_case(case) if isinstance(case, str) else case
    if c is None:
        log.warning("on_confirmed_case: unknown case %s", case)
        return None
    run_id = run_id or c.run_id
    until = confirmed_at or c.opened_at
    profile = store.get_user_profile(c.user_id)
    events = list(store.recent_events(c.user_id, cfg.case_analyst.gather_hours, until=until))
    infra, attack_ip, sus = case_infrastructure(events, profile)
    if not any(getattr(infra, k) is not None for k in MATCH_KEYS):
        log.info("on_confirmed_case %s: no infrastructure to fingerprint", c.case_id)
        return None
    auto_at = (until + timedelta(hours=cfg.librarian.auto_approve_delay_sim_hours)) if benchmark else None
    patterns = datapack("patterns")

    # 1. existing fingerprint with overlapping infrastructure (drafts included: librarian owns the pack)
    found = await meko.memory_search(patterns, fingerprint_query(infra), limit=10)
    for mem in found.memories:
        if mem.metadata.get("kind") != "fingerprint" or "draft" not in mem.metadata:
            continue
        # Meko keeps a memory's metadata as first written (memory_update replaces the text only), so the
        # current draft + variants come from the patterns row; the memory metadata is the fallback.
        prev = repo.get_pattern(str(mem.metadata.get("pattern_id", "")))
        if fingerprints_this_run() and (prev is None or prev.features.get("run_id") != run_id):
            # Another run's fingerprint: merging would keep its run_id, so this run, which only sees its
            # own fingerprints, would never see what it learned. Draft a new one instead.
            continue
        src = prev.features if prev is not None and "draft" in prev.features else mem.metadata
        old = FingerprintDraft.model_validate(src["draft"])
        variants: dict[str, list[Any]] = {k: list(v) for k, v in src.get("variants", {}).items()}
        if _overlaps(old, variants, infra):
            return await _merge(c, mem, old, variants, infra, attack_ip, auto_at, cfg, meko, repo, bus)

    # Never re-draft infrastructure the analyst rejected: a rejected fingerprint stays gone.
    for p in repo.patterns("rejected"):
        if "draft" in p.features and _overlaps(_draft_of(p), p.features.get("variants", {}), infra):
            log.info("on_confirmed_case %s: infrastructure matches rejected %s", c.case_id, p.pattern_id)
            return None

    # 2. new private draft
    skeleton = FingerprintDraft(
        pattern_id="fp_new",
        type="unknown",
        confirmed_cases=1,
        first_seen_day=min((e.day for e in sus), default=1),
        infrastructure=infra,
        behaviour="",
        response=RESPONSE,
        evidence_case_ids=[c.case_id],
        evidence_user_ids=[c.user_id],
        attack_ip_flag=attack_ip,
    )
    draft = await _draft(skeleton, sus, llm, run_id)
    text = _memory_text(draft, {})
    mem = await meko.memory_add(
        patterns,
        text,
        metadata={
            "kind": "fingerprint",
            "pattern_id": draft.pattern_id,
            "draft": draft.model_dump(mode="json"),
        },
        agent_id=AGENT,
    )
    features: dict[str, Any] = {"text": text, "draft": draft.model_dump(mode="json"), "run_id": run_id}
    if auto_at is not None:
        features["auto_approve_at"] = auto_at.isoformat()
    row = PatternOut(
        pattern_id=draft.pattern_id,
        meko_memory_id=mem.memory_id,
        status="draft",
        source_case_ids=[c.case_id],
        features=features,
        approved_by=None,
        approved_at=None,
    )
    repo.save_pattern(row)
    _publish(bus, "pattern_drafted", row)
    return draft


async def _merge(
    c: Case,
    mem: Memory,
    old: FingerprintDraft,
    variants: dict[str, list[Any]],
    infra: Infrastructure,
    attack_ip: bool,
    auto_at: datetime | None,
    cfg: AgentsConfig,
    meko: MekoClient,
    repo: LibrarianRepo,
    bus: EventBus | None,
) -> FingerprintDraft:
    if c.case_id in old.evidence_case_ids:
        return old  # idempotent (night shift re-runs confirmed cases)
    for k, v in infra.model_dump(exclude_none=True).items():
        if str(v) not in _infra_values(old, variants, k):
            variants.setdefault(k, []).append(v)
    evidence = [*old.evidence_case_ids, c.case_id]
    users = list(old.evidence_user_ids)
    if not users:  # draft written before evidence_user_ids: recover its victims from the case rows
        users = [x.user_id for cid in old.evidence_case_ids if (x := repo.get_case(cid)) is not None]
    users = list(dict.fromkeys([*users, c.user_id]))
    d = old.model_copy(
        update={
            "evidence_case_ids": evidence,
            "evidence_user_ids": users,
            "confirmed_cases": len(evidence),
            "attack_ip_flag": old.attack_ip_flag or attack_ip,
        }
    )
    text = _memory_text(d, variants)
    dump = d.model_dump(mode="json")
    await meko.memory_update(mem.memory_id, text)  # draft + variants persist on the patterns row below

    row = repo.get_pattern(d.pattern_id) or PatternOut(
        pattern_id=d.pattern_id,
        meko_memory_id=mem.memory_id,
        status="promoted" if mem.promoted else "draft",
        source_case_ids=[],
        features={},
        approved_by=None,
        approved_at=None,
    )
    features = {**row.features, "text": text, "draft": dump, "variants": variants}
    if auto_at is not None and "auto_approve_at" not in features:
        features["auto_approve_at"] = auto_at.isoformat()
    row = row.model_copy(update={"source_case_ids": evidence, "features": features})
    repo.save_pattern(row)
    if row.status == "draft":
        _publish(bus, "pattern_drafted", row)
    elif row.status == "approved" and can_promote(d, cfg):  # approved while short of evidence
        await approve(
            d.pattern_id,
            row.meko_memory_id,
            cfg=cfg,
            meko=meko,
            repo=repo,
            bus=bus,
            approved_by=row.approved_by or "analyst",
        )
    return d


# ---- approve / reject -----------------------------------------------------------
async def approve(
    pattern_id: str,
    meko_memory_id: str | None = None,
    *,
    cfg: AgentsConfig,
    meko: MekoClient,
    repo: LibrarianRepo,
    bus: EventBus | None = None,
    approved_by: str = "analyst",
    now: datetime | None = None,
) -> bool:
    """memory_promote -> status promoted -> `pattern_promoted`. Returns False when the guardrail
    blocks promotion: the row is then "approved" and promotes itself once enough evidence merges in."""
    row = repo.get_pattern(pattern_id)
    if row is None:
        raise KeyError(f"unknown pattern {pattern_id}")
    if row.status == "rejected":
        raise ValueError(f"pattern {pattern_id} was rejected")
    mem_id = meko_memory_id or row.meko_memory_id
    if mem_id is None:
        raise ValueError(f"pattern {pattern_id} has no Meko memory")
    stamp = {"approved_by": approved_by, "approved_at": now or datetime.now(UTC)}
    if not can_promote(_draft_of(row), cfg):
        log.info("approve %s: guardrail (needs more confirmed cases), held as approved", pattern_id)
        repo.save_pattern(row.model_copy(update={"status": "approved", **stamp}))
        return False
    await meko.memory_promote(mem_id)
    row = row.model_copy(update={"status": "promoted", "meko_memory_id": mem_id, **stamp})
    repo.save_pattern(row)
    _publish(bus, "pattern_promoted", row)
    return True


async def reject(
    pattern_id: str,
    meko_memory_id: str | None = None,
    *,
    meko: MekoClient,
    repo: LibrarianRepo,
    now: datetime | None = None,
) -> None:
    """memory_delete_by_id the fingerprint (field agents never see it) -> status rejected."""
    row = repo.get_pattern(pattern_id)
    mem_id = meko_memory_id or (row.meko_memory_id if row else None)
    if mem_id is not None:
        try:
            await meko.memory_delete_by_id(mem_id)
        except MekoToolError as exc:  # already deleted: reject is idempotent
            if "memory_is_promoted" in str(exc):  # Meko cannot delete promoted memories over MCP
                log.warning(
                    "reject %s: fingerprint %s is promoted and stays shared in Meko until removed in the "
                    "Cloud UI (Learnings tab): %s",
                    pattern_id,
                    mem_id,
                    exc,
                )
            else:
                log.info("reject %s: %s", pattern_id, exc)
    if row is not None:
        repo.save_pattern(
            row.model_copy(
                update={
                    "status": "rejected",
                    "approved_by": row.approved_by or "analyst",
                    "approved_at": row.approved_at or now or datetime.now(UTC),
                }
            )
        )


async def auto_approve_due(
    now: datetime,
    *,
    cfg: AgentsConfig,
    meko: MekoClient,
    repo: LibrarianRepo,
    bus: EventBus | None = None,
) -> list[str]:
    """Benchmark mode (§7.6 step 5): approve drafts whose `auto_approve_at` (event time) has passed and
    that meet the guardrail. Call with the current event time; returns the promoted pattern ids."""
    done: list[str] = []
    for p in repo.patterns("draft"):
        at = p.features.get("auto_approve_at")
        if at is None or datetime.fromisoformat(at) > now or not can_promote(_draft_of(p), cfg):
            continue
        if await approve(p.pattern_id, cfg=cfg, meko=meko, repo=repo, bus=bus, approved_by="auto", now=now):
            done.append(p.pattern_id)
    return done


# ---- playbooks (si-playbooks) ------------------------------------------------------
_playbooks: dict[str, str] = {}  # filename -> current content (kb/*.md plus night-shift gap fills)


def playbook_docs(kb_dir: Path = KB_DIR) -> dict[str, str]:
    """Process-wide playbook contents, loaded from kb/ once; gap fills are appended in place."""
    if not _playbooks:
        for f in sorted(kb_dir.glob("*.md")):
            if f.name.lower() != "readme.md":
                _playbooks[f.name] = f.read_text(encoding="utf-8")
    return _playbooks


async def upload_playbooks(
    meko: MekoClient, kb_dir: Path = KB_DIR, pack: str | None = None
) -> list[Document]:
    """Upload every playbook to `pack` (default si-playbooks). Identical bytes are de-duplicated by Meko,
    but a CHANGED file under the same name becomes a new document beside the old one: after editing kb/,
    reset the datapack (or delete the old documents) before uploading, or both versions are retrieved."""
    pack = pack or datapack("playbooks")
    return [
        await meko.knowledgebase_upload_document(pack, name, content)
        for name, content in playbook_docs(kb_dir).items()
    ]


# ---- Trigger B ------------------------------------------------------------------
async def nightly_selflearn(
    run_id: str,
    day: int,
    *,
    cfg: AgentsConfig,
    meko: MekoClient,
    llm: LLMClient,
    store: ProfileStore,
    repo: LibrarianRepo,
    bus: EventBus | None = None,
    replay_sleep_s: float | None = None,
    probes: Sequence[tuple[str, list[str]]] | None = None,
    playbook_writes: bool = True,
) -> list[SelfLearnOut]:
    """End-of-day night shift (§6 self-learning loop). See agents/selflearn.py."""
    from agents.selflearn import run_night_shift

    return await run_night_shift(
        run_id,
        day,
        cfg=cfg,
        meko=meko,
        llm=llm,
        store=store,
        repo=repo,
        bus=bus,
        replay_sleep_s=replay_sleep_s,
        probes=probes,
        playbook_writes=playbook_writes,
    )


# ---- sync wrappers for api/hooks.py -------------------------------------------------
def _deps() -> tuple[MekoClient, LibrarianRepo]:
    return MekoClient.from_env("librarian"), SqlLibrarianRepo()


def on_verdict(case_id: str, verdict: Literal["confirmed", "dismissed"]) -> None:
    """api.hooks.on_verdict: a confirmed case feeds Trigger A. Best effort (never fails the request)."""
    if verdict != "confirmed":
        return
    try:
        from llm.router import LLMRouter

        meko, repo = _deps()
        # agents.store (SqlProfileStore) is owned by another module; imported lazily by name.
        store: ProfileStore = importlib.import_module("agents.store").SqlProfileStore()
        asyncio.run(
            on_confirmed_case(
                case_id, cfg=get_config(), meko=meko, llm=LLMRouter.from_env(), store=store, repo=repo
            )
        )
    except Exception:
        log.exception("librarian on_verdict(%s) failed", case_id)


def promote_pattern(pattern_id: str, meko_memory_id: str | None) -> None:
    """api.hooks.promote_pattern (sync)."""
    try:
        meko, repo = _deps()
        asyncio.run(approve(pattern_id, meko_memory_id, cfg=get_config(), meko=meko, repo=repo))
    except Exception:
        log.exception("librarian promote_pattern(%s) failed", pattern_id)


def reject_pattern(pattern_id: str, meko_memory_id: str | None) -> None:
    """api.hooks.reject_pattern (sync)."""
    try:
        meko, repo = _deps()
        asyncio.run(reject(pattern_id, meko_memory_id, meko=meko, repo=repo))
    except Exception:
        log.exception("librarian reject_pattern(%s) failed", pattern_id)
