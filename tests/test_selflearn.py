"""Librarian night shift (spec §6 self-learning loop): selflearning tools path and the fallback."""

from __future__ import annotations

from typing import Any

import pytest

from agents import librarian
from agents.config import get_config
from agents.librarian import (
    InMemoryLibrarianRepo,
    case_infrastructure,
    fingerprint_query,
    nightly_selflearn,
    upload_playbooks,
)
from agents.selflearn import classify_gap, scrub
from api.schemas import SelfLearnOut
from meko import FakeMeko, MekoToolError, datapack
from sim.bus import EventBus
from tests.test_librarian_fixtures import librarian_llm, scenario

CFG = get_config()
PAT, PLAY = datapack("patterns"), datapack("playbooks")
KB = librarian.KB_DIR
PLAYBOOK_Q = "zelle reversal chargeback courier"


@pytest.fixture(autouse=True)
def fresh_playbooks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(librarian, "_playbooks", {})


async def setup() -> dict[str, Any]:
    lib, field = FakeMeko.pair()
    await upload_playbooks(lib)
    store, cases = scenario()
    cases["u_c"] = cases["u_c"].model_copy(update={"status": "dismissed"})
    repo = InMemoryLibrarianRepo(cases.values())
    bus = EventBus()
    c = cases["u_a"]
    infra, _, _ = case_infrastructure(
        list(store.recent_events(c.user_id, 48, until=c.opened_at)), store.get_user_profile(c.user_id)
    )
    kw = {
        "cfg": CFG,
        "meko": lib,
        "llm": librarian_llm(PLAYBOOK_Q),
        "store": store,
        "repo": repo,
        "bus": bus,
        "replay_sleep_s": 0,
    }
    return {
        "lib": lib,
        "field": field,
        "repo": repo,
        "bus": bus,
        "fp_query": fingerprint_query(infra),
        "kw": kw,
    }


async def test_night_shift_fills_both_gap_kinds_and_reports_improved() -> None:
    s = await setup()
    lib = s["lib"]
    # The day's weak searches (the Case Analyst runs as the librarian identity).
    weak_fp = await lib.context_search(s["fp_query"], [PAT])
    weak_pb = await lib.context_search(PLAYBOOK_Q, [PAT, PLAY])
    assert (weak_fp.match_quality or 0) < 0.5 and (weak_pb.match_quality or 0) < 0.5

    out = await nightly_selflearn("r1", 1, **s["kw"])
    by_kind = {o.gap_kind: o for o in out}
    assert set(by_kind) == {"fingerprint", "playbook"} and len(out) == 2  # deduped across both packs
    for o in out:
        assert o.verdict == "improved" and o.score_after is not None and o.score_after > o.score_before
        assert o.day == 1

    # Fingerprint gap -> a private draft from the confirmed cases (merged across u_a and u_b).
    drafts = s["repo"].patterns("draft")
    assert len(drafts) == 1 and drafts[0].source_case_ids == ["c_001", "c_002"]
    # Playbook gap -> the new section uploaded alone as its own document (4 playbooks + 1 section), not
    # a full copy of the playbook: Meko keeps a changed file beside the old one, so copies piled up.
    docs = [d for d in lib.backend.docs.values() if any(PLAYBOOK_Q in ch for ch in d["chunks"])]
    assert len(docs) == 1 and len(lib.backend.docs) == 5
    assert "--selflearn-" in docs[0]["filename"]
    text = "\n".join(docs[0]["chunks"])
    playbook_titles = [ln for f in KB.glob("*.md") for ln in f.read_text().splitlines()[:1]]
    assert text.lstrip().startswith("## ") and not any(t in text for t in playbook_titles)  # no body
    for leak in ("64512", "185.22.14", "fp_cs_abc123"):
        assert leak not in text

    assert [r for _, r in s["repo"].selflearn_rows] == out
    streamed = [SelfLearnOut.model_validate(d) for n, d in s["bus"].history if n == "selflearn_result"]
    assert streamed == out


async def test_no_todos_means_nothing_to_do() -> None:
    s = await setup()
    assert await nightly_selflearn("r1", 1, **s["kw"]) == []


async def test_unfillable_gap_is_reported_without_replay() -> None:
    s = await setup()
    # >= 4 words: Meko files shorter searches under clarify_prompts (vague_prompt), not add_context.
    q = "ATTACKER FINGERPRINT infrastructure: asn=99999 ip_prefix=9.9.9.0/24"
    await s["lib"].context_search(q, [PAT])
    out = await nightly_selflearn("r1", 2, **s["kw"])
    assert [(o.gap_kind, o.verdict, o.score_after) for o in out] == [("fingerprint", "no_fill", None)]


