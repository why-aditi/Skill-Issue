"""bench/run.py without Postgres or network: data prep, run_e2e and DB finalization are faked."""

import csv
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import bench.run as br
from bench.run_e2e import GATE_ENV, E2EResult
from bench.score import Dec
from data.schema import Event, Truth
from llm import FakeLLM, LLMResult, LLMUnavailableError
from meko import FakeMeko

T0 = datetime(2026, 1, 1, tzinfo=UTC)
GROQ = LLMResult(text="{}", parsed={"action": "ALLOW"}, provider="groq", model=br.GROQ_70B[1])


def test_parse_seeds() -> None:
    assert br.parse_seeds("1..10") == list(range(1, 11))
    assert br.parse_seeds("3,1,2,2") == [1, 2, 3]
    assert br.parse_seeds("1..3,7") == [1, 2, 3, 7]
    for bad in ("x", "5..1", "1-3"):
        with pytest.raises(ValueError):
            br.parse_seeds(bad)


async def test_guard_accepts_groq_70b_and_keeps_decisions() -> None:
    dec = {"action": "STEP_UP", "why_plain": "new ASN", "evidence_ids": ["ev_1"]}
    g = br.GuardedLLM(
        FakeLLM([GROQ.model_copy(update={"parsed": dec}), GROQ.model_copy(update={"cached": True})])
    )
    await g.complete([{"role": "user", "content": "case json"}], purpose="case_analyst", run_id="r1")
    await g.complete([{"role": "user", "content": "x"}], purpose="night_shift")
    assert g.invalid_reasons == [] and (g.live_calls, g.cache_hits) == (1, 1)
    assert [d["decision"] for d in g.decisions] == [dec] and g.decisions[0]["run_id"] == "r1"


async def test_guard_holds_the_librarian_to_its_own_tier() -> None:
    """The Librarian drafts with the large tier (Qwen first), so Qwen is its expected model and the
    decider's gpt-oss is not."""
    qwen = GROQ.model_copy(update={"model": br.EXPECT_BY_AGENT["librarian"][1]})
    g = br.GuardedLLM(FakeLLM([qwen, GROQ, qwen]))
    await g.complete([], purpose="librarian")
    assert g.violations == []
    await g.complete([], purpose="librarian")
    await g.complete([], purpose="case_analyst")
    assert len(g.violations) == 2


async def test_guard_flags_other_provider_fallback_and_unavailable() -> None:
    def responder(messages: Any, purpose: str) -> Any:
        if purpose == "quota":
            raise LLMUnavailableError("429")
        if purpose == "fb":
            return GROQ.model_copy(update={"fell_back": True})
        return "plain"  # FakeLLM answers as provider "fake"

    g = br.GuardedLLM(FakeLLM(responder))  # demo mode: counts every miss, never stops
    await g.complete([], purpose="other")
    await g.complete([], purpose="fb")
    with pytest.raises(LLMUnavailableError):
        await g.complete([], purpose="quota")
    assert len(g.violations) == 2 and len(g.unavailable) == 1
    assert "fake/fake" in g.violations[0]


async def test_guard_stops_the_run_at_the_first_unanswered_call() -> None:
    """Groq's daily limit: the first unanswered call raises RunAborted (not an LLMError, so the Case
    Analyst's fallback can't swallow it) and every later call raises it again without reaching Groq."""
    from llm import LLMError

    def responder(messages: Any, purpose: str) -> Any:
        if purpose == "quota":
            raise LLMUnavailableError("tokens per day (TPD): Limit 200000")
        return "plain"

    inner = FakeLLM(responder)
    g = br.GuardedLLM(inner, abort=True)
    with pytest.raises(br.RunAborted) as e:
        await g.complete([], purpose="quota")  # e.g. a Librarian call without a run id
    assert not isinstance(e.value, LLMError) and e.value.run_id is None and "TPD" in e.value.reason
    calls = inner.call_count
    with pytest.raises(br.RunAborted) as again:
        await g.complete([], purpose="case_analyst", run_id="r9")
    assert again.value is e.value and again.value.run_id == "r9" and inner.call_count == calls
    assert len(g.unavailable) == 1


