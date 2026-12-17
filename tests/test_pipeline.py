"""agents/pipeline.py over planted campaigns from data/synthesize.py, with FakeMeko + FakeLLM."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
import yaml

from agents import case_analyst, librarian
from agents.config import load_config
from agents.contracts import Case, CaseDecision, DecisionRecord
from agents.pipeline import Pipeline, identities, pipeline
from agents.store import InMemoryStore
from api.schemas import SSE_PAYLOADS
from data.schema import Event, UserProfile
from data.synthesize import CAMPAIGNS_YAML, DAY1, _campaign_events
from llm import FakeLLM
from meko import FakeMeko, MemoryCallLog, datapack
from meko.formats import fingerprint_text
from sim.bus import EventBus
from sim.replayer import Replayer

CFG = load_config()
SPEC = {c["id"]: c for c in yaml.safe_load(CAMPAIGNS_YAML.read_text())["campaigns"]}
STEP_UP = CaseDecision(action="STEP_UP", confidence=0.8, why_plain="Suspicious.", evidence_ids=[],
                       steps_considered=["x"], what_would_change_my_mind="y")


def victim(uid: str, home: str = "NO") -> dict[str, Any]:
    return {"user_id": uid, "home_country": home, "usual_asns": [29695],
            "usual_ua_families": ["Chrome 120 / Windows 10"], "known_devices": [f"fp_{uid}"],
            "usual_login_hours": [8, 9, 12, 18], "avg_txn_amount": 60.0}


def campaign(cid: str, victims: list[dict[str, Any]], start: int = 1) -> list[Event]:
    c = SPEC[cid]
    root = SPEC[c["returns_of"]] if c.get("returns_of") else c
    rows = sorted(_campaign_events(c, root["infra"], root.get("hour"), victims), key=lambda r: r["ts"])
    return [Event(event_id=f"ev_{cid}_{i:03d}", day=(r["ts"] - DAY1).days + 1, **r)
            for i, r in enumerate(rows, start)]


def store_for(victims: list[dict[str, Any]]) -> InMemoryStore:
    return InMemoryStore(UserProfile.model_validate(v) for v in victims)


@pytest.fixture
def decisions(monkeypatch: pytest.MonkeyPatch) -> list[Case]:
    """Stub decide_case (contract signature) -> STEP_UP; records the cases it was handed."""
    seen: list[Case] = []

    async def fake_decide(case: Case, *, mode: str, cfg: Any, meko: Any, llm: Any, store: Any, run_id: str,
                          prior_signals: Any = (), db: Any = None, **_: Any) -> DecisionRecord:
        last = store.recent_events(case.user_id, 48, until=case.opened_at)[-1]
        assert last.event_id == case.trigger_event_id
        seen.append(case)
        return DecisionRecord(case_id=case.case_id, run_id=run_id, decision=STEP_UP,
                              decided_at=case.opened_at)

    monkeypatch.setattr(case_analyst, "decide_case", fake_decide)
    return seen


def names(bus: EventBus) -> list[str]:
    return [n for n, _ in bus.history]


async def run(p: Pipeline, events: list[Event], bus: EventBus) -> None:
    await Replayer(events, bus, speed=0, on_event=p, max_sleep=0).run()
    await p.aclose()


@pytest.mark.parametrize("cid", ["cs_01", "ss_01", "ls_01", "fr_01"])
async def test_case_opens_before_takeover(cid: str, decisions: list[Case]) -> None:
    n = SPEC[cid]["victims"]
    vics = [victim(f"u_{cid}_{i}") for i in range(n)]
    events = campaign(cid, vics)
    takeover = next(e for e in events if e.truth.is_takeover_point)
    bus = EventBus()
    lib, field = FakeMeko.pair()
    p = pipeline("r1", "meko", bus, cfg=CFG, meko=field, llm=FakeLLM([]), store=store_for(vics))
    await run(p, events, bus)
    first = next(c for c in decisions if c.user_id == takeover.user_id)
    assert first.opened_at < takeover.ts
    for name, data in bus.history:  # every payload matches the SSE contract the web parses
        SSE_PAYLOADS[name].model_validate(data)
    assert names(bus).count("decision") == len(decisions) == len({c.user_id for c in decisions})


async def test_pipeline_flow_signals_memory_and_cache(decisions: list[Case]) -> None:
    vics = [victim("u_a")]
    events = campaign("cs_01", vics)
    bus, log = EventBus(), MemoryCallLog()
    lib, field = FakeMeko.pair(logger=log)
    p = pipeline("r1", "meko", bus, cfg=CFG, meko=field, llm=FakeLLM([]), store=store_for(vics))
    await run(p, events, bus)
    n = names(bus)
    first_case = n.index("case_opened")
    assert n[first_case + 1] == "decision" and n.count("case_opened") == 1  # one case per account
    assert n.index("signal_written") < first_case
    sigs = [d for k, d in bus.history if k == "signal_written"]
    assert all(s["meko_memory_id"] for s in sigs)
    found = await lib.memory_search(datapack("signals"), "RISK SIGNAL user=u_a", limit=50)
    assert len(found.memories) == len(sigs)
    assert found.memories[0].text.startswith("RISK SIGNAL | user=u_a | agent=")
    assert found.memories[0].agent_id in ("login_sentinel", "device", "transaction")
    # pattern checks: promoted list read once per sim hour (no searches) -> far fewer than scored events
    assert not any(r.tool == "context_search" and r.identity == "field" for r in log.records)
    checks = [r for r in log.records if r.tool == "memory_get_all"]
    assert 1 <= len(checks) < sum(k == "event_scored" for k in n) / 2
    assert {r.identity for r in checks} == {"field"}


async def test_returning_attacker_gets_pattern_boost(decisions: list[Case]) -> None:
    lib, field = FakeMeko.pair()
    infra = SPEC["cs_01"]["infra"]
    mem = await lib.memory_add(
        datapack("patterns"),
        fingerprint_text("fp_cs_01", "credential_stuffing", 1,
                         {"asn": infra["asn"], "ip_prefix": f"{infra['ip_prefix']}.0/24",
                          "ua_family": infra["ua_family"], "device_fp": infra["device_fp"]},
                         "failed logins then success", "STEP_UP", ["c_1", "c_2"]),
        metadata={"kind": "fingerprint", "pattern_id": "fp_cs_01"},
    )
    vics = [victim("u_r")]
    events = campaign("cs_01r", vics)
    bus = EventBus()
    p = pipeline("r2", "meko", bus, cfg=CFG, meko=field, llm=FakeLLM([]), store=store_for(vics))
    await p(events[0])
    assert all(d["pattern_boost"] == 0 for k, d in bus.history if k == "event_scored")  # draft: invisible
    await lib.memory_promote(mem.memory_id)
    p.pattern_cache.clear()
    await p(events[1])
    scored = [d for k, d in bus.history if k == "event_scored" and d["event_id"] == events[1].event_id]
    assert scored
    assert all(d["matched_pattern_ids"] == ["fp_cs_01"] and d["pattern_boost"] > 0.3 for d in scored)
    await p.aclose()


async def test_pattern_match_quality_is_share_of_infra_fields() -> None:
    """Promoted fingerprints are matched locally (Meko search never returns them): 4/4 fields -> High,
    2/4 -> Mid, 1/4 -> Low (no boost), 0/4 -> no hit. Variants appended by the Librarian count too."""
    lib, field = FakeMeko.pair()
    mem = await lib.memory_add(datapack("patterns"), fingerprint_text(
        "fp_x", "credential_stuffing", 1,
        {"asn": 64500, "ip_prefix": "203.0.113.0/24", "ua_family": "BotX/1.0", "device_fp": "d1"},
        "b", "STEP_UP", ["c_1"]) + "\nvariants: device_fp=d2")
    await lib.memory_promote(mem.memory_id)
    p = pipeline("r3", "meko", EventBus(), cfg=CFG, meko=field, llm=FakeLLM([]), store=store_for([]))
    base = campaign("cs_01", [victim("u_q")])[0]

    def ev(**kw: object) -> Event:
        return base.model_copy(update={"asn": 64500, "ip": "203.0.113.9", "ua_family": "BotX/1.0",
                                       "device_fp": "d1", **kw})

    assert [(h.pattern_id, h.band) for h in await p.pattern_hits(ev())] == [("fp_x", "high")]
    assert [h.band for h in await p.pattern_hits(ev(device_fp="d2"))] == ["high"]  # variant
    assert [h.band for h in await p.pattern_hits(ev(asn=1, ip="10.0.0.1"))] == ["mid"]
    assert [h.band for h in await p.pattern_hits(ev(asn=1, ip="10.0.0.1", ua_family="Chrome"))] == ["low"]
    assert await p.pattern_hits(ev(asn=1, ip="10.0.0.1", ua_family="Chrome", device_fp="zz")) == []
    await p.aclose()


async def test_benchmark_confirms_and_day_end_runs_selflearn(
    decisions: list[Case], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, Any]] = []

    async def fake_confirm(case: Case, **kw: Any) -> None:
        calls.append(("confirm", (case.case_id, case.status, kw["meko"].identity, kw["benchmark"])))

    async def fake_night(run_id: str, day: int, **kw: Any) -> list[Any]:
        calls.append(("night", (day, kw["replay_sleep_s"])))
        return []

    async def fake_auto(now: datetime, **kw: Any) -> list[str]:
        return []

    monkeypatch.setattr(librarian, "on_confirmed_case", fake_confirm)
    monkeypatch.setattr(librarian, "nightly_selflearn", fake_night)
    monkeypatch.setattr(librarian, "auto_approve_due", fake_auto)
    vics = [victim("u_b"), victim("u_c")]
    benign = Event(event_id="ev_x", ts=datetime(2026, 1, 2, 9, tzinfo=UTC), day=2, type="login",
                   user_id="u_c", asn=29695, country="NO", ua_family="Chrome 120 / Windows 10",
                   device_fp="fp_u_c", payload={"success": True})
    events = campaign("cs_01", vics[:1]) + [benign]
    bus = EventBus()
    lib, field = FakeMeko.pair()
    p = pipeline("r3", "meko", bus, cfg=CFG, meko=lib, llm=FakeLLM([]), store=store_for(vics), benchmark=True)
    assert p.field is not None and p.field.identity == "field"
    await run(p, events, bus)
    assert calls[0] == ("confirm", (decisions[0].case_id, "confirmed", "librarian", True))
    assert ("night", (1, 0)) in calls and calls.index(("night", (1, 0))) > 0


async def test_playbook_writes_switch_reaches_the_night_shift(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []

    async def fake_night(run_id: str, day: int, **kw: Any) -> list[Any]:
        seen.append(kw["playbook_writes"])
        return []

    monkeypatch.setattr(librarian, "nightly_selflearn", fake_night)
    lib, _ = FakeMeko.pair()
    for writes in (True, False):
        p = pipeline("r5", "meko", EventBus(), cfg=CFG, meko=lib, llm=FakeLLM([]), playbook_writes=writes)
        await p.nightly(1)
    assert seen == [True, False]


async def test_playbook_search_field_hands_the_field_client_to_the_analyst(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str | None]] = []

    async def fake_decide(case: Case, *, meko: Any, run_id: str, search_meko: Any = None,
                          **_: Any) -> DecisionRecord:
        seen.append((meko.identity, search_meko.identity if search_meko is not None else None))
        return DecisionRecord(case_id=case.case_id, run_id=run_id, decision=STEP_UP,
                              decided_at=case.opened_at)

    monkeypatch.setattr(case_analyst, "decide_case", fake_decide)
    vics = [victim("u_b")]
    for how, want in (("librarian", ("librarian", None)), ("field", ("librarian", "field"))):
        bus = EventBus()
        lib, _ = FakeMeko.pair()
        p = pipeline(f"r6_{how}", "meko", bus, cfg=CFG, meko=lib, llm=FakeLLM([]), store=store_for(vics),
                     playbook_search=how)
        seen.clear()
        await run(p, campaign("cs_01", vics), bus)
        assert seen and set(seen) == {want}


async def test_baseline_makes_no_meko_calls(decisions: list[Case]) -> None:
    vics = [victim("u_d")]
    log = MemoryCallLog()
    lib, field = FakeMeko.pair(logger=log)
    bus = EventBus()
    p = pipeline("r4", "baseline", bus, cfg=CFG, meko=field, llm=FakeLLM([]), store=store_for(vics))
    assert p.field is None and p.lib is None
    await run(p, campaign("cs_01", vics), bus)
    assert log.records == [] and "case_opened" in names(bus)


async def test_real_case_analyst_end_to_end() -> None:
    """No stub: the real decide_case with FakeLLM answering STEP_UP decides the case."""
    vics = [victim("u_e")]
    events = campaign("cs_01", vics)
    bus = EventBus()
    lib, field = FakeMeko.pair()
    llm = FakeLLM(lambda messages, purpose: STEP_UP.model_dump())
    p = pipeline("r5", "meko", bus, cfg=CFG, meko=field, llm=llm, store=store_for(vics))
    await run(p, events, bus)
    takeover = next(e for e in events if e.truth.is_takeover_point)
    dec = next(d for k, d in bus.history if k == "decision")
    assert dec["action"] == "STEP_UP" and dec["decided_at"] < takeover.ts.isoformat().replace("+00:00", "Z")
    assert llm.call_count >= 1


def test_identities_derive_the_other_client() -> None:
    lib, field = FakeMeko.pair()
    f, li = identities(field)
    assert f is field and li is not None and li.identity == "librarian" and li.backend is field.backend  # type: ignore[attr-defined]
    f, li = identities(lib)
    assert li is lib and f is not None and f.identity == "field"
    assert identities(None) == (None, None)



def test_sparse_event_cannot_reach_high_band() -> None:
    """Quality is over all 4 infra fields: an event carrying only device_fp scores 1/4 (Low), never High."""
    from agents.pipeline import Fingerprint, match_fingerprints

    fp = Fingerprint("fp_s", "m", "", frozenset({("asn", "1"), ("ip_prefix", "1.2.3.0/24"),
                                                   ("ua_family", "U"), ("device_fp", "d")}))
    assert match_fingerprints([fp], {"device_fp": "d"}) == [(fp, 0.25)]
    assert match_fingerprints([fp], {"asn": 1, "ua_family": "U", "device_fp": "d"}) == [(fp, 0.75)]


async def test_pipeline_honours_datapack_prefix(
    monkeypatch: pytest.MonkeyPatch, decisions: list[Case]
) -> None:
    """Regression (gate run e2e_92936d13): the signal agents read hard-coded si-* names from config, so
    a dev run wrote its signals to the shared si-signals and never saw dev-patterns' promotions."""
    monkeypatch.setenv("MEKO_DATAPACK_PREFIX", "dev")
    vics = [victim("u_d")]
    log = MemoryCallLog()
    lib, field = FakeMeko.pair(logger=log)
    bus = EventBus()
    p = pipeline("rd", "meko", bus, cfg=CFG, meko=field, llm=FakeLLM([]), store=store_for(vics))
    await run(p, campaign("cs_01", vics), bus)
    packs = {r.datapack for r in log.records if r.datapack}
    assert packs and all(d.startswith("dev-") for d in packs), packs
    assert any(r.tool == "memory_add" and r.datapack == "dev-signals" for r in log.records)