async def _weak_searches(s: dict[str, Any]) -> None:
    await s["lib"].context_search(s["fp_query"], [PAT])
    await s["lib"].context_search(PLAYBOOK_Q, [PAT, PLAY])


def _selflearn_docs(lib: FakeMeko) -> list[str]:
    return [d["filename"] for d in lib.backend.docs.values() if "--selflearn-" in d["filename"]]


async def test_playbook_writes_off_records_the_gap_and_uploads_nothing() -> None:
    s = await setup()
    await _weak_searches(s)
    out = await nightly_selflearn("r1", 1, **s["kw"], playbook_writes=False)
    by_kind = {o.gap_kind: o for o in out}
    assert by_kind["playbook"].verdict == "skipped" and by_kind["playbook"].score_after is None
    assert by_kind["fingerprint"].verdict == "improved"  # fingerprint fills still run
    assert _selflearn_docs(s["lib"]) == []
    # No section was drafted: the only LLM calls are the fingerprint drafts.
    assert all("Pattern Librarian" in c["messages"][0]["content"] for c in s["kw"]["llm"].calls)


async def test_test_prompt_limit_marks_fill_unverified_and_stops_playbook_fills() -> None:
    s = await setup()
    s["lib"].backend.test_prompt_limit = 0  # every datapack is already full
    await _weak_searches(s)
    out = await nightly_selflearn("r1", 1, **s["kw"])
    by_kind = {o.gap_kind: o for o in out}
    # The first fill on each datapack goes in before Meko says it is full: recorded as unverified.
    assert by_kind["playbook"].verdict == "unverified" and by_kind["playbook"].score_after is None
    assert by_kind["fingerprint"].verdict == "unverified"
    assert len(_selflearn_docs(s["lib"])) == 1

    # Next night: a new playbook gap on the full datapack is not filled at all (fail closed).
    q2 = "mule account payroll redirect onboarding"
    await s["lib"].context_search(q2, [PAT, PLAY])
    s["kw"]["llm"] = librarian_llm(q2)
    out2 = await nightly_selflearn("r1", 2, **s["kw"])
    assert [o.verdict for o in out2 if o.query == q2] == ["unverifiable"]
    assert len(_selflearn_docs(s["lib"])) == 1


async def test_fallback_when_selflearning_tools_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    s = await setup()

    async def unavailable(*a: Any, **k: Any) -> Any:
        raise MekoToolError("unknown tool: selflearning_status")

    monkeypatch.setattr(s["lib"], "selflearning_status", unavailable)
    out = await nightly_selflearn("r1", 3, **s["kw"])
    assert len(out) == 1  # c_001 and c_002 share infrastructure -> one probe
    o = out[0]
    assert (o.query, o.gap_kind, o.verdict) == (s["fp_query"], "fingerprint", "improved")
    assert o.score_before == 0.0 and o.score_after is not None and o.score_after >= 0.5
    # Second night: the probe is no longer weak, so nothing is redone.
    assert await nightly_selflearn("r1", 4, **s["kw"]) == []


async def test_fallback_with_explicit_playbook_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    s = await setup()

    async def unavailable(*a: Any, **k: Any) -> Any:
        raise MekoToolError("not on free Cloud")

    monkeypatch.setattr(s["lib"], "selflearning_status", unavailable)
    out = await nightly_selflearn("r1", 1, **s["kw"], probes=[(PLAYBOOK_Q, [PAT, PLAY])])
    assert [(o.gap_kind, o.verdict) for o in out] == [("playbook", "improved")]


def test_classify_gap_and_scrub() -> None:
    assert classify_gap("asn=64512 ua_family=x", [PAT]) == "fingerprint"
    assert classify_gap("asn=64512 headless", [PAT, PLAY]) == "fingerprint"
    assert classify_gap("what to do on sim swap", [PAT, PLAY]) == "playbook"
    assert classify_gap("what to do on sim swap", [PAT]) == "fingerprint"
    cleaned = scrub("from AS64512 asn=64512 at 185.22.14.0/24 (fp_cs02) device_fp=d_bot1")
    for leak in ("64512", "185.22", "fp_cs02", "d_bot1"):
        assert leak not in cleaned