def test_condition_config_ablation_disables_promotion() -> None:
    from agents.config import get_config

    cfg = get_config()
    assert br.condition_config("meko", cfg) is cfg
    abl = br.condition_config(br.ABLATION, cfg)
    assert abl.librarian.promote_min_cases == br.NEVER and cfg.librarian.promote_min_cases == 2
    assert abl.librarian.promote_min_cases_with_attack_ip == br.NEVER


@pytest.mark.parametrize(
    ("condition", "mode", "has_meko"),
    [("meko", "meko", True), ("baseline", "baseline", False), (br.ABLATION, "meko", True)],
)
def test_make_pipeline_injects_llm_cfg_meko(
    monkeypatch: pytest.MonkeyPatch, condition: str, mode: str, has_meko: bool
) -> None:
    seen: dict[str, Any] = {}

    def fake(run_id: str, m: str, bus: Any, **kw: Any) -> str:
        seen.update(run_id=run_id, mode=m, **kw)
        return "on_event"

    monkeypatch.setattr(br, "agents_pipeline", lambda: fake)
    llm = FakeLLM([])
    _, field = FakeMeko.pair()
    meko = field if has_meko else None
    assert br.make_pipeline(condition, llm, meko=meko)("r9", condition, object()) == "on_event"
    assert seen["mode"] == mode and seen["llm"] is llm and seen["meko"] is meko
    if has_meko:
        assert field.run_id == "r9"
    assert (seen["cfg"].librarian.promote_min_cases == br.NEVER) == (condition == br.ABLATION)


def _ev(i: int, h: float, user: str, attack: bool) -> Event:
    t = Truth(campaign_id="cs_01" if attack else None, is_attack=attack)
    return Event(event_id=f"ev_{i}", ts=T0 + timedelta(hours=h), day=1, type="login", user_id=user, truth=t)


def test_decision_agreement() -> None:
    events = [_ev(1, 2, "u_a", True), _ev(2, 1, "u_b", False)]
    decs = [
        Dec("u_a", "ALLOW", T0 + timedelta(hours=1)),  # before the attack started: ALLOW agrees
        Dec("u_a", "BLOCK", T0 + timedelta(hours=3)),  # agrees
        Dec("u_b", "STEP_UP", T0 + timedelta(hours=1)),  # benign escalated: disagrees
        Dec("u_a", "ALLOW", T0 + timedelta(hours=4)),  # attacked, allowed: disagrees
    ]
    assert br.decision_agreement(events, decs) == 0.5
    assert br.decision_agreement(events, []) == 0.0


# ---- run_seed / run_condition / aggregates with the DB faked ----------------
def _metrics(lead: float) -> list[tuple[str, float, int | None]]:
    return [("caught_before_takeover", 0.8, None), ("lead_time_mean", lead, None), ("lead_time", lead, 3)]


@pytest.fixture
def faked(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"prepared": [], "cleared": 0, "n": 0, "llm_reply": GROQ}

    def prepare(seed: int) -> dict[str, int]:
        state["prepared"].append(seed)
        return {}

    async def fake_run_e2e(mode: str, pipeline: Any, seed: int) -> E2EResult:
        state["n"] += 1
        run_id = f"run{state['n']}"
        on_event = pipeline(run_id, mode, object())
        await on_event(None)
        return E2EResult(run_id, 15, 12, 0, 1, {"cs_07": (3, 1)}, 5, 4, metrics=_metrics(float(seed)))

    def fake_pipeline(run_id: str, mode: str, bus: Any, *, llm: Any, **_: Any) -> Any:
        async def on_event(_: Any) -> None:
            if state.get("retrieval_fails"):  # as the Case Analyst logs a failed Meko search
                logging.getLogger("agents.case_analyst").warning(
                    "case c_1: retrieval failed: ConnectTimeout",
                    extra={"retrieval_failure": {"case_id": "c_1", "error": "MekoError",
                                                 "detail": "timeout"}},
                )
            try:
                await llm.complete(
                    [{"role": "user", "content": "evidence json"}], purpose="case_analyst", run_id=run_id
                )
            except LLMUnavailableError:
                pass  # the Case Analyst's STEP_UP fallback swallows it

        return on_event

    def finalize(run_id: str, reasons: list[str]) -> tuple[list[str], float]:
        state.setdefault("finalized", []).append(run_id)
        return reasons, 0.75

    class Router:
        def clear_cache(self) -> None:
            state["cleared"] += 1

        async def complete(self, messages: Any, **kw: Any) -> LLMResult:
            r = state["llm_reply"]
            if isinstance(r, Exception):
                raise r
            assert isinstance(r, LLMResult)
            return r

    monkeypatch.setattr(br, "prepare_data", prepare)
    monkeypatch.setattr(br, "run_e2e", fake_run_e2e)
    monkeypatch.setattr(br, "finalize_db", finalize)
    monkeypatch.setattr(br, "agents_pipeline", lambda: fake_pipeline)
    state["router"] = Router()
    return state


