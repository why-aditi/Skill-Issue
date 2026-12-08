"""Pattern Librarian Trigger A, approve/reject and the two-identity governance test (spec §6, §7.6)."""

from __future__ import annotations

from typing import Any

import pytest

from agents import librarian
from agents.config import get_config
from agents.contracts import FingerprintDraft, Infrastructure
from agents.librarian import (
    InMemoryLibrarianRepo,
    approve,
    auto_approve_due,
    fingerprint_query,
    on_confirmed_case,
    reject,
    upload_playbooks,
)
from api.schemas import SSE_PAYLOADS
from llm import FakeLLM, LLMUnavailableError
from meko import FakeMeko, datapack
from sim.bus import EventBus
from tests.test_librarian_fixtures import ATTACK, at, librarian_llm, scenario

CFG = get_config()
PAT = datapack("patterns")
FIELD_QUERY = "asn=64512 ip_prefix=185.22.14.0/24 ua_family=HeadlessChrome/Linux"


def setup(attack_ip: bool = False) -> dict[str, Any]:
    lib, field = FakeMeko.pair()
    store, cases = scenario(attack_ip)
    repo = InMemoryLibrarianRepo(cases.values())
    bus = EventBus()
    llm = librarian_llm()
    kw = {"cfg": CFG, "meko": lib, "llm": llm, "store": store, "repo": repo, "bus": bus}
    return {"lib": lib, "field": field, "cases": cases, "repo": repo, "bus": bus, "llm": llm, "kw": kw}


async def field_sees(field: FakeMeko, pattern_id: str) -> bool:
    res = await field.context_search(FIELD_QUERY, [PAT])
    return any(h.metadata.get("pattern_id") == pattern_id or pattern_id in h.text for h in res.hits)


def published(bus: EventBus, name: str) -> list[dict[str, Any]]:
    out = [d for n, d in bus.history if n == name]
    for d in out:
        SSE_PAYLOADS[name].model_validate(d)  # web contract
    return out


async def test_new_draft_is_private_and_queued() -> None:
    s = setup()
    d = await on_confirmed_case("c_001", **s["kw"])
    assert d is not None and d.pattern_id.startswith("fp_cs_")
    # Infrastructure comes from the case events, not the LLM.
    assert d.infrastructure == Infrastructure(
        asn=64512, ip_prefix="185.22.14.0/24", ua_family="HeadlessChrome/Linux", device_fp="d_bot1"
    )
    assert d.evidence_case_ids == ["c_001"] and d.type == "credential_stuffing"
    # The response line is policy, not the LLM's: its "BLOCK on payee add" reply is overridden.
    assert d.response == librarian.RESPONSE and "payee add" not in d.memory_text()
    call = s["llm"].calls[0]
    assert (call["model_tier"], call["temperature"], call["json_mode"]) == ("large", 0.2, True)
    assert "json" in " ".join(m["content"] for m in call["messages"]).lower()

    row = s["repo"].get_pattern(d.pattern_id)
    assert row.status == "draft" and row.source_case_ids == ["c_001"]
    assert row.features["text"].startswith(f"ATTACKER FINGERPRINT {d.pattern_id}")
    pack = s["lib"].backend.packs[PAT]
    mem = pack.memories[row.meko_memory_id]  # still in the private store, i.e. not promoted
    assert mem.owner == "librarian" and row.meko_memory_id not in pack.promoted
    assert [p["pattern_id"] for p in published(s["bus"], "pattern_drafted")] == [d.pattern_id]


async def test_overlapping_infrastructure_merges_instead_of_drafting() -> None:
    s = setup()
    d1 = await on_confirmed_case("c_001", **s["kw"])
    d2 = await on_confirmed_case("c_002", **s["kw"])
    assert d1 is not None and d2 is not None and d2.pattern_id == d1.pattern_id
    assert d2.evidence_case_ids == ["c_001", "c_002"] and d2.confirmed_cases == 2
    assert s["llm"].call_count == 1  # merge needs no LLM
    mems = s["lib"].backend.packs[PAT].memories
    assert len(mems) == 1 and "evidence: cases c_001, c_002" in next(iter(mems.values())).text
    # Same case again is a no-op; different infrastructure is a new draft.
    assert (await on_confirmed_case("c_002", **s["kw"])).evidence_case_ids == ["c_001", "c_002"]  # type: ignore[union-attr]
    d3 = await on_confirmed_case("c_003", **s["kw"])
    assert d3 is not None and d3.pattern_id != d1.pattern_id and len(mems) == 2


