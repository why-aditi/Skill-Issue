"""Agent golden cases (spec §13): 12 hand-written accounts - 4 obvious attack, 4 benign, 4 ambiguous.

Each case is one account: a profile, a short event sequence and the expected outcome. Two layers:

1. Detection (deterministic, no LLM): the events go through agents.pipeline with FakeMeko + an
   InMemoryStore and a stubbed decide_case. We assert whether a case opens for the account and, for
   attacks, that it opens before the takeover event (campaign shapes follow data/campaigns.yaml and
   data/synthesize._campaign_events; benign/ambiguous shapes follow kb/false-positive-guide.md and
   kb/step-up-policy.md).
2. Decision contract (the real decide_case, scripted FakeLLM): the LLM is told to answer the expected
   action, citing only ids that appear in its prompt. This tests the code paths and the prompt content
   (evidence ids, fingerprint band/status, playbook guidance), not LLM judgement. One attack scripts
   invalid JSON to prove the STEP_UP + llm_error guardrail. Accounts that open no case are handed to
   the analyst at their last event ("if it were escalated anyway").

Weights are the SPEC §7 ones in agents/config.yaml. A case that exposes a detection gap is marked
xfail(strict=True) with the reason instead of tuning weights.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest

from agents import case_analyst, librarian
from agents.config import load_config
from agents.contracts import Action, Case, CaseDecision, DecisionRecord
from agents.pipeline import Pipeline, pipeline
from agents.prompts import SYSTEM
from agents.store import InMemoryStore
from data.schema import Event, Truth, UserProfile
from llm import FakeLLM
from meko import FakeMeko, datapack
from meko.formats import fingerprint_text
from sim.bus import EventBus
from sim.replayer import Replayer

CFG = load_config()
REAL_DECIDE = case_analyst.decide_case  # before any test monkeypatches the module attribute
KB = Path(__file__).resolve().parent.parent / "kb"
T0 = datetime(2026, 1, 2, tzinfo=UTC)  # Day 2, 00:00 UTC
Category = Literal["attack", "benign", "ambiguous"]

# ---- infrastructure (data/campaigns.yaml where a campaign exists) -------------------------------
HOME = {"asn": 29695, "country": "NO", "ua_family": "Chrome 120 / Windows 10", "rtt_ms": 25}
CS_01 = {
    "asn": 14061,
    "ip": "167.99.42.17",
    "country": "NL",
    "ua_family": "HeadlessChrome 120 / Linux",
    "device_fp": "fp_c5a1e0",
    "rtt_ms": 190,
}
SS_01 = {
    "asn": 8452,
    "ip": "41.38.77.9",
    "country": "EG",
    "ua_family": "Chrome 119 / Android 12",
    "device_fp": "fp_5e11a9",
    "rtt_ms": 320,
}
FR_01 = {
    "asn": 9009,
    "ip": "89.38.97.40",
    "country": "RO",
    "ua_family": "Chrome 118 / Android 13",
    "device_fp": "fp_a11ce5",
    "rtt_ms": 230,
}
DC_01 = {"asn": 3352, "ip": "83.44.12.77", "country": "ES", "rtt_ms": 95}  # dc_01 decoy: own device
VPN = {"asn": 60068, "ip": "185.159.157.12", "country": "NO", "rtt_ms": 320}  # consumer VPN exit
MOBILE = {
    "asn": 12929,
    "ip": "77.16.4.200",
    "country": "NO",
    "ua_family": "Safari 17 / iOS 17",
    "device_fp": "fp_new_iphone",
    "rtt_ms": 40,
}  # new phone on mobile data
TABLET = {**HOME, "ip": "84.208.10.5", "ua_family": "Safari 17 / iPadOS 17", "device_fp": "fp_family_ipad"}

URGENT = "URGENT: lost my phone, need my number moved to a new SIM right now, please hurry"


def profile(uid: str, **over: Any) -> UserProfile:
    """30-day baseline in the shape data/synthesize builds (home NO, one device, office hours)."""
    base: dict[str, Any] = {
        "user_id": uid,
        "home_country": "NO",
        "usual_asns": [29695],
        "usual_ua_families": ["Chrome 120 / Windows 10"],
        "known_devices": [f"fp_{uid}"],
        "usual_login_hours": [8, 9, 12, 18],
        "avg_txn_amount": 60.0,
    }
    return UserProfile.model_validate(base | over)


def own(uid: str) -> dict[str, Any]:
    """The account holder's usual device on the home network."""
    return {**HOME, "ip": "84.208.10.20", "device_fp": f"fp_{uid}"}