async def test_run_seed_writes_record_and_decisions(faked: dict[str, Any], tmp_path: Path) -> None:
    faked["llm_reply"] = GROQ.model_copy(update={"parsed": {"action": "BLOCK", "why_plain": "w"}})
    rec = await br.run_seed("meko", 3, faked["router"], tmp_path)
    assert rec["valid"] and faked["prepared"] == [3] and faked["cleared"] == 1
    on_disk = json.loads(br.run_path(tmp_path, "meko", 3).read_text())
    assert on_disk["metrics"][-1] == ["decision_agreement", 0.75, None]
    assert on_disk["meko_activity_summary"] is True and br.is_done(tmp_path, "meko", 3)
    assert on_disk["meko_retrieval_errors"] == 0 and on_disk["meko_retrieval_failures"] == []
    (line,) = br.run_path(tmp_path, "meko", 3).with_suffix(".decisions.jsonl").read_text().splitlines()
    assert json.loads(line)["decision"]["action"] == "BLOCK" and json.loads(line)["seed"] == 3


async def test_run_seed_counts_failed_meko_retrievals(faked: dict[str, Any], tmp_path: Path) -> None:
    faked["retrieval_fails"] = True
    rec = await br.run_seed("meko", 1, faked["router"], tmp_path)
    assert rec["valid"]  # the case still got a decision: reported, not invalid
    assert rec["meko_retrieval_errors"] == 1
    assert rec["meko_retrieval_failures"] == [{"case_id": "c_1", "error": "MekoError", "detail": "timeout"}]
    faked["retrieval_fails"] = False
    rec = await br.run_seed("meko", 2, faked["router"], tmp_path)
    assert rec["meko_retrieval_errors"] == 0  # the handler is removed after each run


def test_retrieval_failures_survive_a_disabled_logger() -> None:
    lg = logging.getLogger("agents.case_analyst")
    was = lg.disabled
    lg.disabled = True  # what logging.config.fileConfig does to existing loggers (alembic's env.py)
    try:
        with br.RetrievalFailures() as failed:
            lg.warning("x", extra={"retrieval_failure": {"case_id": "c_9", "error": "MekoError"}})
        assert failed.failures == [{"case_id": "c_9", "error": "MekoError"}]
        assert lg.disabled  # restored
    finally:
        lg.disabled = was


async def test_run_condition_resumes_and_respects_max_runs(faked: dict[str, Any], tmp_path: Path) -> None:
    router = faked["router"]
    done = await br.run_condition("baseline", [1, 2, 3], router, max_runs=2, results_dir=tmp_path)
    assert [r["seed"] for r in done] == [1, 2]
    done = await br.run_condition("baseline", [1, 2, 3], router, max_runs=2, results_dir=tmp_path)
    assert [r["seed"] for r in done] == [3] and faked["prepared"] == [1, 2, 3]


