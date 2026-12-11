"""Case Analyst (spec §7.5) over FakeMeko + FakeLLM: decide path, fallback, artifacts, resume, baseline."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from agents import case_analyst
from agents.case_analyst import ChaosKill, aresume_case, decide_case, resume_case
from agents.config import load_config
from agents.contracts import Case, CaseDecision, Score, ScoredEvent, Signal
from agents.prompts import est_tokens
from data.schema import Event, UserProfile
from llm import FakeLLM, LLMUnavailableError
from meko import FakeMeko, MemoryCallLog, datapack
from meko.formats import fingerprint_text, signal_text

CFG = load_config()
T0 = datetime(2026, 1, 3, 2, 0, tzinfo=UTC)
UID = "u_4821"
BLOCK = {
    "action": "BLOCK",
    "confidence": 0.9,
    "why_plain": "Blocked: same attacker as confirmed takeovers on Day 1.",
    "evidence_ids": ["fp_cs02"],
    "steps_considered": ["checked fingerprint match", "checked money movement"],
    "what_would_change_my_mind": "The user passes step-up from their usual phone.",
}
ALLOW = {**BLOCK, "action": "ALLOW", "confidence": 0.7, "why_plain": "Allowed: travel.", "evidence_ids": []}


class Store:
    def __init__(self, events: Sequence[Event]) -> None:
        self.events = list(events)
        self.hours: list[int] = []

    def get_user_profile(self, user_id: str) -> UserProfile | None:
        return UserProfile(user_id=user_id, home_country="NO", usual_asns=[2119], avg_txn_amount=80.0)

    def recent_events(self, user_id: str, hours: int, *, until: datetime) -> Sequence[Event]:
        self.hours.append(hours)
        lo = until - timedelta(hours=hours)
        return [e for e in self.events if e.user_id == user_id and lo <= e.ts <= until]


def ev(i: int, hours_before: float, type_: str = "login") -> Event:
    return Event(
        event_id=f"ev_{i}",
        ts=T0 - timedelta(hours=hours_before),
        day=3,
        type=type_,  # type: ignore[arg-type]
        user_id=UID,
        ip="185.22.14.7",
        asn=64512,
        country="RO",
        ua_family="HeadlessChrome/Linux",
    )


EVENTS = [ev(1, 100), ev(2, 1), ev(3, 0)]
CASE = Case(
    case_id="c_001", run_id="r1", user_id=UID, opened_at=T0, trigger_event_id="ev_3", risk_at_open=0.8
)


async def seeded() -> tuple[FakeMeko, MemoryCallLog]:
    logger = MemoryCallLog()
    lib, field = FakeMeko.pair(logger=logger)
    await field.memory_add(
        datapack("signals"),
        signal_text(
            UID, "login_sentinel", 3, 0.72, {"new_asn": 64512, "ua": "HeadlessChrome/Linux"}, "6 failed"
        ),
    )
    await field.memory_add(datapack("signals"), signal_text("u_9", "device", 3, 0.5, {"x": 1}, "other user"))
    fp = await lib.memory_add(
        datapack("patterns"),
        fingerprint_text(
            "fp_cs02",
            "credential_stuffing",
            1,
            {"asn": 64512, "ip_prefix": "185.22.14.0/24", "ua_family": "HeadlessChrome/Linux"},
            "failed logins then success",
            "BLOCK on payee add",
            ["c_011", "c_014"],
        ),
    )
    await lib.memory_promote(fp.memory_id)
    await lib.knowledgebase_upload_document(
        datapack("playbooks"),
        "step-up-policy.md",
        "## When BLOCK is justified\nA promoted attacker fingerprint matching a new asn and ua.",
    )
    logger.records.clear()
    return lib, logger


def tools(logger: MemoryCallLog) -> list[str]:
    return [r.tool for r in logger.records]


def _signal(user: str, event_id: str, final: float, features: dict[str, Any]) -> Signal:
    score = Score(base=final, boost=0.0, final=final, features=features)
    scored = ScoredEvent(run_id="r1", event_id=event_id, user_id=user, agent="login_sentinel",
                         ts=EVENTS[1].ts, day=3, score=score)
    return Signal(scored=scored, summary="6 failed", meko_memory_id=f"mem_{event_id}")


# This run's signals, as the pipeline passes them (Meko mode no longer searches si-signals).
PRIOR = [
    _signal(UID, "ev_2", 0.72, {"new_asn": 64512, "ua": "HeadlessChrome/Linux"}),
    _signal("u_9", "ev_9", 0.5, {"x": 1}),  # another account: must not reach this case
]


async def run(llm: FakeLLM, meko: FakeMeko | None, mode: str = "meko", **kw: Any) -> Any:
    kw.setdefault("prior_signals", PRIOR)
    return await decide_case(
        CASE,
        mode=mode,  # type: ignore[arg-type]
        cfg=CFG,
        meko=meko,
        llm=llm,
        store=Store(EVENTS),
        run_id="r1",
        **kw,
    )


async def test_valid_decision_path() -> None:
    meko, logger = await seeded()
    llm = FakeLLM([BLOCK])
    rec = await run(llm, meko)
    assert rec.decision.action == "BLOCK" and not rec.llm_error
    # recorded for scoring: the policy rule that allowed the BLOCK and the fingerprint behind it
    assert rec.block_reason == case_analyst.FINGERPRINT_REASON and rec.matched_pattern_ids == ["fp_cs02"]
    assert llm.call_count == 1
    call = llm.calls[0]
    assert call["json_mode"] and call["purpose"] == "case_analyst"
    prompt = "\n".join(m["content"] for m in call["messages"])
    assert "json" in prompt and est_tokens(call["messages"]) <= 6000
    assert "fp_cs02" in prompt and "status=promoted" in prompt and "u_9" not in prompt
    assert tools(logger).count("context_search") == 1  # playbooks only
    assert tools(logger).count("memory_get_all") == 2  # promoted list + drafts
    assert "mem_ev_2" in prompt  # the account's signal from this run
    # the seeded fingerprint says "BLOCK on payee add"; that legacy response line is not shown
    assert "payee add" not in prompt
    assert "track_token_usage" in tools(logger)
    conv = await meko.conversation_get(rec.meko_conversation_id)
    steps = [m.metadata["step"] for m in conv.messages]
    assert steps == ["gather", "retrieve", "decide", "record"]
    assert all(m.plan and m.reasoning for m in conv.messages)
    assert conv.messages[-1].metadata["completed_steps"] == steps
    assert rec.tokens_in > 0 and rec.meko_artifact_hash
    art = await meko.artifact_get(rec.meko_artifact_hash)
    body = json.loads(art.content)
    assert body["decision"]["decision"]["action"] == "BLOCK" and body["markdown"].startswith("# Case c_001")


async def test_bad_json_falls_back_to_step_up() -> None:
    meko, logger = await seeded()
    llm = FakeLLM(["this is not json"])
    rec = await run(llm, meko)
    assert rec.decision.action == "STEP_UP" and rec.llm_error
    assert llm.call_count == 1  # the router's repair retry is the one retry; no extra graph attempt
    assert rec.meko_artifact_hash  # STEP_UP is non-ALLOW -> case file written


async def test_schema_violation_and_llm_down_never_allow() -> None:
    meko, _ = await seeded()
    rec = await run(FakeLLM([{"action": "ALLOW"}]), meko)  # missing keys -> invalid
    assert rec.decision.action == "STEP_UP" and rec.llm_error

    def down(messages: Any, purpose: str) -> Any:
        raise LLMUnavailableError("all providers down")

    rec = await run(FakeLLM(down), meko)
    assert rec.decision.action == "STEP_UP" and rec.llm_error


async def test_artifact_only_for_non_allow() -> None:
    meko, logger = await seeded()
    rec = await run(FakeLLM([ALLOW]), meko)
    assert rec.decision.action == "ALLOW" and rec.meko_artifact_hash is None
    assert "artifact_put" not in tools(logger)


@pytest.mark.parametrize("kill_after", ["decide", "retrieve"])
async def test_resume_does_not_repeat_llm_call(kill_after: str) -> None:
    meko, logger = await seeded()
    llm = FakeLLM([BLOCK])
    with pytest.raises(ChaosKill):
        await run(llm, meko, kill_after=kill_after)
    searches_before = tools(logger).count("context_search")
    out = await aresume_case("c_001")
    assert out is not None and out["resumed"]
    assert out["record"]["decision"]["action"] == "BLOCK"
    assert llm.call_count == 1
    assert tools(logger).count("context_search") == searches_before  # retrieve not redone
    assert "gather" in out["skipped_steps"] and kill_after in out["skipped_steps"]
    conv = await meko.conversation_get(out["record"]["meko_conversation_id"])
    assert [m.metadata["step"] for m in conv.messages] == ["gather", "retrieve", "decide", "record"]
    again = await aresume_case("c_001")
    assert again is not None and not again["resumed"] and llm.call_count == 1


def test_sync_resume_hook_and_chaos_switch() -> None:
    async def setup() -> FakeLLM:
        meko, _ = await seeded()
        llm = FakeLLM([BLOCK])
        case_analyst.arm_chaos("decide")
        with pytest.raises(ChaosKill):
            await run(llm, meko)
        return llm

    llm = asyncio.run(setup())
    out = resume_case("c_001")
    assert out is not None and out["record"]["decision"]["action"] == "BLOCK" and llm.call_count == 1
    assert resume_case("nope") is None


async def test_baseline_mode_makes_no_context_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SI_BASELINE_PROMPT_TOKENS", "128000")  # uncapped, as with a paid Groq tier
    meko, logger = await seeded()
    llm = FakeLLM([BLOCK])
    s = ScoredEvent(
        run_id="r1",
        event_id="ev_2",
        user_id=UID,
        agent="login_sentinel",
        ts=EVENTS[1].ts,
        day=3,
        score=Score(base=0.7, boost=0.0, final=0.7, features={"new_asn": 64512}),
    )
    store = Store(EVENTS)
    rec = await decide_case(
        CASE,
        mode="baseline",
        cfg=CFG,
        meko=meko,
        llm=llm,
        store=store,
        run_id="r1",
        prior_signals=[Signal(scored=s, summary="new network")],
    )
    # baseline has no fingerprints and no money signal, so the code-level policy check downgrades BLOCK
    assert rec.decision.action == "STEP_UP" and "Policy check" in rec.decision.steps_considered[-1]
    assert rec.block_reason is None and rec.matched_pattern_ids == []
    assert "context_search" not in tools(logger)
    prompt = llm.calls[0]["messages"][1]["content"]
    assert "ev_1" in prompt  # 100 h old: full history, not the 48 h window
    assert "sig_ev_2" in prompt and "Escalation within one account" in prompt  # full kb/ text
    assert store.hours == [case_analyst.BASELINE_HISTORY_HOURS]


async def test_baseline_truncates_oldest_first_and_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SI_BASELINE_PROMPT_TOKENS", "128000")
    full = FakeLLM([BLOCK])
    await run(full, None, mode="baseline")
    size = est_tokens(full.calls[0]["messages"])
    monkeypatch.setenv("SI_BASELINE_PROMPT_TOKENS", str(size - 10))  # one event too many
    llm = FakeLLM([BLOCK])
    rec = await run(llm, None, mode="baseline")
    prompt = llm.calls[0]["messages"][1]["content"]
    assert "truncated" in prompt and "[ev_1]" not in prompt and "[ev_3]" in prompt  # oldest dropped
    assert rec.meko_conversation_id is None


async def test_baseline_default_cap_keeps_the_false_positive_guide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default cap (3,500: a baseline seed fits one free-tier Groq day on two keys): history older than
    the 48 h window goes first, then the lowest-ranked playbook sections. The false-positive guide is
    kept whole; the step-up policy, whose rules the system prompt states, is cut before it."""
    monkeypatch.delenv("SI_BASELINE_PROMPT_TOKENS", raising=False)
    llm = FakeLLM([BLOCK])
    await run(llm, None, mode="baseline")
    msgs = llm.calls[0]["messages"]
    prompt = msgs[1]["content"]
    assert est_tokens(msgs) <= 3_500 and "truncated" in prompt
    assert "[ev_1]" not in prompt and "[ev_2]" in prompt and "[ev_3]" in prompt  # ev_1 is 100 h old
    assert all(f"[false-positive-guide.md#{i}]" in prompt for i in range(11))
    assert "[step-up-policy.md#1]" in prompt and "[step-up-policy.md#8]" not in prompt  # last first
    assert "ato-typology.md" not in prompt and "fraud-ring-guide.md" not in prompt


