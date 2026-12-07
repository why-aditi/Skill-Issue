"""The Librarian's night shift (spec §6 self-learning loop, §7.6 Trigger B), run on `day_end`.

1. selflearning_status(last=1) on si-patterns and si-playbooks -> open `add_context` to-dos.
2. selflearning_shortfalls -> weak context_searches (best score < 0.50).
3. Classify each gap: missing fingerprint (draft from this run's confirmed cases via
   on_confirmed_case) or missing playbook knowledge (LLM writes a general section, appended to the
   closest kb doc and re-uploaded; campaign infrastructure is scrubbed out).
4. selflearning_verify(log_id) -> before/after -> `selflearning` row + `selflearn_result`.
5. ~10 replays/min per datapack: sleep between verifies (`replay_sleep_s`, 0 in tests).

Verdicts besides Meko's improved / unchanged / worse:
- no_fill: nothing to add (no confirmed case names the infrastructure, or the LLM wrote nothing new).
- skipped: a playbook gap with `playbook_writes` off (gate runs): no LLM call, nothing uploaded. Uploads
  would change dev-playbooks under the run being measured and pile up across runs.
- unverified: filled, but selflearning_verify could not replay it: the datapack hit Meko's cap on saved
  test prompts (LIMIT_REACHED, 50 per datapack). That datapack is then marked full for the process.
- unverifiable: a playbook gap on a full datapack: not filled, because nothing could check it. Fingerprint
  gaps still fill (they come from confirmed cases, like Trigger A) and are recorded as unverified.

Fallback when the selflearning_* tools are unavailable (MekoToolError, e.g. not on Cloud): the same
loop over probe queries, weak = context_search match_quality < 0.50, before/after = re-running it.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from agents.config import AgentsConfig
from agents.librarian import (
    AGENT,
    LibrarianRepo,
    case_infrastructure,
    fingerprint_query,
    on_confirmed_case,
    playbook_docs,
)
from agents.ports import ProfileStore
from api.schemas import SelfLearnOut
from llm.models import LLMClient, LLMError
from meko import MekoClient, MekoToolError, datapack
from sim.bus import EventBus

log = logging.getLogger(__name__)

GapKind = Literal["fingerprint", "playbook"]
INFRA_TOKENS = ("asn=", "ip_prefix=", "ip=", "ua_family=", "device_fp=")
_WORD = re.compile(r"[a-z0-9_]+")
# Campaign-specific infrastructure that must never reach a playbook.
_SCRUB = [
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?:/\d{1,2})?\b"), "[ip]"),
    (re.compile(r"\b(?:asn|ip_prefix|ip|device_fp|device)\s*[=:]\s*\S+", re.I), "[infrastructure]"),
    (re.compile(r"\bASN?\s?\d{3,}\b", re.I), "[asn]"),
    (re.compile(r"\bfp_[A-Za-z0-9_]+"), "[fingerprint]"),
]


# Datapacks whose saved-test-prompt cap was hit: verify fails there until the datapack is reset.
_VERIFY_FULL: set[str] = set()
LIMIT_REACHED = "LIMIT_REACHED"


def clear_verify_full() -> None:
    """Forget the full datapacks (after a datapack reset, and between tests)."""
    _VERIFY_FULL.clear()


@dataclass(frozen=True)
class Gap:
    query: str
    datapacks: list[str]
    best_score: float
    log_id: str | None = None


def classify_gap(query: str, datapacks: Sequence[str]) -> GapKind:
    """Fingerprint gap when the search cannot use playbooks, or names infrastructure on si-patterns."""
    patterns, playbooks = datapack("patterns"), datapack("playbooks")
    if playbooks not in datapacks:
        return "fingerprint"
    if patterns in datapacks and any(t in query.lower() for t in INFRA_TOKENS):
        return "fingerprint"
    return "playbook"


def scrub(text: str) -> str:
    for rx, repl in _SCRUB:
        text = rx.sub(repl, text)
    return text


def _words(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


# ---- fills ----------------------------------------------------------------------
async def _fill_fingerprint(
    query: str,
    run_id: str,
    *,
    cfg: AgentsConfig,
    meko: MekoClient,
    llm: LLMClient,
    store: ProfileStore,
    repo: LibrarianRepo,
    bus: EventBus | None,
) -> bool:
    """Draft (or merge) fingerprints from this run's confirmed cases whose infrastructure the query names."""
    q = query.lower()
    filled = False
    for case_id in repo.confirmed_case_ids(run_id):
        case = repo.get_case(case_id)
        if case is None:
            continue
        events = store.recent_events(case.user_id, cfg.case_analyst.gather_hours, until=case.opened_at)
        infra, _, _ = case_infrastructure(list(events), store.get_user_profile(case.user_id))
        named = [v for v in (infra.asn, infra.ip_prefix, infra.device_fp) if v is not None]
        if not any(str(v).lower() in q or str(v).split("/")[0].rsplit(".", 1)[0] in q for v in named):
            continue
        d = await on_confirmed_case(case, cfg=cfg, meko=meko, llm=llm, store=store, repo=repo, bus=bus)
        filled = filled or d is not None
    return filled


