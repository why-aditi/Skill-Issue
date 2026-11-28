"""Sample the RBA login dataset (spec §4) into data/out: 30-day history, 5-day replay logins, user profiles.

Falls back to an RBA-shaped synthetic population when the 1.1 GB CSV is absent, so `make data` always works.
Usage: python -m data.sample_rba
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import random
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from data.schema import UserProfile

SEED = 42
N_USERS, N_ATO_USERS = 300, 30
MIN_LOGINS = 30  # normal users need ~a login a day for a 30-day baseline
REPLAY_TARGET = 1000  # + ~95 campaign logins from synthesize.py ≈ 1,100
DAY1 = datetime(2026, 1, 1, tzinfo=UTC)
OUT_DIR = Path("data/out")

Row = dict[str, str]
Rows = Callable[[], Iterable[Row]]


def _csv_rows(path: Path) -> Rows:
    def rows() -> Iterator[Row]:
        with path.open(newline="", encoding="utf-8") as f:
            yield from csv.DictReader(f)  # streams line by line; never loads the file

    return rows


def _truthy(v: str) -> bool:
    return v.strip().lower() in ("true", "1")


def _major(s: str) -> str:
    """'Chrome 79.0.3945' -> 'Chrome 79'; 'Mac OS X 10.14.6' -> 'Mac OS X 10'."""
    m = re.match(r"^(.*?\d+)", s.strip())
    return m.group(1) if m else s.strip()


def _normalize(r: Row) -> dict[str, Any]:
    rtt = r.get("Round-Trip Time [ms]", "").strip()
    uid = r["User ID"]
    return {
        "rba_user": uid,
        "ts": datetime.fromisoformat(r["Login Timestamp"]).replace(tzinfo=UTC, microsecond=0),
        "ip": r["IP Address"],
        "asn": int(r["ASN"]),
        "country": r["Country"],
        "ua_family": f"{_major(r['Browser Name and Version'])} / {_major(r['OS Name and Version'])}",
        "device_fp": "fp_"
        + hashlib.sha1(f"{uid}|{r['User Agent String']}|{r['Device Type']}".encode()).hexdigest()[:6],
        "device_type": r["Device Type"],
        "rtt_ms": int(float(rtt)) if rtt else None,
        "success": _truthy(r["Login Successful"]),
        "is_attack_ip": _truthy(r["Is Attack IP"]),
        "is_ato": _truthy(r["Is Account Takeover"]),
    }


def _select_users(rows: Rows, rng: random.Random) -> set[str]:
    """Pass 1: every takeover user + random normal users with enough logins for a real baseline.
    Most RBA users log in once or twice, so uniform sampling gives empty profiles."""
    ato: set[str] = set()
    counts: Counter[str] = Counter()
    for r in rows():
        counts[r["User ID"]] += 1
        if _truthy(r["Is Account Takeover"]):
            ato.add(r["User ID"])
    picked_ato = set(rng.sample(sorted(ato), min(N_ATO_USERS, len(ato))))
    active = sorted(u for u, c in counts.items() if c >= MIN_LOGINS and u not in ato)
    return picked_ato | set(rng.sample(active, min(N_USERS - len(picked_ato), len(active))))


def _synthetic_rows(rng: random.Random) -> list[Row]:
    """RBA-shaped population (600 users, 60 with takeover rows) with the same columns as the real CSV."""
    asns = {
        "NO": [2119, 29695, 41164, 12929, 39832, 15659],
        "SE": [3301, 1257, 8473],
        "DK": [3292, 9158],
        "DE": [3320, 6805],
        "US": [7922, 7018],
    }
    countries, cweights = list(asns), [80, 7, 5, 4, 4]
    clients = [  # browser, versions, os, device type
        ("Chrome", [118, 119, 120], "Windows 10", "desktop"),
        ("Chrome", [118, 119, 120], "Android 13", "mobile"),
        ("Firefox", [118, 119, 120], "Windows 11", "desktop"),
        ("Safari", [16, 17], "iOS 17", "mobile"),
        ("Safari", [16, 17], "Mac OS X 10", "desktop"),
        ("Edge", [118, 119], "Windows 10", "desktop"),
    ]
    out: list[Row] = []

    def row(uid: str, ts: datetime, country: str, asn: int, client: tuple[str, int, str, str], ok: bool,
            attack: bool = False, ato: bool = False) -> Row:
        b, v, os_, dt = client
        ip = f"{asn % 200 + 10}.{asn % 97}.{rng.randrange(256)}.{rng.randrange(1, 255)}"
        rtt = max(5, int(rng.gauss(60 if country == "NO" else 140, 20)))
        return {
            "Login Timestamp": ts.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3], "User ID": uid, "IP Address": ip,
            "Country": country, "ASN": str(asn), "User Agent String": f"Mozilla/5.0 ({os_}) {b}/{v}.0",
            "Browser Name and Version": f"{b} {v}.0.0", "OS Name and Version": os_, "Device Type": dt,
            "Round-Trip Time [ms]": str(rtt) if rng.random() > 0.1 else "",
            "Login Successful": str(ok), "Is Attack IP": str(attack), "Is Account Takeover": str(ato),
        }

    for n in range(600):
        uid = str(rng.randrange(-(2**62), 2**62))
        country = rng.choices(countries, cweights)[0]
        home_asns = rng.sample(asns[country], min(2, len(asns[country])))
        devices = []
        for b, vs, os_, dt in rng.sample(clients, rng.choice([1, 1, 2])):
            devices.append((b, rng.choice(vs[:-1]), os_, dt))
        upgrade_at = rng.uniform(0, 40) if rng.random() < 0.15 else 99.0  # browser update -> new UA/device
        peak = rng.randint(7, 21)
        rate = rng.lognormvariate(math.log(0.68), 0.5)  # logins/day
        start = datetime(2020, 3, 1) + timedelta(days=rng.randint(0, 20))
        t = 0.0
        while (t := t + rng.expovariate(rate)) < 40:
            day = start + timedelta(days=int(t))
            hour = min(23, max(0, round(rng.gauss(peak, 2))))
            ts = day + timedelta(hours=hour, minutes=rng.randrange(60), seconds=rng.randrange(60))
            b, v, os_, dt = rng.choice(devices)
            client = (b, v + 1 if t > upgrade_at else v, os_, dt)
            c, a = country, rng.choices(home_asns, [85, 15][: len(home_asns)])[0]
            if rng.random() < 0.02:  # mobile roaming: an unseen ASN at home
                a = rng.choice(asns[country])
            if rng.random() < 0.005:  # rare travel
                c = rng.choice(countries)
                a = rng.choice(asns[c])
            if rng.random() < 0.03:  # fat-fingered password, retry a minute later
                out.append(row(uid, ts - timedelta(minutes=1), c, a, client, ok=False))
            out.append(row(uid, ts, c, a, client, ok=True))
        if n % 10 == 0:  # takeover user: attack burst early in their history (outside replay window)
            ts = start + timedelta(days=rng.randint(8, 20), hours=rng.randint(0, 5))
            attacker = ("Chrome", 99, "Linux", "desktop")
            for k in range(3):
                out.append(row(uid, ts + timedelta(seconds=20 * k), "RU", 9009, attacker, False, attack=True))
            out.append(row(uid, ts + timedelta(minutes=2), "RU", 9009, attacker, True, attack=True, ato=True))
    return out


def _profile(user_id: str, hist: list[dict[str, Any]], rng: random.Random) -> dict[str, Any]:
    clean = [h for h in hist if h["success"] and not h["is_attack_ip"] and not h["is_ato"]]
    p = UserProfile(
        user_id=user_id,
        home_country=Counter(h["country"] for h in clean).most_common(1)[0][0] if clean else None,
        usual_asns=[a for a, _ in Counter(h["asn"] for h in clean).most_common()],
        usual_ua_families=[u for u, _ in Counter(h["ua_family"] for h in clean).most_common()],
        known_devices=[d for d, _ in Counter(h["device_fp"] for h in clean).most_common()],
        usual_login_hours=sorted({h["ts"].hour for h in clean}),
        # RBA has no transactions: synthetic spend baseline, used by synthesize.py for normal txns
        avg_txn_amount=round(rng.lognormvariate(math.log(60), 0.6), 2),
    )
    return {**p.model_dump(), "rba_ato": any(h["is_ato"] for h in hist)}


def _dump(path: Path, records: Iterable[dict[str, Any]]) -> None:
    with path.open("w") as f:
        for r in records:
            f.write(json.dumps(r, default=lambda o: o.isoformat().replace("+00:00", "Z")) + "\n")


def build(out_dir: Path = OUT_DIR, csv_path: Path | None = None) -> dict[str, int]:
    rng = random.Random(SEED)
    if csv_path is not None and csv_path.exists():
        rows = _csv_rows(csv_path)
    else:
        print(f"WARNING: RBA CSV not found at {csv_path}; using RBA-shaped synthetic sample (seed {SEED}).")
        synthetic = _synthetic_rows(rng)
        rows = lambda: synthetic  # noqa: E731
    chosen = _select_users(rows, rng)
    by_user: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows():  # pass 2: only the chosen users' rows
        if r["User ID"] in chosen:
            by_user[r["User ID"]].append(_normalize(r))

    ids = rng.sample(range(1000, 10000), len(by_user))
    history, replay, profiles = [], [], []
    for rba_user, uid in zip(sorted(by_user), (f"u_{i}" for i in ids), strict=True):
        logins = sorted(by_user[rba_user], key=lambda h: h["ts"])
        # 5-day window around a random login that has 30 days of history behind it (anchoring on the
        # last login would pile everyone onto Day 5); midnight-aligned keeps time-of-day, order and gaps
        mature = [h for h in logins if h["ts"] >= logins[0]["ts"] + timedelta(days=30)] or logins[-1:]
        pivot = rng.choice(mature)["ts"].replace(hour=0, minute=0, second=0)
        w0 = pivot - timedelta(days=rng.randint(0, 4))
        hist = [h for h in logins if w0 - timedelta(days=30) <= h["ts"] < w0]
        # shortcut: real RBA takeover rows in the window are dropped; only planted campaigns carry truth
        win = [h for h in logins if w0 <= h["ts"] < w0 + timedelta(days=5) and not h["is_ato"]]
        for h in hist + win:
            h["user_id"] = uid
        history += hist
        replay += [{**h, "ts": DAY1 + (h["ts"] - w0)} for h in win]
        profiles.append(_profile(uid, hist, rng))

    if len(replay) > REPLAY_TARGET:  # thin uniformly; surviving rows keep their order and timestamps
        replay = [replay[i] for i in sorted(rng.sample(range(len(replay)), REPLAY_TARGET))]
    replay.sort(key=lambda h: (h["ts"], h["user_id"]))
    out_dir.mkdir(parents=True, exist_ok=True)
    drop = ("rba_user", "is_ato")
    _dump(out_dir / "history.jsonl", ({k: v for k, v in h.items() if k not in drop} for h in history))
    _dump(out_dir / "replay_logins.jsonl", ({k: v for k, v in h.items() if k not in drop} for h in replay))
    _dump(out_dir / "profiles.jsonl", profiles)
    return {"users": len(profiles), "ato_users": sum(p["rba_ato"] for p in profiles),
            "history": len(history), "replay": len(replay)}


def main() -> None:
    print(build(OUT_DIR, Path(os.getenv("RBA_CSV_PATH", "data/raw/rba-dataset.csv"))))


if __name__ == "__main__":
    main()