def test_baseline_playbook_cut_order() -> None:
    from agents.prompts import Evidence, build_messages

    pb = [Evidence(id=i, kind="playbook", text="x" * 350) for i in
          ("ato-typology.md#0", "fraud-ring-guide.md#0", "fraud-ring-guide.md#1", "step-up-policy.md#1",
           "false-positive-guide.md#3")]
    kw: dict[str, Any] = dict(case_id="c", user_id="u", profile=None, trigger=None, events=[], signals=[],
                              patterns=[], mode="baseline")
    size = est_tokens(build_messages(playbooks=pb, budget=10**6, **kw)[0])
    msgs, cut = build_messages(playbooks=pb, budget=size - 150, **kw)  # two sections too many
    text = msgs[1]["content"]
    assert cut and "[fraud-ring-guide.md#0]" not in text and "[fraud-ring-guide.md#1]" not in text
    assert "[ato-typology.md#0]" in text and "[step-up-policy.md#1]" in text
    msgs, _ = build_messages(playbooks=pb, budget=size - 350, **kw)  # four too many
    text = msgs[1]["content"]
    assert "[step-up-policy.md#1]" not in text and "[false-positive-guide.md#3]" in text  # kept last


def _ev(id_: str, kind: str, text: str, **kw: Any) -> Any:
    from agents.prompts import Evidence

    return Evidence(id=id_, kind=kind, text=text, **kw)  # type: ignore[arg-type]


