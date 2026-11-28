"""Synthetic device/txn/support layers + 15 planted campaigns on top of the RBA logins (spec §4).

Reads data/out/{replay_logins,profiles}.jsonl (from data.sample_rba), writes data/out/{events,users}.jsonl.
Campaigns are fixed by data/campaigns.yaml; --seed only varies benign noise and jitter.
Usage: python -m data.synthesize [--seed 42]
"""

from __future__ import annotations

import argparse
import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from data.schema import Event, UserProfile

DAY1 = datetime(2026, 1, 1, tzinfo=UTC)
END = DAY1 + timedelta(days=5)
OUT_DIR = Path("data/out")
CAMPAIGNS_YAML = Path(__file__).with_name("campaigns.yaml")
TARGETS = {"device": 250, "txn": 450, "support": 150}  # per-type totals incl. campaign events

E = dict[str, Any]
Profile = dict[str, Any]

URGENT = "URGENT: lost my phone, need my number moved to a new SIM right now, please hurry"
BENIGN_SUPPORT: list[tuple[str, str, bool]] = [  # kind, text, contact_change
    ("card_question", "Hi, my card payment at a shop was declined yesterday, can you check why?", False),
    ("card_question", "When will my new card arrive in the mail?", False),
    ("statement_request", "Could you send me the statement for last month?", False),
    ("statement_request", "I need a summary of my account for my tax return.", False),
    ("password_reset", "I forgot my password, please send a reset link to my email.", False),
    ("general", "What are your opening hours over the holidays?", False),
    ("general", "How do I set up a standing order?", False),
    ("address_change", "I moved last month, please update my postal address.", True),
    ("email_change", "Please change my email address to my new work one.", True),
]
BENIGN_SUPPORT_WEIGHTS = [15, 15, 10, 10, 20, 8, 8, 9, 5]


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.open()]


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _clamp(ts: datetime) -> datetime:
    return min(ts, END - timedelta(seconds=1))


def _ev(ts: datetime, type_: str, user: str, infra: dict[str, Any] | None = None, ip: str | None = None,
        cid: str | None = None, attack: bool = False, **payload: Any) -> E:
    infra = infra or {}
    return {
        "ts": _clamp(ts.replace(microsecond=0)), "type": type_, "user_id": user, "ip": ip,
        "asn": infra.get("asn"), "country": infra.get("country"), "ua_family": infra.get("ua_family"),
        "device_fp": infra.get("device_fp"), "rtt_ms": infra.get("rtt_ms"), "payload": payload,
        "truth": {"campaign_id": cid, "is_attack": attack, "is_takeover_point": False},
    }


# ---------------------------------------------------------------- campaigns