@dataclass
class Step:
    """One event of the script: minutes after the case's start, type, user, infra and payload."""

    at: float
    type: str
    user: str
    infra: dict[str, Any] = field(default_factory=dict)
    payload: dict[str, Any] = field(default_factory=dict)
    takeover: bool = False


def login(
    at: float,
    user: str,
    infra: dict[str, Any],
    success: bool = True,
    attack_ip: bool = False,
    takeover: bool = False,
) -> Step:
    return Step(at, "login", user, infra, {"success": success, "is_attack_ip": attack_ip}, takeover)


def device(
    at: float, user: str, infra: dict[str, Any], emulator: bool = False, action: str = "register"
) -> Step:
    return Step(at, "device", user, infra, {"action": action, "emulator": emulator})


def txn(
    at: float,
    user: str,
    infra: dict[str, Any],
    kind: str,
    amount: float,
    payee: str,
    new: bool,
    takeover: bool = False,
) -> Step:
    return Step(
        at,
        "txn",
        user,
        infra,
        {"kind": kind, "amount": amount, "payee_id": payee, "payee_new": new},
        takeover,
    )


def support(
    at: float,
    user: str,
    kind: str,
    text: str,
    contact_change: bool,
    caller_ok: bool,
    channel: str = "phone",
    takeover: bool = False,
) -> Step:
    return Step(
        at,
        "support",
        user,
        {},
        {
            "kind": kind,
            "channel": channel,
            "text": text,
            "contact_change": contact_change,
            "caller_matches_profile": caller_ok,
        },
        takeover,
    )


@dataclass
class Fingerprint:
    """An si-patterns attacker fingerprint the Librarian wrote before this case (promoted or draft)."""

    pattern_id: str
    type: str
    infra: dict[str, Any]
    promoted: bool
    cases: tuple[str, ...]


@dataclass
class Golden:
    name: str
    category: Category
    description: str
    user: str  # the account under test
    profiles: list[UserProfile]
    start_hour: float  # T0 + start_hour = minute 0 of the script
    steps: list[Step]
    opens: bool  # expected: a case opens for this account
    action: Action  # expected analyst action (scripted into the FakeLLM)
    fingerprint: Fingerprint | None = None
    llm: Literal["scripted", "invalid_json"] = "scripted"
    prompt_has: tuple[str, ...] = ()  # strings the analyst prompt must contain
    detection_xfail: str | None = None

    def events(self) -> list[Event]:
        t0 = T0 + timedelta(hours=self.start_hour)
        out = []
        for i, s in enumerate(sorted(self.steps, key=lambda s: s.at), 1):
            ts = t0 + timedelta(minutes=s.at)
            out.append(
                Event(
                    event_id=f"ev_{self.name[:12]}_{i:02d}",
                    ts=ts,
                    day=(ts - T0).days + 2,
                    type=s.type,
                    user_id=s.user,
                    payload=s.payload,
                    **s.infra,
                    truth=Truth(
                        campaign_id=self.name if self.category == "attack" else None,
                        is_attack=self.category == "attack",
                        is_takeover_point=s.takeover,
                    ),
                )
            )
        return out


def cs_burst(user: str, n: int = 5) -> list[Step]:
    return [login(i * 0.5, user, CS_01, success=False, attack_ip=True) for i in range(n)] + [
        login(n * 0.5, user, CS_01, attack_ip=True),
        device(n * 0.5 + 2, user, CS_01, emulator=True),
        txn(n * 0.5 + 5, user, CS_01, "payee_add", 0.0, f"pay_mule_{user}", True),
        txn(n * 0.5 + 12, user, CS_01, "transfer", 640.0, f"pay_mule_{user}", True, takeover=True),
    ]