def test_block_reason_names_the_rule_and_prefers_the_fingerprint() -> None:
    from agents.case_analyst import block_reason, promoted_high_ids

    promoted = _ev("fp_p", "fingerprint", "ATTACKER FINGERPRINT fp_p", band="high", promoted=True)
    mid = _ev("fp_m", "fingerprint", "ATTACKER FINGERPRINT fp_m", band="mid", promoted=True)
    login = _ev("s1", "signal", "RISK SIGNAL | user=u | agent=login_sentinel | score=0.70", score=0.7)
    txn = _ev("s2", "signal", "RISK SIGNAL | user=u | agent=transaction | score=0.60", score=0.6)
    assert block_reason([promoted, mid], [login, txn]) == case_analyst.FINGERPRINT_REASON
    assert block_reason([mid], [login, txn]) == case_analyst.MONEY_REASON
    assert block_reason([mid], [login]) is None
    assert promoted_high_ids([mid, promoted, promoted]) == ["fp_p"]


def test_block_policy_enforced_in_code() -> None:
    from agents.case_analyst import enforce_block_policy

    block = CaseDecision.model_validate_json(json.dumps(BLOCK))
    draft = _ev("fp_d", "fingerprint", "ATTACKER FINGERPRINT fp_d", band="high", promoted=False)
    promoted = _ev("fp_p", "fingerprint", "ATTACKER FINGERPRINT fp_p", band="high", promoted=True)
    mid = _ev("fp_m", "fingerprint", "ATTACKER FINGERPRINT fp_m", band="mid", promoted=True)
    login = _ev("s1", "signal", "RISK SIGNAL | user=u | agent=login_sentinel | day=1 | score=0.70", score=0.7)
    txn = _ev("s2", "signal", "RISK SIGNAL | user=u | agent=transaction | day=1 | score=0.55", score=0.55)

    assert enforce_block_policy(block, [promoted], []).action == "BLOCK"
    assert enforce_block_policy(block, [], [login, txn]).action == "BLOCK"  # money after 2 agents
    for patterns, signals in [([draft], []), ([mid], []), ([], [login]), ([], [txn])]:
        d = enforce_block_policy(block, patterns, signals)
        assert d.action == "STEP_UP" and d.why_plain.startswith("Stepped up")