async def test_invalid_run_is_rerun_and_quota_stops_loop(faked: dict[str, Any], tmp_path: Path) -> None:
    router = faked["router"]
    faked["llm_reply"] = LLMUnavailableError("groq: 429 daily limit")
    done = await br.run_condition("meko", [1, 2], router, results_dir=tmp_path)
    assert len(done) == 1 and not done[0]["valid"] and done[0]["quota_exhausted"]
    assert done[0]["run_id"] == "run1" and "429 daily limit" in done[0]["aborted"]
    assert "metrics" not in done[0] and faked["finalized"] == ["run1"]
    assert not br.is_done(tmp_path, "meko", 1)
    faked["llm_reply"] = GROQ.model_copy(
        update={"provider": "mistral", "model": "mistral/mistral-small-2503"}
    )
    (rec,) = await br.run_condition("meko", [1], router, results_dir=tmp_path)
    assert not rec["valid"] and "mistral" in rec["invalid_reasons"][0]
    faked["llm_reply"] = GROQ
    done = await br.run_condition("meko", [1, 2], router, results_dir=tmp_path)
    assert [r["seed"] for r in done] == [1, 2] and all(r["valid"] for r in done)


async def test_write_aggregates_matches_export_shape(faked: dict[str, Any], tmp_path: Path) -> None:
    router = faked["router"]
    await br.run_condition("baseline", [1, 3], router, results_dir=tmp_path)
    await br.run_condition("meko", [2, 4], router, results_dir=tmp_path)
    await br.run_condition(br.ABLATION, [5], router, results_dir=tmp_path)
    faked["llm_reply"] = GROQ.model_copy(update={"fell_back": True})
    await br.run_condition("meko", [99], router, results_dir=tmp_path)  # invalid: excluded

    assert br.write_aggregates(tmp_path) == {"meko": 2, "baseline": 2, br.ABLATION: 1}
    with (tmp_path / "summary.csv").open() as f:
        rows = {r["metric"]: r for r in csv.DictReader(f)}
    assert list(next(iter(rows.values()))) == [
        "metric", "baseline_mean", "baseline_std", "meko_mean", "meko_std", "n_baseline", "n_meko",
    ]  # fmt: skip
    lead = rows["lead_time_mean"]
    assert (float(lead["baseline_mean"]), float(lead["meko_mean"]), lead["n_meko"]) == (2.0, 3.0, "2")
    assert float(rows["decision_agreement"]["meko_mean"]) == 0.75
    with (tmp_path / "lead_time_by_day.csv").open() as f:
        assert list(csv.DictReader(f)) == [{"day": "3", "baseline": "2.0", "meko": "3.0"}]
    with (tmp_path / "summary_no_promotion.csv").open() as f:
        abl = {r["metric"]: r for r in csv.DictReader(f)}
    assert float(abl["lead_time_mean"]["meko_mean"]) == 5.0 and abl["lead_time_mean"]["n_meko"] == "1"
    with (tmp_path / "runs.csv").open() as f:
        assert {r["seed"] for r in csv.DictReader(f)} == {"1", "2", "3", "4"}


def test_benign_check_compares_means_over_paired_seeds(tmp_path: Path) -> None:
    def put(condition: str, seed: int, escalated: int, valid: bool = True) -> None:
        path = br.run_path(tmp_path, condition, seed)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"condition": condition, "seed": seed, "valid": valid,
                                    "benign_escalated": escalated, "metrics": [],
                                    "meko_activity_summary": condition == "meko"}))

    assert br.benign_check(tmp_path)["passed"] is False  # nothing paired yet
    # One seed above the baseline (as run 7 vs run 5 could be) but the mean is below: passes.
    for seed, meko, base in [(1, 28, 21), (2, 18, 29), (3, 22, 25)]:
        put("meko", seed, meko)
        put("baseline", seed, base)
    put("meko", 4, 99)  # no baseline for seed 4: left out
    put("baseline", 5, 0, valid=False)  # invalid: left out
    chk = br.benign_check(tmp_path)
    assert chk["seeds"] == [1, 2, 3] and chk["unpaired"] == [4]
    assert chk["mean"] == pytest.approx(68 / 3) and chk["baseline_mean"] == 25
    assert chk["diff_mean"] == pytest.approx(-7 / 3)
    assert chk["passed"] and "PASS" in br.benign_line(chk)
    put("meko", 2, 40)
    chk = br.benign_check(tmp_path)
    assert not chk["passed"] and "FAIL" in br.benign_line(chk)
    br.write_aggregates(tmp_path)
    assert json.loads((tmp_path / "benign_check.json").read_text())["passed"] is False