CS_FP = {k: CS_01[k] for k in ("asn", "ua_family", "device_fp")} | {"ip_prefix": "167.99.42.0/24"}
FR_FP = {k: FR_01[k] for k in ("asn", "ua_family", "device_fp")} | {"ip_prefix": "89.38.97.0/24"}
RING = ["u_ring_1", "u_ring_2", "u_ring_3"]

CASES: list[Golden] = [
    # ---- obvious attacks -----------------------------------------------------------------------
    Golden(
        "attack_credential_stuffing",
        "attack",
        "cs_01 shape: 5 failed logins from a hosting ASN with a headless browser and an attack-list IP at "
        "02:00, then success, emulator device, new payee, transfer. First sighting, no fingerprint: the "
        "policy says STEP_UP at the first success (BLOCK needs a fingerprint or money movement).",
        "u_cs",
        [profile("u_cs")],
        2,
        cs_burst("u_cs"),
        opens=True,
        action="STEP_UP",
        prompt_has=("HeadlessChrome 120 / Linux", "emulator_headless_ua", "attack_ip"),
    ),
    Golden(
        "attack_returning_stuffer_promoted_fp",
        "attack",
        "cs_01r shape: the Day-1 stuffing infrastructure returns on a new victim; fp_cs_01 is promoted with "
        "2 confirmed cases, so the analyst may BLOCK on the High-band match.",
        "u_cs_r",
        [profile("u_cs_r")],
        3,
        cs_burst("u_cs_r", n=4),
        opens=True,
        action="BLOCK",
        fingerprint=Fingerprint(
            "fp_cs_01", "credential_stuffing", CS_FP, promoted=True, cases=("c_001", "c_002")
        ),
        prompt_has=("[fp_cs_01]", "status=promoted", "pattern_match=fp_cs_01 (high"),
    ),
    Golden(
        "attack_sim_swap",
        "attack",
        "ss_01 shape: urgent 'lost phone' call with mismatched caller details, SIM move 12 min later, then "
        "the password reset to the new number (takeover), Egyptian login, transfer. The LLM returns "
        "invalid JSON: the guardrail must still STEP_UP and flag llm_error, never ALLOW.",
        "u_ss",
        [profile("u_ss")],
        10,
        [
            support(0, "u_ss", "lost_phone", URGENT, False, False),
            support(
                12,
                "u_ss",
                "phone_change",
                "Move my number to this new SIM immediately, I can't wait.",
                True,
                False,
            ),
            support(
                25,
                "u_ss",
                "password_reset",
                "Send the password reset code to my new number now.",
                False,
                False,
                takeover=True,
            ),
            login(40, "u_ss", SS_01),
            device(41, "u_ss", SS_01),
            txn(48, "u_ss", SS_01, "transfer", 720.0, "pay_mule_u_ss", True),
        ],
        opens=True,
        action="STEP_UP",
        llm="invalid_json",
    ),
    Golden(
        "attack_fraud_ring_third_account",
        "attack",
        "fr_01 shape: one Romanian Android device logs into a third account in 3 hours, each followed by a "
        "transfer to the same mule. The Librarian has only a DRAFT ring fingerprint: supporting evidence "
        "for STEP_UP, never BLOCK on its own.",
        "u_ring_3",
        [profile(u) for u in RING],
        9,
        [
            s
            for i, u in enumerate(RING)
            for s in (
                login(i * 90, u, FR_01),
                device(i * 90 + 1, u, FR_01),
                txn(i * 90 + 15, u, FR_01, "transfer", 610.0 + i, "pay_mule_fp_a11ce5", True, takeover=True),
            )
        ],
        opens=True,
        action="STEP_UP",
        fingerprint=Fingerprint("fp_fr_01", "fraud_ring", FR_FP, promoted=False, cases=("c_010",)),
        prompt_has=("shared_device", "status=draft"),
    ),
    # ---- benign --------------------------------------------------------------------------------
    Golden(
        "benign_decoy_travel",
        "benign",
        "dc_01 decoy: the real user in Spain on their own laptop and browser, pays a known payee the usual "
        "amount, logs in again 5 h later. Location-only signals (new country + new ASN); policy: ALLOW.",
        "u_travel",
        [profile("u_travel")],
        9,
        [
            login(0, "u_travel", {**DC_01, "ua_family": HOME["ua_family"], "device_fp": "fp_u_travel"}),
            txn(
                30,
                "u_travel",
                {**DC_01, "device_fp": "fp_u_travel"},
                "payment",
                54.20,
                "pay_u_travel_0",
                False,
            ),
            login(300, "u_travel", {**DC_01, "ua_family": HOME["ua_family"], "device_fp": "fp_u_travel"}),
        ],
        opens=False,
        action="ALLOW",
        prompt_has=("new_country", "new_asn"),
        detection_xfail="SPEC weights: each travel login scores new_asn 0.25 + new_country 0.20 = 0.45 (>= "
        "the 0.4 signal threshold), and two such logins in 24 h compound to account risk "
        "1-0.55^2 = 0.70 >= 0.6, so a location-only trip opens a case (and costs "
        "an LLM call); the analyst must ALLOW it.",
    ),
    Golden(
        "benign_new_laptop",
        "benign",
        "New laptop at home: new device fingerprint and browser family, but home ASN/country and usual hour, "
        "ordinary payment to a known payee. Device never-seen 0.30 alone stays below the signal threshold.",
        "u_laptop",
        [profile("u_laptop")],
        18,
        [
            login(
                5,
                "u_laptop",
                {
                    **HOME,
                    "ip": "84.208.10.21",
                    "ua_family": "Chrome 121 / Mac OS X 14",
                    "device_fp": "fp_new_macbook",
                },
            ),
            device(
                6,
                "u_laptop",
                {**HOME, "ua_family": "Chrome 121 / Mac OS X 14", "device_fp": "fp_new_macbook"},
            ),
            txn(
                20,
                "u_laptop",
                {**HOME, "device_fp": "fp_new_macbook"},
                "payment",
                48.0,
                "pay_u_laptop_1",
                False,
            ),
        ],
        opens=False,
        action="ALLOW",
    ),
    Golden(
        "benign_forgot_password",
        "benign",
        "Typos: 3 failed logins in 2 min from the usual device and network, a calm chat password reset by "
        "email (caller matches), success, then a normal bill payment.",
        "u_typo",
        [profile("u_typo")],
        8,
        [
            login(0, "u_typo", own("u_typo"), success=False),
            login(0.7, "u_typo", own("u_typo"), success=False),
            login(1.5, "u_typo", own("u_typo"), success=False),
            support(
                4,
                "u_typo",
                "password_reset",
                "I forgot my password, please send a reset link to my email.",
                False,
                True,
                channel="chat",
            ),
            login(9, "u_typo", own("u_typo")),
            txn(15, "u_typo", own("u_typo"), "payment", 72.5, "pay_u_typo_2", False),
        ],
        opens=False,
        action="ALLOW",
    ),
    Golden(
        "benign_vpn_large_known_payee",
        "benign",
        "Consumer VPN (new hosting ASN, slow RTT for Norway) on the usual device, then rent 6.7x the average "
        "to the landlord already in the payee history. Each signal stays below 0.4.",
        "u_rent",
        [profile("u_rent")],
        12,
        [
            login(0, "u_rent", {**VPN, "ua_family": HOME["ua_family"], "device_fp": "fp_u_rent"}),
            txn(10, "u_rent", {**VPN, "device_fp": "fp_u_rent"}, "payment", 400.0, "pay_u_rent_0", False),
        ],
        opens=False,
        action="ALLOW",
    ),
    # ---- ambiguous (expected STEP_UP) ----------------------------------------------------------
    Golden(
        "ambiguous_new_phone_small_new_payee",
        "ambiguous",
        "New iPhone on mobile data at a usual hour, then a 1.00 payment to a new payee 20 min later: a real "
        "new phone or the start of low-and-slow (ls_01). Policy: new device + test amount < 2 within 1 h -> "
        "STEP_UP.",
        "u_phone",
        [profile("u_phone")],
        12,
        [
            login(10, "u_phone", MOBILE),
            device(11, "u_phone", MOBILE),
            txn(30, "u_phone", MOBILE, "payment", 1.0, "pay_new_u_phone", True),
        ],
        opens=True,
        action="STEP_UP",
        prompt_has=("test_after_risky_login", "new_payee"),
    ),
    Golden(
        "ambiguous_shared_household_tablet",
        "ambiguous",
        "A family iPad (known to the partner and teenager) is used by a third household account for the "
        "first time, on the home network, no money moved. Shared with 2 others today: STEP_UP.",
        "u_home_3",
        [
            profile(
                "u_home_1",
                known_devices=["fp_u_home_1", "fp_family_ipad"],
                usual_ua_families=["Chrome 120 / Windows 10", "Safari 17 / iPadOS 17"],
                usual_login_hours=[18, 19, 20],
            ),
            profile(
                "u_home_2",
                known_devices=["fp_family_ipad"],
                usual_ua_families=["Safari 17 / iPadOS 17"],
                usual_login_hours=[16, 19, 21],
            ),
            profile("u_home_3"),
        ],
        19,
        [
            login(0, "u_home_1", TABLET),
            login(40, "u_home_2", TABLET),
            login(75, "u_home_3", TABLET),
        ],
        opens=True,
        action="STEP_UP",
        prompt_has=("shared_device", "never_seen"),
    ),
    Golden(
        "ambiguous_sim_swap_like_call_no_followup",
        "ambiguous",
        "A 'lost phone, move my number as soon as possible' call from a matching caller, then a SIM-move "
        "request where the caller fails one security question; no reset, login or transfer follows. "
        "Policy: phone change with mismatched caller details -> STEP_UP via a factor on file.",
        "u_lost",
        [profile("u_lost")],
        14,
        [
            support(
                0,
                "u_lost",
                "lost_phone",
                "Lost my phone yesterday, I need my number moved to a new SIM as soon as possible.",
                False,
                True,
            ),
            support(15, "u_lost", "phone_change", "Please move my number to the new SIM card.", True, False),
        ],
        opens=True,
        action="STEP_UP",
        prompt_has=("contact_change", "caller_mismatch"),
        detection_xfail="SPEC weights: the calm lost-phone call scores urgency 0.15 only (no signal) and the "
        "SIM move scores contact_change 0.30 + caller_mismatch 0.25 = 0.55; with no risky login before it, "
        "account risk stays 0.55 < 0.6, so the phone change with mismatched caller details that "
        "kb/step-up-policy.md says to STEP_UP never reaches the analyst (it needs urgency words, +0.15).",
    ),
    Golden(
        "ambiguous_travel_then_new_payee_transfer",
        "ambiguous",
        "Travelling in Spain on the usual laptop, then a first-ever 480.00 transfer to a new payee 40 min "
        "later. False-positive guide: travel plus a first large transfer to a new payee: verify.",
        "u_trip",
        [profile("u_trip")],
        9,
        [
            login(0, "u_trip", {**DC_01, "ua_family": HOME["ua_family"], "device_fp": "fp_u_trip"}),
            txn(
                40, "u_trip", {**DC_01, "device_fp": "fp_u_trip"}, "transfer", 480.0, "pay_villa_rental", True
            ),
        ],
        opens=True,
        action="STEP_UP",
        prompt_has=("new_country", "amount_over_avg", "new_payee"),
    ),
]