async def test_slow_meko_search_hits_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    import agents.case_analyst as ca

    meko, _ = await seeded()

    async def hang(*_: Any, **__: Any) -> Any:
        await asyncio.sleep(10)

    monkeypatch.setattr(ca, "SEARCH_DEADLINE_S", 0.05)
    monkeypatch.setattr(meko, "context_search", hang)
    from bench.run import RetrievalFailures

    with RetrievalFailures() as failed:
        rec = await run(FakeLLM([BLOCK]), meko)
    # the playbook search timed out, but the listed promoted fingerprint still reached the analyst
    assert rec.decision.action == "BLOCK" and rec.block_reason == ca.FINGERPRINT_REASON
    # bench.run counts the failure on the seed record
    assert [(f["case_id"], f["error"]) for f in failed.failures] == [("c_001", "TimeoutError")]

    ca.clear_retrieval_caches()
    monkeypatch.setattr(meko, "memory_get_all", hang)
    rec = await run(FakeLLM([BLOCK]), meko)
    assert rec.decision.action == "STEP_UP"  # no fingerprint reached the analyst, so BLOCK is not allowed


async def test_promoted_fingerprint_found_without_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live Meko never returns promoted memories from context_search: the analyst still sees the promoted
    fingerprint (listed and matched on the login's infra, 3/3 fields -> High), so BLOCK stays allowed."""
    meko, logger = await seeded()
    real = meko.context_search

    async def no_promoted(query: str, packs: list[str], **kw: Any) -> Any:
        res = await real(query, packs, **kw)
        return res.model_copy(update={"hits": [h for h in res.hits if "fp_cs02" not in h.text]})

    monkeypatch.setattr(meko, "context_search", no_promoted)
    llm = FakeLLM([BLOCK])
    rec = await run(llm, meko)
    prompt = "\n".join(m["content"] for m in llm.calls[0]["messages"])
    assert "fp_cs02" in prompt and "status=promoted" in prompt
    assert rec.decision.action == "BLOCK"  # promoted High-band fingerprint -> policy allows BLOCK
    assert "memory_get_all" in tools(logger)


async def test_draft_fingerprints_scored_by_infra_overlap_not_search_score() -> None:
    """Every fingerprint shares one text template, so Meko's similarity score rated drafts High with no
    matching values (gate run, Nov 2026). Drafts are now scored by exact infra overlap with the login:
    a template-only draft is dropped, one sharing 2 of 4 fields shows at Mid."""
    meko, _ = await seeded()

    async def draft(pid: str, infra: dict[str, Any]) -> None:
        text = fingerprint_text(pid, "credential_stuffing", 1, infra, "failed logins", "STEP_UP", ["c_1"])
        await meko.memory_add(datapack("patterns"), text, metadata={"pattern_id": pid})

    await draft("fp_noise", {"asn": 1111, "ip_prefix": "10.9.9.0/24", "ua_family": "Firefox/Win"})
    await draft("fp_two", {"asn": 64512, "ip_prefix": "10.9.9.0/24", "ua_family": "HeadlessChrome/Linux"})
    llm = FakeLLM([ALLOW])
    await run(llm, meko)
    prompt = "\n".join(m["content"] for m in llm.calls[0]["messages"])
    assert "fp_noise" not in prompt
    assert "fp_two" in prompt and "fp_cs02" in prompt


async def test_retrieval_is_cached_per_run_day_and_query() -> None:
    meko, logger = await seeded()
    later = CASE.model_copy(update={"case_id": "c_002", "opened_at": T0 + timedelta(minutes=20)})
    for c in (CASE, later):
        await decide_case(c, mode="meko", cfg=CFG, meko=meko, llm=FakeLLM([BLOCK]), store=Store(EVENTS),
                          run_id="r1", prior_signals=PRIOR)
    # same run, sim day, query and sim hour: one playbook search and one fingerprint listing in total
    assert tools(logger).count("context_search") == 1 and tools(logger).count("memory_get_all") == 2
    await decide_case(CASE.model_copy(update={"case_id": "c_003"}), mode="meko", cfg=CFG, meko=meko,
                      llm=FakeLLM([BLOCK]), store=Store(EVENTS), run_id="r2", prior_signals=PRIOR)
    assert tools(logger).count("context_search") == 2  # another run never reuses r1's entries


async def test_playbook_search_uses_the_knowledge_base_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """With force_source="auto", live Meko rarely returned playbook chunks; the KB route finds them."""
    meko, _ = await seeded()
    real, seen = meko.context_search, []

    async def spy(query: str, packs: list[str], **kw: Any) -> Any:
        seen.append((packs, kw.get("force_source", "auto")))
        return await real(query, packs, **kw)

    monkeypatch.setattr(meko, "context_search", spy)
    llm = FakeLLM([BLOCK])
    await run(llm, meko)
    assert seen == [([datapack("playbooks")], "knowledge")]
    assert "When BLOCK is justified" in llm.calls[0]["messages"][1]["content"]  # a passage got through


async def test_playbook_search_can_run_on_the_field_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Meko counts context_search per key for its lifetime: when the librarian key's quota is spent, the
    one playbook search per case runs on the field key. Everything else stays on the librarian key."""
    meko, logger = await seeded()
    field = FakeMeko("field", meko.backend, logger=logger)
    who: list[str] = []
    for client in (meko, field):
        real = client.context_search

        async def spy(query: str, packs: list[str], _real: Any = real, _c: FakeMeko = client,
                      **kw: Any) -> Any:
            who.append(_c.identity)
            return await _real(query, packs, **kw)

        monkeypatch.setattr(client, "context_search", spy)
    llm = FakeLLM([BLOCK])
    rec = await run(llm, meko, search_meko=field)
    assert who == ["field"]
    assert "When BLOCK is justified" in llm.calls[0]["messages"][1]["content"]  # same playbook text
    assert rec.decision.action == "BLOCK"  # the promoted fingerprint is still listed by the librarian


async def test_playbook_search_reads_the_datapack_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A contributor got 0 hits on the owner's knowledge-base documents, so the field key can search a pack
    it owns, with the playbooks uploaded there under the field key."""
    from agents import librarian
    from agents.librarian import upload_playbooks

    monkeypatch.setattr(librarian, "_playbooks", {})  # playbook_docs caches kb/ per process
    meko, logger = await seeded()
    field = FakeMeko("field", meko.backend, logger=logger)
    await field.datapack_create("own-playbooks")
    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "step-up-policy.md").write_text("## When BLOCK is justified\nPromoted fingerprint, new asn.")
    await upload_playbooks(field, kb, pack="own-playbooks")
    real, seen = field.context_search, []

    async def spy(query: str, packs: list[str], **kw: Any) -> Any:
        seen.append(packs)
        return await real(query, packs, **kw)

    monkeypatch.setattr(field, "context_search", spy)
    monkeypatch.setenv("SI_PLAYBOOK_DATAPACK", "own-playbooks")
    llm = FakeLLM([BLOCK])
    await run(llm, meko, search_meko=field)
    assert seen == [["own-playbooks"]]
    assert "When BLOCK is justified" in llm.calls[0]["messages"][1]["content"]