SECTION_SYSTEM = (
    "You maintain a bank's fraud playbooks. Write general, reusable guidance only: never include "
    "ASNs, IP addresses, IP ranges, device ids or fingerprint ids, because those belong to one campaign."
)


async def _fill_playbook(query: str, run_id: str, *, meko: MekoClient, llm: LLMClient) -> bool:
    """Append one self-contained section to the closest playbook and re-upload it."""
    docs = playbook_docs()
    if not docs:
        return False
    qw = _words(query)
    name = max(docs, key=lambda n: (len(qw & _words(docs[n])), n))
    user = (
        f"An analyst searched the playbooks for: {query!r} and found nothing useful.\n"
        "Write one short playbook section that answers it: a '## ' heading line, then 2-5 lines of "
        "'- ' bullets (signals, when to STEP_UP, when to BLOCK). No blank lines, no preamble."
    )
    try:
        res = await llm.complete(
            [{"role": "system", "content": SECTION_SYSTEM}, {"role": "user", "content": user}],
            purpose=AGENT,
            temperature=0.2,
            run_id=run_id,
        )
    except LLMError as exc:
        log.warning("playbook gap fill LLM failed: %s", exc)
        return False
    lines = [ln.rstrip() for ln in scrub(res.text).splitlines() if ln.strip()]
    if not lines:
        return False
    if not lines[0].startswith("#"):
        lines.insert(0, "## Additional guidance (self-learning)")
    section = "\n".join(lines)  # one block, so the section is retrieved as one passage
    if section in docs[name]:
        return False
    docs[name] = f"{docs[name].rstrip()}\n\n{section}\n"  # in process: dedup + the closest-file pick
    # Upload the new section alone, as its own small document. Meko keeps a changed file under the same
    # name as a NEW document beside the old one, so re-uploading the whole playbook added a full copy
    # per fill (dev-playbooks reached 174 chunks), and MCP can only delete by a search hit's id.
    stem = name.removesuffix(".md")
    digest = hashlib.sha256(section.encode()).hexdigest()[:10]
    await meko.knowledgebase_upload_document(
        datapack("playbooks"), f"{stem}--selflearn-{digest}.md", f"{section}\n"
    )
    return True


# ---- loop -------------------------------------------------------------------------
async def _shortfalls(meko: MekoClient, cfg: AgentsConfig) -> list[Gap]:
    """Weak searches from the add_context to-dos, one per distinct query. Raises MekoToolError when
    the selflearning tools are unavailable."""
    found: dict[str, tuple[float, dict[str, str]]] = {}  # query -> (best score, datapack -> log_id)
    for dp in (datapack("patterns"), datapack("playbooks")):
        status = await meko.selflearning_status(dp, last=1)
        if not any(t.kind == "add_context" for t in status.todos):
            continue
        weak = await meko.selflearning_shortfalls(dp, threshold=cfg.librarian.weak_search_max_score)
        for e in weak.entries:
            # Meko logs a search once per datapack: merge one query's datapacks back into one gap.
            best, ids = found.setdefault(e.query, (0.0, {}))
            found[e.query] = (max(best, e.best_score or 0.0), ids)
            ids.update(dict.fromkeys(e.datapacks, e.log_id))
    gaps = []
    for q, (best, ids) in found.items():
        packs = list(ids)
        # Verify on the datapack the fill lands in (the replay runs on one datapack).
        kind = classify_gap(q, packs)
        target = datapack("patterns") if kind == "fingerprint" else datapack("playbooks")
        gaps.append(Gap(q, packs, best, ids.get(target) or next(iter(ids.values()))))
    return gaps