def _campaign_events(c: dict[str, Any], infra: dict[str, Any], hour: int | None,
                     victims: list[Profile]) -> list[E]:
    """Scripted steps per spec §4 table. `tp` marks takeover-point candidates (earliest one wins)."""
    rng = random.Random(c["id"])  # fixed per campaign, independent of --seed
    cid, kind, day0 = c["id"], c["type"], DAY1 + timedelta(days=c["day"] - 1)
    attack = kind != "decoy_travel"
    out: list[E] = []

    def ip() -> str:
        return f"{infra['ip_prefix']}.{rng.randint(2, 254)}"

    def add(ts: datetime, type_: str, v: Profile, inf: dict[str, Any] | None, tp: bool = False,
            **payload: Any) -> None:
        e = _ev(ts, type_, v["user_id"], inf, ip() if inf else None, cid, attack, **payload)
        e["tp"] = tp
        out.append(e)

    def big(v: Profile) -> float:
        return round(max(rng.uniform(400, 900), float(v["avg_txn_amount"]) * rng.uniform(4, 8)), 2)

    for i, v in enumerate(victims):
        mule = f"pay_mule_{infra['device_fp']}_{cid}_{i}"
        h = hour if hour is not None else rng.choice(v["usual_login_hours"])
        if kind == "credential_stuffing":
            t = day0 + timedelta(hours=h, minutes=i * rng.randint(12, 30) + rng.randint(0, 9))
            for _ in range(rng.randint(4, 7)):
                add(t, "login", v, infra, success=False, is_attack_ip=True)
                t += timedelta(seconds=rng.randint(15, 50))
            add(t, "login", v, infra, success=True, is_attack_ip=True)
            add(t + timedelta(minutes=2), "device", v, infra, action="register", emulator=True)
            add(t + timedelta(minutes=5), "txn", v, infra, kind="payee_add", amount=0.0, payee_id=mule,
                payee_new=True)
            add(t + timedelta(minutes=rng.randint(7, 15)), "txn", v, infra, tp=True, kind="transfer",
                amount=big(v), payee_id=mule, payee_new=True)
        elif kind == "sim_swap":
            t = day0 + timedelta(hours=h, minutes=rng.randint(0, 30), seconds=rng.randint(0, 59))
            add(t, "support", v, None, kind="lost_phone", channel="phone", text=URGENT,
                contact_change=False, caller_matches_profile=False)
            add(t + timedelta(minutes=12), "support", v, None, kind="phone_change", channel="phone",
                text="Move my number to this new SIM immediately, I can't wait.", contact_change=True,
                caller_matches_profile=False)
            add(t + timedelta(minutes=25), "support", v, None, tp=True, kind="password_reset",
                channel="phone", text="Send the password reset code to my new number now.",
                contact_change=False, caller_matches_profile=False)
            t += timedelta(minutes=rng.randint(35, 50))
            add(t, "login", v, infra, success=True, is_attack_ip=False)
            add(t + timedelta(minutes=1), "device", v, infra, action="register", emulator=False)
            add(t + timedelta(minutes=8), "txn", v, infra, kind="transfer", amount=big(v), payee_id=mule,
                payee_new=True)
        elif kind == "low_and_slow":
            t = day0 + timedelta(hours=h, minutes=rng.randint(0, 50), seconds=rng.randint(0, 59))
            add(t, "login", v, infra, success=True, is_attack_ip=False)
            add(t + timedelta(minutes=1), "device", v, infra, action="register", emulator=False)
            add(t + timedelta(minutes=20), "txn", v, infra, kind="payment", amount=1.0, payee_id=mule,
                payee_new=True)
            t2 = min(t + timedelta(days=1), END - timedelta(minutes=rng.randint(30, 60)))  # "wait a day"
            add(t2, "login", v, infra, success=True, is_attack_ip=False)
            add(t2 + timedelta(minutes=6), "txn", v, infra, tp=True, kind="transfer", amount=big(v),
                payee_id=mule, payee_new=False)
        elif kind == "fraud_ring":
            t = day0 + timedelta(hours=h + i * 1.5, minutes=rng.randint(0, 40), seconds=rng.randint(0, 59))
            add(t, "login", v, infra, success=True, is_attack_ip=False)
            add(t + timedelta(minutes=1), "device", v, infra, action="register", emulator=False)
            add(t + timedelta(minutes=rng.randint(10, 25)), "txn", v, infra, tp=True, kind="transfer",
                amount=big(v), payee_id=f"pay_mule_{infra['device_fp']}", payee_new=True)
        elif kind == "decoy_travel":  # real user abroad on their own phone, normal spend
            own = {**infra, "ua_family": v["usual_ua_families"][0], "device_fp": v["known_devices"][0]}
            t = day0 + timedelta(hours=h, minutes=rng.randint(0, 50), seconds=rng.randint(0, 59))
            add(t, "login", v, own, success=True, is_attack_ip=False)
            add(t + timedelta(minutes=30), "txn", v, own, kind="payment",
                amount=round(v["avg_txn_amount"] * rng.uniform(0.5, 1.3), 2),
                payee_id=f"pay_{v['user_id']}_0", payee_new=False)
            add(t + timedelta(hours=5), "login", v, own, success=True, is_attack_ip=False)
        else:
            raise ValueError(f"unknown campaign type {kind!r} in {cid}")
    if attack:
        min((e for e in out if e["tp"]), key=lambda e: e["ts"])["truth"]["is_takeover_point"] = True
    for e in out:
        del e["tp"]
    return out


def campaigns(profiles: list[Profile], spec: list[dict[str, Any]]) -> list[E]:
    by_id = {c["id"]: c for c in spec}
    rng = random.Random("victims")
    # prefer users with real RBA takeover rows in their history ("built on real takeover rows where possible")
    pool = [p for p in profiles if p["known_devices"]]
    ato = [p for p in pool if p["rba_ato"]]
    rest = [p for p in pool if not p["rba_ato"]]
    rng.shuffle(ato)
    rng.shuffle(rest)
    pool = ato + rest
    out: list[E] = []
    for c in spec:
        root = by_id[c["returns_of"]] if c.get("returns_of") else c
        victims, pool = pool[: c["victims"]], pool[c["victims"] :]  # every campaign gets new victims
        out += _campaign_events(c, root["infra"], root.get("hour"), victims)
    return out