def test_pipeline_playbook_search_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    from agents import pipeline as pl
    from sim.bus import EventBus

    assert pl.pipeline("r1", "baseline", EventBus()).playbook_search == "librarian"
    monkeypatch.setenv("SI_PLAYBOOK_SEARCH", "field")
    p = pl.build_pipeline_from_env("r1", "baseline", EventBus(), llm=FakeLLM([BLOCK]))
    assert p.playbook_search == "field"
    with pytest.raises(ValueError):
        pl.pipeline("r1", "baseline", EventBus(), playbook_search="both")


async def test_no_trace_turns_writes_no_conversation() -> None:
    """Gate/bench runs: Meko caps conversation writes per account, and the turns only serve resume."""
    meko, logger = await seeded()
    rec = await run(FakeLLM([BLOCK]), meko, trace_turns=False)
    assert rec.decision.action == "BLOCK" and rec.meko_conversation_id is None
    assert not {"conversation_create", "conversation_add_message", "track_token_usage"} & set(tools(logger))
    assert rec.meko_artifact_hash  # the case file is still stored (an artifact, not a conversation write)


def test_pipeline_passes_trace_turns_to_the_analyst(monkeypatch: pytest.MonkeyPatch) -> None:
    from agents import pipeline as pl
    from sim.bus import EventBus

    monkeypatch.setenv("SI_TRACE_TURNS", "0")
    p = pl.build_pipeline_from_env("r1", "baseline", EventBus(), llm=FakeLLM([BLOCK]))
    assert p.trace_turns is False
    assert pl.pipeline("r1", "baseline", EventBus()).trace_turns is True  # on unless asked otherwise


