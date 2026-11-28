"""Typed loader for agents/config.yaml (spec §7). `extra="forbid"` so a typo in the YAML fails loudly."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict

CONFIG_PATH = Path(__file__).with_name("config.yaml")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Thresholds(_Strict):
    signal_write: float
    case_open: float
    account_window_hours: int
    pattern_check_min_base: float


class PatternBoost(_Strict):
    high_band_min: float
    high_weight: float
    mid_band_min: float
    mid_weight: float


class PatternCache(_Strict):
    key_fields: list[str]
    ttl_sim_hours: int


class Datapacks(_Strict):
    signals: str
    patterns: str
    playbooks: str
    ops: str


class LoginSentinelCfg(_Strict):
    history_hours: int
    weights: dict[str, float]
    failed_attempts_min: int
    failed_window_min: int
    usual_hour_tolerance_h: int
    rtt_mismatch_ms: int


class DeviceCfg(_Strict):
    weights: dict[str, float]
    shared_min_other_users: int
    emulator_ua_markers: list[str]


class TransactionCfg(_Strict):
    weights: dict[str, float]
    amount_avg_multiple: float
    test_amount_max: float
    test_window_h: int
    payee_transfer_window_min: int
    credential_change_window_h: int


class SupportChannelCfg(_Strict):
    weights: dict[str, float]
    risky_login_window_h: int
    urgency_keywords: list[str]


class CaseAnalystCfg(_Strict):
    gather_hours: int
    query_top_features: int
    playbook_excerpts: int
    json_retries: int
    fallback_action: Literal["STEP_UP"]


class LibrarianCfg(_Strict):
    promote_min_cases: int
    promote_min_cases_with_attack_ip: int
    auto_approve_delay_sim_hours: int
    weak_search_max_score: float
    selflearn_replays_per_min: int


class AgentsConfig(_Strict):
    thresholds: Thresholds
    pattern_boost: PatternBoost
    pattern_cache: PatternCache
    datapacks: Datapacks
    login_sentinel: LoginSentinelCfg
    device: DeviceCfg
    transaction: TransactionCfg
    support_channel: SupportChannelCfg
    case_analyst: CaseAnalystCfg
    librarian: LibrarianCfg


def load_config(path: Path = CONFIG_PATH) -> AgentsConfig:
    return AgentsConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


@lru_cache(maxsize=1)
def get_config() -> AgentsConfig:
    """Process-wide config (default path)."""
    return load_config()