# ---------------------------------------------------------------- benign layers


def benign(logins: list[E], profiles: dict[str, Profile], counts: dict[str, int], seed: int) -> list[E]:
    rng = random.Random(seed)
    ok = [e for e in logins if e["payload"]["success"]]
    out: list[E] = []

    # device: first sighting of an unknown fingerprint = registration (UA shift); rest = refreshes
    seen: set[tuple[str, str]] = set()
    new_dev = []
    for e in ok:
        key = (e["user_id"], e["device_fp"])
        if e["device_fp"] not in profiles[e["user_id"]]["known_devices"] and key not in seen:
            new_dev.append(e)
        seen.add(key)
    n_dev = counts["device"]
    for e in new_dev[:n_dev]:
        out.append(_ev(e["ts"] + timedelta(seconds=rng.randint(30, 180)), "device", e["user_id"], e, e["ip"],
                       action="register", emulator=False))
    for e in rng.sample(ok, max(0, n_dev - len(new_dev))):
        out.append(_ev(e["ts"] + timedelta(seconds=rng.randint(5, 60)), "device", e["user_id"], e, e["ip"],
                       action="refresh", emulator=False))

    # txn: normal spend around each user's average, mostly to known payees, after one of their logins
    for e in rng.choices(ok, k=counts["txn"]):
        avg = profiles[e["user_id"]]["avg_txn_amount"]
        new = rng.random() < 0.04
        out.append(_ev(e["ts"] + timedelta(minutes=rng.randint(1, 40)), "txn", e["user_id"], e, e["ip"],
                       kind="payment",
                       amount=round(min(2.5 * avg, max(3.0, avg * rng.lognormvariate(0, 0.35))), 2),
                       payee_id=f"pay_{e['user_id']}_{rng.randint(4, 99) if new else rng.randint(0, 3)}",
                       payee_new=new))

    # support: calm templated tickets in business hours from the account holder
    users = sorted(profiles)
    for _ in range(counts["support"]):
        kind, text, change = rng.choices(BENIGN_SUPPORT, BENIGN_SUPPORT_WEIGHTS)[0]
        ts = DAY1 + timedelta(days=rng.randrange(5), hours=rng.randint(8, 19), minutes=rng.randrange(60))
        out.append(_ev(ts, "support", rng.choice(users), kind=kind, channel=rng.choice(["chat", "phone"]),
                       text=text, contact_change=change, caller_matches_profile=True))
    return out


def build(out_dir: Path = OUT_DIR, seed: int = 42, spec_path: Path = CAMPAIGNS_YAML) -> dict[str, int]:
    profiles = {p["user_id"]: p for p in _load_jsonl(out_dir / "profiles.jsonl")}
    logins = [
        _ev(_ts(r["ts"]), "login", r["user_id"], r, r["ip"], success=r["success"],
            is_attack_ip=r["is_attack_ip"], device_type=r["device_type"])
        for r in _load_jsonl(out_dir / "replay_logins.jsonl")
    ]
    spec = yaml.safe_load(spec_path.open())["campaigns"]
    planted = campaigns(sorted(profiles.values(), key=lambda p: p["user_id"]), spec)
    counts = {t: n - sum(e["type"] == t for e in planted) for t, n in TARGETS.items()}
    rows = logins + planted + benign(logins, profiles, counts, seed)
    rows.sort(key=lambda e: e["ts"])  # stable: ties keep generation order, so output is deterministic

    with (out_dir / "events.jsonl").open("w") as f:
        for i, r in enumerate(rows, 1):
            ev = Event(event_id=f"ev_{i:06d}", day=(r["ts"] - DAY1).days + 1, **r)
            f.write(ev.model_dump_json() + "\n")
    with (out_dir / "users.jsonl").open("w") as f:
        for p in profiles.values():
            f.write(UserProfile.model_validate(p).model_dump_json() + "\n")
    return {t: sum(r["type"] == t for r in rows) for t in ("login", "device", "txn", "support")} | {
        "total": len(rows), "campaign_events": len(planted)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=42)
    print(build(OUT_DIR, ap.parse_args().seed))


if __name__ == "__main__":
    main()