def test_prompt_flags_a_profile_with_no_history() -> None:
    from agents.prompts import NO_HISTORY, build_messages

    def user_msg(profile: UserProfile | None) -> str:
        msgs, _ = build_messages(case_id="c", user_id="u", profile=profile, trigger=None, events=[],
                                 signals=[], patterns=[], playbooks=[], mode="meko", budget=6000)
        return msgs[1]["content"]

    assert NO_HISTORY in user_msg(UserProfile(user_id="u"))
    assert NO_HISTORY in user_msg(None)
    assert NO_HISTORY not in user_msg(UserProfile(user_id="u", usual_asns=[64512]))


def _act(i: int, minutes: int, type_: str, device: str = "fp_home", **payload: Any) -> Event:
    return Event(event_id=f"ev_a{i}", ts=T0 + timedelta(minutes=minutes), day=3, type=type_,
                 user_id=UID, country="ES", asn=3352, device_fp=device, payload=payload)


TRAVEL = [  # decoy: own phone abroad, a usual-size payment to a known payee, a second login
    _act(1, 0, "login", success=True),
    _act(2, 30, "txn", kind="payment", amount=70.0, payee_id="pay_1", payee_new=False),
    _act(3, 300, "login", success=True),
]
TAKEOVER = [  # credential stuffing: failed burst, emulator, payee add, large transfer to it
    _act(1, 0, "login", "fp_x", success=False), _act(2, 1, "login", "fp_x", success=False),
    _act(3, 2, "login", "fp_x", success=True), _act(4, 4, "device", "fp_x", action="register"),
    _act(5, 7, "txn", "fp_x", kind="payee_add", amount=0.0, payee_id="mule", payee_new=True),
    _act(6, 9, "txn", "fp_x", kind="transfer", amount=600.0, payee_id="mule", payee_new=True),
    _act(7, 10, "txn", "fp_x", kind="payment", amount=1.0, payee_id="mule", payee_new=True),
    _act(8, 11, "support", None, kind="password_reset", contact_change=False),  # type: ignore[arg-type]
]
HOME = UserProfile(user_id=UID, home_country="NO", known_devices=["fp_home"], avg_txn_amount=80.0)