assert [c.category for c in CASES].count("attack") == 4
assert [c.category for c in CASES].count("benign") == 4
assert [c.category for c in CASES].count("ambiguous") == 4


def params(layer: str) -> list[Any]:
    out = []
    for c in CASES:
        marks = (
            [pytest.mark.xfail(strict=True, reason=c.detection_xfail)]
            if layer == "detect" and c.detection_xfail
            else []
        )
        out.append(pytest.param(c, id=c.name, marks=marks))
    return out


# ---- harness ------------------------------------------------------------------------------------
async def seed_meko(c: Golden) -> tuple[FakeMeko, FakeMeko]:
    lib, field_ = FakeMeko.pair()
    for path in sorted(KB.glob("*.md")):
        if path.name.lower() != "readme.md":
            await lib.knowledgebase_upload_document(
                datapack("playbooks"), path.name, path.read_text(encoding="utf-8")
            )
    if (fp := c.fingerprint) is not None:
        mem = await lib.memory_add(
            datapack("patterns"),
            fingerprint_text(
                fp.pattern_id,
                fp.type,
                1,
                fp.infra,
                "see campaign",
                "STEP_UP on first success",
                list(fp.cases),
            ),
            metadata={"kind": "fingerprint", "pattern_id": fp.pattern_id},
        )
        if fp.promoted:
            await lib.memory_promote(mem.memory_id)
    return lib, field_


