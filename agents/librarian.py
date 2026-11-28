"""Pattern Librarian (LLM, learns) - spec §7.6 and the §6 self-learning loop.

Trigger A (confirmed case): memory_search si-patterns for overlapping infrastructure -> match:
memory_update; no match: LLM drafts a §6 fingerprint, memory_add as private draft -> patterns row
(status draft) -> approve: memory_promote / reject: memory_delete_by_id. Benchmark mode
auto-approves ground-truth drafts after 2 h of event time.
Trigger B (end of simulated day): selflearning_status -> shortfalls -> fill gaps -> verify.

STUBS (Phase 1) except `can_promote`, which is the §7.6 guardrail as stated.
"""

from __future__ import annotations

from agents.config import AgentsConfig
from agents.contracts import Case, FingerprintDraft
from agents.ports import LLMPort, MekoPort


def can_promote(draft: FingerprintDraft, cfg: AgentsConfig) -> bool:
    """>= 2 confirmed cases, or 1 case plus an attack-IP flag (prevents one FP poisoning every agent)."""
    lib = cfg.librarian
    n = len(draft.evidence_case_ids)
    return n >= lib.promote_min_cases or (draft.attack_ip_flag and n >= lib.promote_min_cases_with_attack_ip)


async def on_confirmed_case(
    case: Case, meko: MekoPort, llm: LLMPort, cfg: AgentsConfig
) -> FingerprintDraft | None:
    """Trigger A. Returns the new/updated draft, or None if nothing was drafted. STUB."""
    return None


async def approve(pattern_id: str, meko_memory_id: str | None, meko: MekoPort) -> None:
    """memory_promote the draft so the field identity sees it. STUB."""


async def reject(pattern_id: str, meko_memory_id: str | None, meko: MekoPort) -> None:
    """memory_delete_by_id the draft. STUB."""


async def nightly_selflearn(
    day: int, meko: MekoPort, llm: LLMPort, cfg: AgentsConfig
) -> list[dict[str, object]]:
    """Trigger B: one row per gap {query, gap_kind, score_before, score_after, verdict}. STUB."""
    return []