async def test_guardrail_holds_single_case_until_second_case_merges() -> None:
    s = setup()
    d = await on_confirmed_case("c_001", **s["kw"])
    assert d is not None
    assert not await approve(d.pattern_id, cfg=CFG, meko=s["lib"], repo=s["repo"], bus=s["bus"])
    assert s["repo"].get_pattern(d.pattern_id).status == "approved"
    assert not await field_sees(s["field"], d.pattern_id)
    await on_confirmed_case("c_002", **s["kw"])  # second confirmed case -> promotes itself
    assert s["repo"].get_pattern(d.pattern_id).status == "promoted"
    assert await field_sees(s["field"], d.pattern_id)
    assert [p["pattern_id"] for p in published(s["bus"], "pattern_promoted")] == [d.pattern_id]


async def test_two_cases_on_one_victim_do_not_promote() -> None:
    """The aggregator opens one case per account per 24 h, so a two-day attack on one account gives it 2
    cases. The guardrail counts victims: that is still one."""
    s = setup()
    c1 = s["cases"]["u_a"]
    s["repo"].cases["c_009"] = c1.model_copy(update={"case_id": "c_009", "opened_at": at(26)})
    d = await on_confirmed_case("c_001", **s["kw"])
    d2 = await on_confirmed_case("c_009", **s["kw"])
    assert d is not None and d2 is not None and d2.pattern_id == d.pattern_id
    assert d2.evidence_case_ids == ["c_001", "c_009"] and d2.evidence_user_ids == ["u_a"]
    assert not librarian.can_promote(d2, CFG)
    assert not await approve(d.pattern_id, cfg=CFG, meko=s["lib"], repo=s["repo"])
    assert not await field_sees(s["field"], d.pattern_id)
    d3 = await on_confirmed_case("c_002", **s["kw"])  # a second account -> promotes itself
    assert d3 is not None and d3.evidence_user_ids == ["u_a", "u_b"]
    assert s["repo"].get_pattern(d.pattern_id).status == "promoted"


async def test_draft_without_victims_recovers_them_from_cases_on_merge() -> None:
    s = setup()
    d = await on_confirmed_case("c_001", **s["kw"])
    assert d is not None
    row = s["repo"].get_pattern(d.pattern_id)
    old = {**row.features["draft"], "evidence_user_ids": []}  # written before the field existed
    s["repo"].save_pattern(row.model_copy(update={"features": {**row.features, "draft": old}}))
    assert librarian.can_promote(FingerprintDraft.model_validate(
        {**old, "evidence_case_ids": ["c_001", "c_009"]}), CFG)  # legacy: falls back to the case count
    d2 = await on_confirmed_case("c_002", **s["kw"])
    assert d2 is not None and d2.evidence_user_ids == ["u_a", "u_b"]