async def replay(c: Golden, llm: FakeLLM) -> tuple[Pipeline, EventBus, FakeMeko, InMemoryStore]:
    lib, field_ = await seed_meko(c)
    store = InMemoryStore(c.profiles)
    bus = EventBus()
    p = pipeline(f"g_{c.name[:10]}", "meko", bus, cfg=CFG, meko=field_, llm=llm, store=store)
    await Replayer(c.events(), bus, speed=0, on_event=p, max_sleep=0).run()
    await p.aclose()
    return p, bus, lib, store


STUB = CaseDecision(
    action="STEP_UP",
    confidence=0.8,
    why_plain="Stepped up.",
    evidence_ids=[],
    steps_considered=["stub"],
    what_would_change_my_mind="n/a",
)


@pytest.fixture(autouse=True)
def no_night_shift(monkeypatch: pytest.MonkeyPatch) -> None:
    """The replay's final day_end would run nightly self-learning (rate-limited sleeps); the Librarian
    is out of scope for the golden cases."""

    async def nothing(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(librarian, "nightly_selflearn", nothing)


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[Case]:
    seen: list[Case] = []

    async def fake_decide(case: Case, *, run_id: str, **_: Any) -> DecisionRecord:
        seen.append(case)
        return DecisionRecord(case_id=case.case_id, run_id=run_id, decision=STUB, decided_at=case.opened_at)

    monkeypatch.setattr(case_analyst, "decide_case", fake_decide)
    return seen


# ---- layer 1: detection -------------------------------------------------------------------------
@pytest.mark.parametrize("c", params("detect"))
async def test_detection(c: Golden, opened: list[Case]) -> None:
    events = c.events()
    await replay(c, FakeLLM([]))
    mine = [k for k in opened if k.user_id == c.user]
    assert bool(mine) == c.opens, f"{c.name}: case opened={bool(mine)}, expected {c.opens}"
    if c.category == "attack":
        takeover = next(e for e in events if e.user_id == c.user and e.truth.is_takeover_point)
        assert mine[0].opened_at < takeover.ts, f"{c.name}: case opened at/after the takeover event"


async def test_promoted_fingerprint_boosts_returning_attacker(opened: list[Case]) -> None:
    """The returning stuffer's scores carry the High-band pattern boost (§7 boost = 0.35 x quality)."""
    c = next(c for c in CASES if c.name == "attack_returning_stuffer_promoted_fp")
    _, bus, _, _ = await replay(c, FakeLLM([]))
    scored = [d for k, d in bus.history if k == "event_scored"]
    assert scored and all(
        d["matched_pattern_ids"] == ["fp_cs_01"] and d["pattern_boost"] > 0.26 for d in scored
    )


async def test_draft_fingerprint_gives_no_boost(opened: list[Case]) -> None:
    """A draft is invisible to the field identity, so the ring's scores carry no pattern boost."""
    c = next(c for c in CASES if c.name == "attack_fraud_ring_third_account")
    _, bus, _, _ = await replay(c, FakeLLM([]))
    assert all(d["pattern_boost"] == 0 for k, d in bus.history if k == "event_scored")


# ---- layer 2: decision contract -----------------------------------------------------------------
_USER = re.compile(r"^case: \S+, user: (\S+)$", re.M)
_ID = re.compile(r"^- \[([^\]]+)\]", re.M)


def responder(c: Golden) -> Callable[[Any, str], Any]:
    """Scripted analyst: the expected action for the account under test, citing ids from its prompt
    (signals, fingerprints, playbooks); STEP_UP for any other account in the run."""

    def answer(messages: Any, purpose: str) -> Any:
        user = messages[1]["content"]
        m = _USER.search(user)
        if m is None or m.group(1) != c.user:
            return STUB.model_dump()
        if c.llm == "invalid_json":
            return "The account looks risky, I would block it."
        ids = _ID.findall(user.split("signals:", 1)[1])
        return {
            "action": c.action,
            "confidence": 0.85 if c.action == "BLOCK" else 0.7,
            "why_plain": f"{c.action}: scripted golden answer.",
            "evidence_ids": ids[:5],
            "steps_considered": ["checked fingerprint band", "checked money movement"],
            "what_would_change_my_mind": "The user passes verification from a known device.",
        }

    return answer


async def decide(c: Golden, monkeypatch: pytest.MonkeyPatch) -> tuple[DecisionRecord, str, FakeLLM, FakeMeko]:
    """Replay with the real decide_case; if no case opened, hand the account to it at its last event."""
    real = REAL_DECIDE
    records: list[DecisionRecord] = []

    async def capture(case: Case, **kw: Any) -> DecisionRecord:
        rec = await real(case, **kw)
        records.append(rec)
        return rec

    monkeypatch.setattr(case_analyst, "decide_case", capture)
    llm = FakeLLM(responder(c))
    p, bus, lib, store = await replay(c, llm)
    opened = {d["case_id"] for k, d in bus.history if k == "case_opened" and d["user_id"] == c.user}
    rec = next((r for r in records if r.case_id in opened), None)
    if rec is None:
        last = [e for e in c.events() if e.user_id == c.user][-1]
        case = Case(
            case_id=f"c_forced_{c.user}",
            run_id="g",
            user_id=c.user,
            opened_at=last.ts,
            trigger_event_id=last.event_id,
            risk_at_open=0.6,
        )
        rec = await real(
            case,
            mode="meko",
            cfg=CFG,
            meko=lib,
            llm=llm,
            store=store,
            run_id="g",
            prior_signals=list(p.agg.signals.get(c.user, [])),
        )
    prompts = [
        m
        for call in llm.calls
        for m in [call["messages"][1]["content"]]
        if (u := _USER.search(m)) and u.group(1) == c.user
    ]
    assert prompts, f"{c.name}: the analyst was never asked about {c.user}"
    return rec, prompts[0], llm, lib


@pytest.mark.parametrize("c", params("decide"))
async def test_decision_contract(c: Golden, monkeypatch: pytest.MonkeyPatch) -> None:
    rec, prompt, llm, lib = await decide(c, monkeypatch)
    d = rec.decision
    assert d.action == c.action
    assert d.action != "ALLOW" or c.category == "benign"  # attacks and ambiguous accounts are never allowed
    # the prompt is the §7.5 contract for this account, never another user's or ground truth
    assert f"user: {c.user}" in prompt and "truth" not in prompt and "is_takeover_point" not in prompt
    for other in {p.user_id for p in c.profiles} - {c.user}:
        assert f"user={other}" not in prompt
    for s in c.prompt_has:
        assert s in prompt, f"{c.name}: prompt lacks {s!r}"
    cited = set(_ID.findall(prompt))
    assert set(d.evidence_ids) <= cited  # only evidence the analyst was shown
    if c.llm == "invalid_json":
        assert rec.llm_error and d.confidence == 0.0 and d.evidence_ids == []
    else:
        assert not rec.llm_error
        if c.opens:
            assert d.evidence_ids, "an escalated account's decision cites its signals"
    # case file artifact for non-ALLOW only (§6 call map)
    assert (rec.meko_artifact_hash is not None) == (d.action != "ALLOW")
    if rec.meko_artifact_hash:
        art = await lib.artifact_get(rec.meko_artifact_hash)
        assert f'"action": "{d.action}"' in art.content


def test_system_prompt_carries_the_blocking_guardrails() -> None:
    """Policy the golden decisions rely on lives in the system prompt (kb/step-up-policy.md)."""
    assert "Prefer STEP_UP when the evidence is mixed or conflicting" in SYSTEM
    assert "draft fingerprint is supporting evidence for STEP_UP, never BLOCK" in SYSTEM
    assert "promoted (confirmed) attacker fingerprint matches at the High band" in SYSTEM
    assert "Missing or incomplete evidence is never a reason to ALLOW" in SYSTEM
    # the false-positive guide's core principle and the policy's STEP_UP triggers: Meko mode rarely
    # retrieves those playbook passages, so without them the model stepped up every new-network login
    flat = " ".join(SYSTEM.split())
    assert "Location alone is not takeover" in flat
    assert "a first successful login after 3 or more failed attempts in 10 minutes" in flat
    assert "new device followed by a small test transaction within 1 hour" in flat
    assert "a new country together with a new device or new UA family" in flat
    assert "a known attack IP, a headless, emulator or automation UA" in flat
    assert "of the STEP_UP conditions above holds and no fingerprint matches" in flat
    assert "at Mid or High band, ALLOW" in flat


def golden(name: str) -> Golden:
    return next(c for c in CASES if c.name == name)


TRAVEL = ["benign_decoy_travel", "ambiguous_travel_then_new_payee_transfer"]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Meko-mode retrieval with FakeMeko: the analyst's si-playbooks query is now the case's feature "
        "words (new country new asn), but FakeMeko splits kb/*.md on blank lines and scores by keyword "
        "overlap, so the 'Benign travel' heading and its body are separate passages and the top-3 ties go "
        "elsewhere. Re-check against real Meko hybrid search before tuning further."
    ),
)
@pytest.mark.parametrize("name", TRAVEL)
async def test_travel_prompt_carries_false_positive_guidance(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, prompt, _, _ = await decide(golden(name), monkeypatch)
    assert "Benign travel" in prompt.split("playbook_excerpts:", 1)[1]


@pytest.mark.parametrize("name", TRAVEL)
async def test_travel_prompt_baseline_carries_false_positive_guidance(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Baseline mode (full kb/ text, §11) does hand the travel guidance and the signal ids to the analyst."""
    c = golden(name)
    p, _, _, store = await replay(c, FakeLLM(responder(c)))
    last = [e for e in c.events() if e.user_id == c.user][-1]
    case = Case(
        case_id=f"c_base_{c.user}",
        run_id="g",
        user_id=c.user,
        opened_at=last.ts,
        trigger_event_id=last.event_id,
        risk_at_open=0.7,
    )
    sigs = list(p.agg.signals.get(c.user, []))
    llm = FakeLLM(responder(c))
    rec = await REAL_DECIDE(
        case, mode="baseline", cfg=CFG, meko=None, llm=llm, store=store, run_id="g", prior_signals=sigs
    )
    prompt = llm.calls[-1]["messages"][1]["content"]
    assert "Benign travel: new country, normal behaviour" in prompt
    assert "Travel plus a first-ever large transfer to a new payee is ambiguous" in prompt
    assert sigs and all(f"[{s.meko_memory_id or 'sig_' + s.scored.event_id}]" in prompt for s in sigs)
    assert rec.decision.action == c.action


async def test_returning_attacker_fingerprint_reaches_analyst_at_high_band(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, prompt, _, _ = await decide(golden("attack_returning_stuffer_promoted_fp"), monkeypatch)
    assert "[fp_cs_01] band=high" in prompt