def _summary(events: Sequence[Event]) -> str:
    from agents.prompts import activity_summary

    return activity_summary(events, HOME, amount_avg_multiple=3.0, test_amount_max=2.0, hours=48)


def test_activity_summary_counts_what_followed_the_login() -> None:
    s = _summary(TRAVEL)
    assert s.startswith("last 48 h up to this case (counts from the event log): ")
    for part in ("2 successful logins, no failed logins",
                 "1 payment or transfer (largest 0.9x the usual amount)", "no new payees",
                 "no test-size payments (under 2)", "no payments over 3x the usual amount",
                 "no contact changes", "no password resets", "every device in the profile"):
        assert part in s
    t = _summary(TAKEOVER)
    for part in ("1 successful login, 2 failed logins",
                 "2 payments or transfers (largest 7.5x the usual amount)", "1 new payee;",
                 "1 test-size payment", "1 payment over 3x", "1 password reset",
                 "1 device not in the profile", "1 support contact"):
        assert part in t
    # counts only: no verdict words for the model to copy
    for word in ("normal", "suspicious", "safe", "risky", "attack"):
        assert word not in s and word not in t


def test_activity_line_is_meko_only_and_never_cut() -> None:
    from agents.prompts import build_messages

    line = _summary(TRAVEL)
    pb = [_ev(f"false-positive-guide.md#{i}", "playbook", "x" * 4000) for i in range(1, 4)]

    def user_msg(mode: str, budget: int) -> tuple[str, bool]:
        msgs, cut = build_messages(case_id="c", user_id=UID, profile=HOME, trigger=TRAVEL[-1], events=TRAVEL,
                                   signals=[], patterns=[], playbooks=pb, mode=mode,  # type: ignore[arg-type]
                                   budget=budget, activity=line)
        return msgs[1]["content"], cut

    meko, cut = user_msg("meko", 1500)
    assert cut and "account_activity:\n- " + line in meko and "x" * 4000 not in meko
    assert "pay_1" not in meko  # still no raw event list in Meko mode
    base, _ = user_msg("baseline", 128_000)
    assert "account_activity" not in base and "pay_1" in base


