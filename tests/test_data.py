"""Data pipeline: sample (synthetic fallback) -> synthesize, generated into tmp dirs."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

import pytest
import yaml

from data import sample_rba, synthesize
from data.schema import Event


def _gen(out: Path, seed: int = 42) -> list[Event]:
    sample_rba.build(out, csv_path=out / "missing.csv")
    synthesize.build(out, seed)
    return [Event.model_validate_json(line) for line in (out / "events.jsonl").open()]


@pytest.fixture(scope="module")
def out(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("out")
    _gen(path)
    return path


@pytest.fixture(scope="module")
def events(out: Path) -> list[Event]:
    return [Event.model_validate_json(line) for line in (out / "events.jsonl").open()]


@pytest.fixture(scope="module")
def spec() -> list[dict]:  # type: ignore[type-arg]
    return list(yaml.safe_load(synthesize.CAMPAIGNS_YAML.open())["campaigns"])


def test_deterministic(tmp_path: Path, events: list[Event]) -> None:
    again = _gen(tmp_path)
    assert [e.model_dump() for e in again] == [e.model_dump() for e in events]


def test_seed_changes_noise_not_campaigns(tmp_path: Path, events: list[Event]) -> None:
    other = _gen(tmp_path, seed=7)
    assert [e.model_dump() for e in other] != [e.model_dump() for e in events]
    camp = [(e.ts, e.user_id, e.type, e.payload) for e in events if e.truth.campaign_id]
    assert camp == [(e.ts, e.user_id, e.type, e.payload) for e in other if e.truth.campaign_id]


def test_shape(events: list[Event]) -> None:
    assert 1755 <= len(events) <= 2145
    assert [e.event_id for e in events] == [f"ev_{i:06d}" for i in range(1, len(events) + 1)]
    assert [e.ts for e in events] == sorted(e.ts for e in events)
    assert {e.day for e in events} == {1, 2, 3, 4, 5}
    assert all(e.day == (e.ts - synthesize.DAY1).days + 1 for e in events)


def test_campaigns_and_takeover_points(events: list[Event], spec: list[dict]) -> None:  # type: ignore[type-arg]
    by_c: dict[str, list[Event]] = defaultdict(list)
    for e in events:
        if e.truth.campaign_id:
            by_c[e.truth.campaign_id].append(e)
    assert len(spec) == 15 and set(by_c) == {c["id"] for c in spec}
    for c in spec:
        evs = by_c[c["id"]]
        attack = c["type"] != "decoy_travel"
        assert all(e.truth.is_attack == attack for e in evs)
        assert sum(e.truth.is_takeover_point for e in evs) == (1 if attack else 0), c["id"]
        assert len({e.user_id for e in evs}) == c["victims"]
    assert not any(e.truth.is_attack or e.truth.is_takeover_point for e in events if not e.truth.campaign_id)


def test_returning_campaigns_reuse_infra_on_new_victims(events: list[Event], spec: list[dict]) -> None:  # type: ignore[type-arg]
    def infra(cid: str) -> tuple[set[object], ...]:
        evs = [e for e in events if e.truth.campaign_id == cid and e.ip]
        return ({e.asn for e in evs}, {e.ip.rsplit(".", 1)[0] for e in evs if e.ip},
                {e.ua_family for e in evs}, {e.device_fp for e in evs})

    returns = [c for c in spec if c.get("returns_of")]
    assert len(returns) == 5
    per_campaign = [{e.user_id for e in events if e.truth.campaign_id == c["id"]} for c in spec]
    assert sum(map(len, per_campaign)) == len(set().union(*per_campaign))  # every campaign hits new victims
    for c in returns:
        assert infra(c["id"]) == infra(c["returns_of"]), c["id"]


def test_attacks_are_detectable_benign_mostly_quiet(out: Path, events: list[Event]) -> None:
    profiles = {p["user_id"]: p for p in map(json.loads, (out / "users.jsonl").open())}

    def flagged(e: Event) -> bool:
        p, pl = profiles[e.user_id], e.payload
        return bool(
            (e.asn and e.asn not in p["usual_asns"])
            or (e.device_fp and e.device_fp not in p["known_devices"])
            or pl.get("is_attack_ip") or pl.get("contact_change") or pl.get("payee_new")
            or (pl.get("caller_matches_profile") is False)
        )

    attack = [e for e in events if e.truth.is_attack]
    benign = [e for e in events if not e.truth.campaign_id]
    assert sum(map(flagged, attack)) / len(attack) > 0.95
    assert sum(map(flagged, benign)) / len(benign) < 0.15
