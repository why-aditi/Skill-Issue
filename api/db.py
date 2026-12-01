"""Postgres data model (spec §5). Transactional state only; knowledge lives in Meko (store Meko IDs only)."""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

from dotenv import load_dotenv
from sqlalchemy import (
    ARRAY,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    create_engine,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

load_dotenv()
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://localhost:5432/skill_issue")


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    home_country: Mapped[str | None] = mapped_column(String)
    usual_asns: Mapped[list[int]] = mapped_column(ARRAY(Integer), default=list)
    usual_ua_families: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    known_devices: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    usual_login_hours: Mapped[list[int]] = mapped_column(ARRAY(Integer), default=list)
    avg_txn_amount: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EventRow(Base):
    __tablename__ = "events"
    event_id: Mapped[str] = mapped_column(String, primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    day: Mapped[int] = mapped_column(Integer)
    type: Mapped[str] = mapped_column(String)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id"))
    ip: Mapped[str | None] = mapped_column(String)
    asn: Mapped[int | None] = mapped_column(Integer)
    country: Mapped[str | None] = mapped_column(String)
    ua_family: Mapped[str | None] = mapped_column(String)
    device_fp: Mapped[str | None] = mapped_column(String)
    rtt_ms: Mapped[int | None] = mapped_column(Integer)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    truth: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    __table_args__ = (Index("ix_events_user_ts", "user_id", "ts"), Index("ix_events_day_ts", "day", "ts"))


class Run(Base):
    __tablename__ = "runs"
    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    mode: Mapped[str] = mapped_column(String)  # meko | baseline
    seed: Mapped[int] = mapped_column(Integer)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    git_sha: Mapped[str | None] = mapped_column(String)


class ScoreRow(Base):
    __tablename__ = "scores"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(ForeignKey("events.event_id"))
    agent: Mapped[str] = mapped_column(String)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.run_id"))
    base_score: Mapped[float] = mapped_column(Float)
    pattern_boost: Mapped[float] = mapped_column(Float, default=0.0)
    final_score: Mapped[float] = mapped_column(Float)
    features: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    matched_pattern_ids: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    __table_args__ = (Index("ix_scores_run_event", "run_id", "event_id"),)


class Case(Base):
    __tablename__ = "cases"
    case_id: Mapped[str] = mapped_column(String, primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.run_id"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id"))
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # simulated time
    trigger_event_id: Mapped[str] = mapped_column(ForeignKey("events.event_id"))
    risk_at_open: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String, default="open")  # open|decided|confirmed|dismissed
    __table_args__ = (Index("ix_cases_run_user", "run_id", "user_id"),)


class Decision(Base):
    __tablename__ = "decisions"
    decision_id: Mapped[str] = mapped_column(String, primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.case_id"))
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.run_id"))
    action: Mapped[str] = mapped_column(String)  # ALLOW | STEP_UP | BLOCK
    confidence: Mapped[float] = mapped_column(Float)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # simulated time
    meko_conversation_id: Mapped[str | None] = mapped_column(String)
    meko_artifact_hash: Mapped[str | None] = mapped_column(String)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    block_reason: Mapped[str | None] = mapped_column(String)  # BLOCK only: the policy rule that allowed it
    matched_pattern_ids: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)  # promoted, High band


class Pattern(Base):
    __tablename__ = "patterns"
    pattern_id: Mapped[str] = mapped_column(String, primary_key=True)
    meko_memory_id: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, default="draft")  # draft|approved|rejected|promoted
    source_case_ids: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    features: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    approved_by: Mapped[str | None] = mapped_column(String)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Metric(Base):
    __tablename__ = "metrics"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.run_id"))
    name: Mapped[str] = mapped_column(String)
    value: Mapped[float] = mapped_column(Float)
    day: Mapped[int | None] = mapped_column(Integer)


class LlmCall(Base):
    __tablename__ = "llm_calls"
    call_id: Mapped[str] = mapped_column(String, primary_key=True)
    run_id: Mapped[str | None] = mapped_column(String)
    agent: Mapped[str] = mapped_column(String)
    provider: Mapped[str] = mapped_column(String)
    model: Mapped[str] = mapped_column(String)
    prompt_hash: Mapped[str] = mapped_column(String)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    cache_hit: Mapped[bool] = mapped_column(Boolean, default=False)


class MekoCall(Base):
    __tablename__ = "meko_calls"
    call_id: Mapped[str] = mapped_column(String, primary_key=True)
    run_id: Mapped[str | None] = mapped_column(String)
    tool: Mapped[str] = mapped_column(String)
    datapack: Mapped[str | None] = mapped_column(String)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    match_quality: Mapped[float | None] = mapped_column(Float)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)


class SelfLearning(Base):
    """Librarian night-shift before/after scores (spec §6 step 4; /selflearning?day=)."""

    __tablename__ = "selflearning"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str | None] = mapped_column(String)
    day: Mapped[int] = mapped_column(Integer)
    query: Mapped[str] = mapped_column(Text)
    gap_kind: Mapped[str] = mapped_column(String)  # fingerprint | playbook
    score_before: Mapped[float] = mapped_column(Float)
    score_after: Mapped[float | None] = mapped_column(Float)
    verdict: Mapped[str | None] = mapped_column(String)  # improved | unchanged | ...


# Sessions in UTC so simulated times serialize as Z regardless of the host's timezone.
engine = create_engine(DATABASE_URL, pool_pre_ping=True, connect_args={"options": "-c timezone=utc"})
SessionLocal = sessionmaker(engine, expire_on_commit=False)