async def test_gate_run_drafts_anew_instead_of_merging_into_another_runs_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With SI_FINGERPRINTS_THIS_RUN=1 a run sees only fingerprints whose row names it. Merging into an
    earlier run's fingerprint keeps that run's id, so the run would never see what it learned."""
    s = setup()
    old = await on_confirmed_case("c_001", **s["kw"], run_id="r0")  # left over from an earlier run
    assert old is not None and s["repo"].get_pattern(old.pattern_id).features["run_id"] == "r0"
    monkeypatch.setenv("SI_FINGERPRINTS_THIS_RUN", "1")
    new = await on_confirmed_case("c_002", **s["kw"])  # run r1, same infrastructure
    assert new is not None and new.pattern_id != old.pattern_id
    assert new.evidence_case_ids == ["c_002"]
    assert s["repo"].get_pattern(new.pattern_id).features["run_id"] == "r1"
    assert s["repo"].get_pattern(old.pattern_id).source_case_ids == ["c_001"]  # left alone
    # Within one run it still merges.
    s["repo"].cases["c_009"] = s["cases"]["u_a"].model_copy(update={"case_id": "c_009", "opened_at": at(26)})
    again = await on_confirmed_case("c_009", **s["kw"])
    assert again is not None and again.pattern_id == new.pattern_id


async def test_one_case_plus_attack_ip_flag_can_promote() -> None:
    s = setup(attack_ip=True)
    d = await on_confirmed_case("c_001", **s["kw"])
    assert d is not None and d.attack_ip_flag
    assert await approve(d.pattern_id, cfg=CFG, meko=s["lib"], repo=s["repo"])


async def test_two_identities_draft_invisible_until_approve() -> None:
    s = setup()
    d = await on_confirmed_case("c_001", **s["kw"])
    await on_confirmed_case("c_002", **s["kw"])
    assert d is not None
    assert not await field_sees(s["field"], d.pattern_id)
    lib_hits = await s["lib"].context_search(FIELD_QUERY, [PAT])  # the owner does see its draft
    assert lib_hits.hits and lib_hits.hits[0].metadata["pattern_id"] == d.pattern_id
    assert await approve(d.pattern_id, cfg=CFG, meko=s["lib"], repo=s["repo"], bus=s["bus"])
    assert await field_sees(s["field"], d.pattern_id)
    row = s["repo"].get_pattern(d.pattern_id)
    assert row.status == "promoted" and row.approved_by == "analyst" and row.approved_at is not None


async def test_reject_leaves_draft_invisible_forever() -> None:
    s = setup()
    d = await on_confirmed_case("c_001", **s["kw"])
    assert d is not None
    mem_id = s["repo"].get_pattern(d.pattern_id).meko_memory_id
    await reject(d.pattern_id, mem_id, meko=s["lib"], repo=s["repo"])
    assert s["repo"].get_pattern(d.pattern_id).status == "rejected"
    assert mem_id not in s["lib"].backend.packs[PAT].memories
    # More confirmed cases on the same infrastructure do not resurrect it; approve is refused.
    assert await on_confirmed_case("c_002", **s["kw"]) is None
    with pytest.raises(ValueError):
        await approve(d.pattern_id, cfg=CFG, meko=s["lib"], repo=s["repo"])
    await reject(d.pattern_id, mem_id, meko=s["lib"], repo=s["repo"])  # idempotent
    other = await on_confirmed_case("c_003", **s["kw"])
    assert other is not None
    await approve(other.pattern_id, cfg=CFG, meko=s["lib"], repo=s["repo"])
    assert not await field_sees(s["field"], d.pattern_id)
    lib_res = await s["lib"].context_search(fingerprint_query(Infrastructure(asn=ATTACK["asn"])), [PAT])
    assert all(h.metadata.get("pattern_id") != d.pattern_id for h in lib_res.hits)


async def test_benchmark_auto_approve_after_two_sim_hours() -> None:
    s = setup()
    c1, c2 = s["cases"]["u_a"], s["cases"]["u_b"]
    d = await on_confirmed_case(c1, **s["kw"], benchmark=True, confirmed_at=c1.opened_at)
    await on_confirmed_case(c2, **s["kw"], benchmark=True, confirmed_at=c2.opened_at)
    assert d is not None
    assert await auto_approve_due(c1.opened_at, cfg=CFG, meko=s["lib"], repo=s["repo"]) == []
    due = c1.opened_at.replace(hour=c1.opened_at.hour + 2)
    assert await auto_approve_due(due, cfg=CFG, meko=s["lib"], repo=s["repo"], bus=s["bus"]) == [d.pattern_id]
    row = s["repo"].get_pattern(d.pattern_id)
    assert (
        row.status == "promoted" and row.approved_by == "auto" and await field_sees(s["field"], d.pattern_id)
    )


async def test_auto_approve_waits_for_guardrail() -> None:
    s = setup()
    c1 = s["cases"]["u_a"]
    await on_confirmed_case(c1, **s["kw"], benchmark=True, confirmed_at=c1.opened_at)
    assert await auto_approve_due(at(100), cfg=CFG, meko=s["lib"], repo=s["repo"]) == []


async def test_llm_failure_falls_back_to_template_draft() -> None:
    s = setup()

    def boom(messages: Any, purpose: str) -> str:
        raise LLMUnavailableError("all providers down")

    d = await on_confirmed_case("c_001", **{**s["kw"], "llm": FakeLLM(boom)})
    assert d is not None and d.type == "account_takeover" and d.infrastructure.asn == 64512
    assert d.response == librarian.RESPONSE


async def test_baseline_unknown_case_and_field_identity() -> None:
    s = setup()
    assert await on_confirmed_case("c_001", **s["kw"], mode="baseline") is None
    assert await on_confirmed_case("c_missing", **s["kw"]) is None
    with pytest.raises(ValueError):
        await on_confirmed_case("c_001", **{**s["kw"], "meko": s["field"]})


async def test_upload_playbooks_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(librarian, "_playbooks", {})
    lib = FakeMeko("librarian")
    first = await upload_playbooks(lib)
    await upload_playbooks(lib)
    names = sorted(d["filename"] for d in lib.backend.docs.values())
    assert names == sorted(x.filename for x in first) and len(names) == 4 and "README.md" not in names


def test_sync_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    s = setup()
    d = asyncio.run(on_confirmed_case("c_001", **s["kw"]))
    asyncio.run(on_confirmed_case("c_002", **s["kw"]))
    assert d is not None
    monkeypatch.setattr(librarian, "_deps", lambda: (s["lib"], s["repo"]))
    mem_id = s["repo"].get_pattern(d.pattern_id).meko_memory_id
    librarian.promote_pattern(d.pattern_id, mem_id)
    assert s["repo"].get_pattern(d.pattern_id).status == "promoted"
    librarian.reject_pattern(d.pattern_id, mem_id)
    assert s["repo"].get_pattern(d.pattern_id).status == "rejected"
    # Meko cannot delete a promoted memory over MCP (memory_is_promoted): it stays shared until it is
    # removed in the Cloud UI, so the field identity still sees it.
    assert asyncio.run(field_sees(s["field"], d.pattern_id))
    librarian.on_verdict("c_001", "dismissed")  # no-op