async def test_case_analyst_adds_the_activity_line_in_meko_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    def prompt(llm: FakeLLM) -> str:
        return "\n".join(m["content"] for m in llm.calls[0]["messages"])

    monkeypatch.delenv("SI_MEKO_ACTIVITY_SUMMARY", raising=False)
    llm = FakeLLM([ALLOW])
    await run(llm, None)
    assert "account_activity:\n- last 48 h up to this case" in prompt(llm)
    assert "no payments or transfers" in prompt(llm)

    monkeypatch.setenv("SI_MEKO_ACTIVITY_SUMMARY", "0")  # reproduces Meko runs before Dec 2026
    llm = FakeLLM([ALLOW])
    await run(llm, None)
    assert "account_activity" not in prompt(llm)


def test_run_config_records_the_activity_line(monkeypatch: pytest.MonkeyPatch) -> None:
    from bench.run_e2e import GATE_ENV, _run_config

    monkeypatch.delenv("SI_MEKO_ACTIVITY_SUMMARY", raising=False)
    assert _run_config("meko")["meko_activity_summary"] is True
    monkeypatch.setenv("SI_MEKO_ACTIVITY_SUMMARY", "0")
    assert _run_config("meko")["meko_activity_summary"] is False
    assert "meko_activity_summary" not in _run_config("baseline")
    assert "SI_MEKO_ACTIVITY_SUMMARY" in GATE_ENV