def _default_probes(repo: LibrarianRepo, store: ProfileStore, run_id: str, cfg: AgentsConfig) -> list[Gap]:
    """Fallback probes: the pattern-check query for each confirmed case's infrastructure."""
    out: dict[str, Gap] = {}
    for case_id in repo.confirmed_case_ids(run_id):
        case = repo.get_case(case_id)
        if case is None:
            continue
        events = store.recent_events(case.user_id, cfg.case_analyst.gather_hours, until=case.opened_at)
        infra, _, _ = case_infrastructure(list(events), store.get_user_profile(case.user_id))
        q = fingerprint_query(infra)
        out.setdefault(q, Gap(q, [datapack("patterns")], 0.0))
    return list(out.values())


def _verdict(before: float, after: float | None) -> str:
    a = after or 0.0
    return "improved" if a > before else "worse" if a < before else "unchanged"


async def run_night_shift(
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
    """One row per gap. `probes` (query, datapacks) only feed the fallback path; by default it probes
    each confirmed case's fingerprint query. `playbook_writes` off: playbook gaps are recorded as
    `skipped` and nothing is uploaded (gate runs)."""
    sleep_s = 60.0 / cfg.librarian.selflearn_replays_per_min if replay_sleep_s is None else replay_sleep_s
    weak_max = cfg.librarian.weak_search_max_score
    try:
        gaps = await _shortfalls(meko, cfg)
        fallback = False
    except MekoToolError as exc:
        log.info("selflearning tools unavailable (%s): match-quality fallback", exc)
        gaps = (
            [Gap(q, list(d), 0.0) for q, d in probes] if probes else _default_probes(repo, store, run_id, cfg)
        )
        fallback = True

    results: list[SelfLearnOut] = []
    replays = 0
    for g in gaps:
        before = g.best_score
        if fallback:
            res = await meko.context_search(g.query, g.datapacks)
            before = res.match_quality or 0.0
            if before >= weak_max:
                continue
        kind = classify_gap(g.query, g.datapacks)
        target = datapack("patterns") if kind == "fingerprint" else datapack("playbooks")
        replayable = not fallback and g.log_id is not None
        after: float | None = None
        verdict = "no_fill"
        if kind == "playbook" and not playbook_writes:
            filled, verdict = False, "skipped"
        elif kind == "playbook" and replayable and target in _VERIFY_FULL:
            filled, verdict = False, "unverifiable"  # fail closed: no unchecked playbook text
        elif kind == "fingerprint":
            filled = await _fill_fingerprint(
                g.query, run_id, cfg=cfg, meko=meko, llm=llm, store=store, repo=repo, bus=bus
            )
        else:
            filled = await _fill_playbook(g.query, run_id, meko=meko, llm=llm)
        if filled and replayable and target in _VERIFY_FULL:
            verdict = "unverified"
        elif filled:
            if replays and sleep_s > 0:
                await asyncio.sleep(sleep_s)  # §6 step 5 replay rate limit
            replays += 1
            if not replayable:
                after = (await meko.context_search(g.query, g.datapacks)).match_quality
                verdict = _verdict(before, after)
            else:
                assert g.log_id is not None
                try:
                    v = await meko.selflearning_verify(g.log_id)
                except MekoToolError as exc:
                    if LIMIT_REACHED not in str(exc):
                        raise
                    _VERIFY_FULL.add(target)
                    log.warning(
                        "%s is out of saved test prompts: %s gap %r filled but unverified; until the "
                        "datapack is reset, its fills are unverified and playbook fills are skipped",
                        target, kind, g.query,
                    )
                    verdict = "unverified"
                else:
                    before = v.score_before if v.score_before is not None else before
                    after, verdict = v.score_after, v.verdict
        out = SelfLearnOut(
            day=day, query=g.query, gap_kind=kind, score_before=before, score_after=after, verdict=verdict
        )
        repo.add_selflearn(run_id, out)
        if bus is not None:
            bus.publish("selflearn_result", out.model_dump(mode="json"))
        results.append(out)
    return results
