from datetime import UTC, datetime, timedelta
from pathlib import Path

from bench.export import aggregate
from bench.score import Dec, campaign_results, compute_metrics, false_positive_rate, returning_campaigns
from data.schema import Event, Truth

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def at(h: float) -> datetime:
    return T0 + timedelta(hours=h)


def ev(i: int, h: float, user: str, campaign: str | None = None, takeover: bool = False) -> Event:
    truth = Truth(campaign_id=campaign, is_attack=campaign is not None, is_takeover_point=takeover)
    return Event(event_id=f"ev_{i}", ts=at(h), day=int(h // 24) + 1, type="login", user_id=user, truth=truth)


EVENTS = [
    # cs_01 on u_a: 4 events, takeover at h=4 -> caught at h=1.5 => lead = events at h 2,3,4 = 3
    ev(1, 1, "u_a", "cs_01"),
    ev(2, 2, "u_a", "cs_01"),
    ev(3, 3, "u_a", "cs_01"),
    ev(4, 4, "u_a", "cs_01", takeover=True),
    # cs_02r (returning) on u_b, takeover day 2; decision after takeover => missed
    ev(5, 25, "u_b", "cs_02r"),
    ev(6, 26, "u_b", "cs_02r", takeover=True),
    # benign
    ev(7, 5, "u_c"),
    ev(8, 6, "u_d"),
    ev(9, 7, "u_e"),
]
DECISIONS = [
    Dec("u_a", "ALLOW", at(1.2), 100),
    Dec("u_a", "STEP_UP", at(1.5), 200),
    Dec("u_b", "BLOCK", at(26), 300),  # equal to takeover ts: not strictly before
    Dec("u_c", "BLOCK", at(5.5), 400),  # false positive
    Dec("u_d", "ALLOW", at(6.5), 500),
]
CASE_USERS = {"u_a", "u_b", "u_c", "u_d"}


def test_campaign_results() -> None:
    res = {r.campaign_id: r for r in campaign_results(EVENTS, DECISIONS)}
    assert res["cs_01"].caught and res["cs_01"].lead_time == 3 and res["cs_01"].day == 1
    assert not res["cs_02r"].caught and res["cs_02r"].lead_time == 0 and res["cs_02r"].day == 2


def test_decision_before_campaign_start_does_not_count() -> None:
    (r,) = campaign_results([e for e in EVENTS if e.user_id == "u_a"], [Dec("u_a", "BLOCK", at(0))])
    assert not r.caught


def test_false_positive_rate() -> None:
    assert false_positive_rate(EVENTS, DECISIONS, CASE_USERS) == 0.5  # u_c flagged of {u_c, u_d}
    assert false_positive_rate(EVENTS, DECISIONS, {"u_a"}) == 0.0


def test_compute_metrics() -> None:
    m = {
        (n, d): v
        for n, v, d in compute_metrics(
            EVENTS,
            DECISIONS,
            CASE_USERS,
            llm_calls=[(100, 20), (50, 30)],
            meko_calls=[
                ("context_search", 0.9),
                ("context_search", 0.5),
                ("context_search", None),
                ("memory_add", 1),
            ],
            returning=set(),
        )
    }
    assert m[("campaigns", None)] == 2
    assert m[("caught_before_takeover", None)] == 0.5
    assert m[("lead_time_mean", None)] == 1.5
    assert m[("returning_lead_time_mean", None)] == 0  # cs_02r ends with "r"
    assert m[("false_positive_rate", None)] == 0.5
    assert m[("total_tokens", None)] == 200 and m[("tokens_per_decision", None)] == 40
    assert abs(m[("llm_calls_per_100_events", None)] - 200 / 9) < 1e-9
    assert m[("latency_p50_ms", None)] == 300 and m[("latency_p95_ms", None)] == 500
    assert (
        m[("meko_searches_high", None)],
        m[("meko_searches_medium", None)],
        m[("meko_searches_none", None)],
    ) == (1, 1, 1)
    assert m[("lead_time", 1)] == 3 and m[("lead_time", 2)] == 0


def test_returning_campaigns_yaml(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_text("campaigns:\n  - {id: cs_01}\n  - {id: cs_07, returns_of: cs_01}\n")
    assert returning_campaigns(p) == {"cs_07"}
    assert returning_campaigns(tmp_path / "missing.yaml") == set()


def test_aggregate() -> None:
    rows = [
        ("r1", "meko", 1, "lead_time_mean", None, 2.0),
        ("r2", "meko", 2, "lead_time_mean", None, 4.0),
        ("r3", "baseline", 1, "lead_time_mean", None, 1.0),
        ("r1", "meko", 1, "lead_time", 3, 5.0),
    ]
    summary, by_day = aggregate(rows)
    assert summary == [
        {
            "metric": "lead_time_mean",
            "baseline_mean": 1.0,
            "baseline_std": 0.0,
            "meko_mean": 3.0,
            "meko_std": 2**0.5,
            "n_baseline": 1,
            "n_meko": 2,
        }
    ]
    assert by_day == [{"day": 3, "baseline": None, "meko": 5.0}]