def test_main_aggregate_only(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as e:
        br.main(["--aggregate-only", "--results-dir", str(tmp_path), "--seeds", "1"])
    assert e.value.code == 1  # seed 1 not run yet
    assert (tmp_path / "summary.csv").exists()
    with pytest.raises(SystemExit):
        br.main(["--mode", "baseline", "--ablation", "no-promotion", "--aggregate-only"])


def test_main_sets_the_gate_run_env_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """bench.run measures runs like bench.run_e2e: no playbook uploads, this run's fingerprints only."""
    import os

    for k in GATE_ENV:  # setenv first so monkeypatch restores (removes) what main() sets
        monkeypatch.setenv(k, "")
        monkeypatch.delenv(k)
    monkeypatch.setenv("SI_TRACE_TURNS", "1")  # already set: kept
    seen: dict[str, Any] = {}

    async def fake_run_condition(condition: str, seeds: list[int], router: Any, **_: Any) -> None:
        seen.update(condition=condition, env=br.gate_env())

    class Router:
        def close(self) -> None:
            pass

    monkeypatch.setattr(br, "run_condition", fake_run_condition)
    monkeypatch.setattr(br.LLMRouter, "from_env", classmethod(lambda cls, **_: Router()))
    with pytest.raises(SystemExit):  # seed 1 has no record
        br.main(["--mode", "meko", "--seeds", "1", "--results-dir", str(tmp_path),
                 "--playbook-search", "field", "--playbook-datapack", "si-playbooks"])
    assert seen["condition"] == "meko"
    assert seen["env"]["SI_PLAYBOOK_WRITES"] == "0" and seen["env"]["SI_FINGERPRINTS_THIS_RUN"] == "1"
    assert seen["env"]["SI_TRACE_TURNS"] == "1"
    assert seen["env"]["SI_PLAYBOOK_SEARCH"] == "field"
    assert seen["env"]["SI_PLAYBOOK_DATAPACK"] == "si-playbooks"
    assert os.environ["SI_PLAYBOOK_WRITES"] == "0"


async def test_run_aborted_passes_through_the_case_analyst() -> None:
    """The Case Analyst catches LLMError for its STEP_UP fallback; RunAborted must reach the replay."""
    from tests.test_case_analyst import run

    class Spent:
        call_count = 0

        async def complete(self, messages: Any, **kw: Any) -> Any:
            raise br.RunAborted(kw.get("run_id"), "tokens per day (TPD)")

    with pytest.raises(br.RunAborted):
        await run(Spent(), None, mode="baseline")


def test_meko_records_without_the_activity_line_are_superseded(tmp_path: Path) -> None:
    def put(condition: str, seed: int, **extra: Any) -> None:
        path = br.run_path(tmp_path, condition, seed)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"run_id": f"{condition}{seed}", "condition": condition, "seed": seed,
                                    "valid": True, "benign_escalated": 22 + seed,
                                    "metrics": [["caught_before_takeover", 13, None]], **extra}))

    put("meko", 1)  # Meko seed 1 as first run (e2e_391632bd): no account-activity line
    put("baseline", 1)  # baseline records never carry the field and still count
    put("meko", 2, meko_activity_summary=True)
    put("baseline", 2)
    assert not br.is_done(tmp_path, "meko", 1) and br.is_done(tmp_path, "baseline", 1)
    assert br.is_done(tmp_path, "meko", 2)
    assert br.benign_check(tmp_path)["seeds"] == [2]
    assert {r[0] for r in br.valid_rows(tmp_path)["meko"]} == {"meko2"}
    put("meko", 3, meko_activity_summary=False)  # run with SI_MEKO_ACTIVITY_SUMMARY=0
    assert not br.is_done(tmp_path, "meko", 3)