def test_gate_runs_list_only_this_runs_fingerprints(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from agents import pipeline as pl

    rows = [SimpleNamespace(memory_id=f"m{n}", text=f"ATTACKER FINGERPRINT fp_{n} | asn=1", metadata={})
            for n in ("old", "new")]

    class Lib:
        async def memory_get_all(self, *_: object, **__: object) -> SimpleNamespace:
            return SimpleNamespace(memories=rows, total_pages=1)

    def ids(run_id: str) -> set[str] | None:
        return {"fp_new"} if pl.os.getenv("SI_FINGERPRINTS_THIS_RUN") == "1" else None

    monkeypatch.setattr(pl, "this_run_pattern_ids", ids)
    every = asyncio.run(pl.promoted_fingerprints(Lib(), "dev-patterns", "r6"))
    assert [f.pattern_id for f in every] == ["fp_old", "fp_new"]  # off by default: cross-run memory
    monkeypatch.setenv("SI_FINGERPRINTS_THIS_RUN", "1")
    mine = asyncio.run(pl.promoted_fingerprints(Lib(), "dev-patterns", "r6"))
    assert [f.pattern_id for f in mine] == ["fp_new"]

def test_high_band_match_after_step_up_opens_one_more_case() -> None:
    """ls_01r in run e2e_b7053068: the fingerprint was promoted 2 min after the STEP_UP case, and the
    High-band match at the next login was lost to the one-case-per-24-h rule."""
    from datetime import timedelta

    from agents.contracts import AccountRisk

    p = Pipeline("r", "baseline", EventBus())
    t0 = datetime(2026, 1, 5, 17, 1, tzinfo=UTC)
    p.agg.set_case(Case(case_id="c1", run_id="r", user_id="u", opened_at=t0, trigger_event_id="e0",
                        risk_at_open=0.7, status="decided"))
    p.actions["c1"] = "STEP_UP"

    def ev(i: str, hours: float) -> Any:
        return type("E", (), {"event_id": i, "user_id": "u", "ts": t0 + timedelta(hours=hours)})()

    def risk(hours: float, r: float = 0.9) -> AccountRisk:
        return AccountRisk(user_id="u", as_of=t0 + timedelta(hours=hours), risk=r)

    assert not p.escalate(ev("e1", 11), risk(11))  # no High-band match
    p.high_events |= {"e1", "e2", "e3"}
    assert not p.escalate(ev("e1", 11), risk(11, 0.3))  # below the case-open threshold
    assert p.escalate(ev("e1", 11), risk(11))
    assert not p.escalate(ev("e2", 12), risk(12))  # once per window
    p.actions["c1"] = "BLOCK"
    p.escalated.clear()
    assert not p.escalate(ev("e3", 13), risk(13))  # only after a STEP_UP


async def test_first_event_warms_librarian_client(decisions: list[Case]) -> None:
    """The librarian client's first calls (datapack_list + conversation_create, ~11 s cold on Meko Cloud)
    happen on the first event, not inside case 1's 8 s retrieval deadline (seeds 1-5 lost it every time)."""
    vics = [victim("u_w")]
    events = campaign("cs_01", vics)
    bus, log = EventBus(), MemoryCallLog()
    lib, field = FakeMeko.pair(logger=log)
    p = pipeline("r_w", "meko", bus, cfg=CFG, meko=field, llm=FakeLLM([]), store=store_for(vics))
    await p(events[0])
    warm = {r.tool for r in log.records if r.identity == "librarian"}
    assert {"datapack_list", "conversation_create"} <= warm
    await run(p, events[1:], bus)
    assert sum(r.tool == "datapack_list" and r.identity == "librarian" for r in log.records) == 1
