from typing import Any

import pytest

from meko import (
    FakeMeko,
    FakeMekoBackend,
    MekoClient,
    MekoPermissionError,
    MekoToolError,
    MekoTransientError,
    MemoryCallLog,
    QuotaExceededError,
    QuotaMeter,
    band,
    datapack,
)
from meko.formats import fingerprint_text, signal_text

SIG, PAT, PLAY, OPS = (datapack(k) for k in ("signals", "patterns", "playbooks", "ops"))

FP = fingerprint_text(
    "fp_cs02",
    "credential_stuffing",
    1,
    {"asn": 64512, "ip_prefix": "185.22.14.0/24", "ua_family": "HeadlessChrome/Linux"},
    "4-8 failed logins in <5 min, success, payee add within 20 min",
    "STEP_UP on first success from this infrastructure; BLOCK on payee add",
    ["c_011", "c_014"],
)


async def test_memory_add_then_context_search_finds_it() -> None:
    lib, field = FakeMeko.pair()
    text = signal_text("u_4821", "login_sentinel", 3, 0.72, {"new_asn": 64512, "country": "RO"}, "6 failed")
    m = await field.memory_add(SIG, text, agent_id="login_sentinel", metadata={"user_id": "u_4821"})
    assert m.owner == "field" and not m.promoted
    # The Case Analyst (librarian = owner of si-signals) sees field-written signals.
    res = await lib.context_search("signals for user=u_4821 asn=64512", [SIG])
    assert res.hits[0].id == m.memory_id and res.match_quality is not None and res.log_id


async def test_draft_visible_to_field_only_after_promote() -> None:
    lib, field = FakeMeko.pair()
    draft = await lib.memory_add(PAT, FP, agent_id="pattern_librarian")
    q = "asn=64512 ua_family=HeadlessChrome/Linux ip_prefix=185.22.14.0/24"
    assert (await field.context_search(q, [PAT])).hits == []
    assert (await field.context_search(q, [PAT])).band == "none"
    with pytest.raises(MekoToolError):
        await field.memory_get_by_id(draft.memory_id)
    with pytest.raises(MekoToolError):  # invisible to field, so not found
        await field.memory_promote(draft.memory_id)
    own = await field.memory_add(PAT, "field note")
    with pytest.raises(MekoPermissionError):  # contributors cannot promote, even their own
        await field.memory_promote(own.memory_id)
    promoted = await lib.memory_promote(draft.memory_id)
    assert promoted.promoted
    res = await field.context_search(q, [PAT])
    assert res.hits[0].id == draft.memory_id and res.band == "high"
    assert (await field.memory_get_by_id(draft.memory_id)).promoted


async def test_contributors_do_not_see_each_others_private_memories() -> None:
    backend = FakeMekoBackend()
    lib, field = FakeMeko.pair(backend)
    backend.set_role("librarian", PAT, "contributor")
    await field.memory_add(PAT, "private field note asn=1")
    assert (await lib.memory_search(PAT, "asn=1")).memories == []


async def test_librarian_update_delete_and_memory_search() -> None:
    lib, _ = FakeMeko.pair()
    m = await lib.memory_add(PAT, FP)
    found = await lib.memory_search(PAT, "asn=64512 credential_stuffing")
    assert [x.memory_id for x in found.memories] == [m.memory_id]
    upd = await lib.memory_update(m.memory_id, text=FP + ", c_019", metadata={"confirmed_cases": 3})
    assert upd.text.endswith("c_019") and upd.metadata["confirmed_cases"] == 3
    assert (await lib.memory_delete_by_id(m.memory_id)).deleted
    with pytest.raises(MekoToolError):
        await lib.memory_get_by_id(m.memory_id)


async def test_kb_conversation_tokens_artifact_roundtrip() -> None:
    lib = FakeMeko("librarian")
    doc = await lib.knowledgebase_upload_document(
        PLAY, "ato.md", "# ATO\n\nSTEP_UP on new ASN.\n\nBLOCK payee"
    )
    assert (await lib.knowledgebase_document_status(PLAY, doc.document_id)).status == "ready"
    res = await lib.context_search("new asn step_up", [PLAY], force_source="knowledge")
    assert res.hits[0].source == "knowledge" and res.hits[0].id == f"{doc.document_id}#1"

    conv = await lib.conversation_create(OPS, "case c_011", metadata={"case_id": "c_011"})
    await lib.conversation_add_message(conv.conversation_id, "assistant", "{}", reasoning="r", plan="p")
    usage = await lib.track_token_usage("groq/llama", 900, 120, conversation_id=conv.conversation_id)
    assert usage.input_tokens == 900 and lib.backend.token_usage[0]["conversation_id"] == conv.conversation_id
    got = await lib.conversation_get(conv.conversation_id)
    assert got.messages[0].plan == "p" and got.metadata["case_id"] == "c_011"

    ref = await lib.artifact_put(OPS, "c_011.json", '{"case": "c_011"}')
    art = await lib.artifact_get(ref.hash)
    assert art.content == '{"case": "c_011"}' and art.name == "c_011.json"


async def test_selflearning_loop_improves_after_gap_fill() -> None:
    lib = FakeMeko("librarian")
    q = "sim swap porting playbook"
    weak = await lib.context_search(q, [PAT, PLAY])
    assert weak.match_quality is None
    status = await lib.selflearning_status(PLAY)
    assert status.todos[0].kind == "add_context"
    shortfalls = await lib.selflearning_shortfalls(PLAY)
    assert [e.log_id for e in shortfalls.entries] == [weak.log_id]
    await lib.knowledgebase_upload_document(PLAY, "sim.md", "SIM swap porting playbook: STEP_UP.")
    assert weak.log_id is not None
    v = await lib.selflearning_verify(weak.log_id)
    assert v.verdict == "improved" and v.score_after == 1.0
    assert len((await lib.selflearning_query_log(PLAY)).entries) == 1  # verify does not log a new search


async def test_calls_logged_and_quota_metered() -> None:
    log = MemoryCallLog()
    lib, field = FakeMeko.pair(logger=log)
    await field.context_search("x", [PAT])
    await lib.conversation_create(OPS, "t")
    with pytest.raises(MekoToolError):
        await lib.memory_get_by_id("nope")
    assert [(r.tool, r.identity, r.datapack, r.ok) for r in log.records] == [
        ("context_search", "field", PAT, True),
        ("conversation_create", "librarian", OPS, True),
        ("memory_get_by_id", "librarian", None, False),
    ]
    assert field.meter.snapshot() == {
        "librarian_retrievals": 10_000,
        "field_retrievals": 9_999,
        "conversation_writes": 999,
    }


def test_quota_meter_local_and_budget() -> None:
    assert QuotaMeter("local").snapshot() == {
        "librarian_retrievals": None,
        "field_retrievals": None,
        "conversation_writes": None,
    }
    m = QuotaMeter("cloud", retrievals=500)
    m.check_run_budget("field", retrievals=400)
    with pytest.raises(QuotaExceededError):
        m.check_run_budget("field", retrievals=401)
    QuotaMeter("local").check_run_budget("field", retrievals=10**9)


def test_band_thresholds() -> None:
    assert [band(q) for q in (None, 0.0, 0.3, 0.5, 0.74, 0.75)] == [
        "none",
        "none",
        "low",
        "mid",
        "mid",
        "high",
    ]


class Flaky(MekoClient):
    BACKOFF_S = 0.0

    def __init__(self, failures: int) -> None:
        super().__init__("field", "http://unused", None, logger=MemoryCallLog(), meter=QuotaMeter("cloud"))
        self.failures, self.calls = failures, 0

    async def _call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        if self.calls <= self.failures:
            raise MekoTransientError("blip")
        return {"query": args["query"], "hits": [], "match_quality": None}


async def test_retries_transient_then_succeeds() -> None:
    c = Flaky(failures=2)
    res = await c.context_search("q", [PAT], limit=3)
    assert res.query == "q" and c.calls == 3


async def test_gives_up_after_retries_and_logs_failure() -> None:
    c = Flaky(failures=99)
    with pytest.raises(MekoTransientError):
        await c.context_search("q", [PAT])
    assert c.calls == MekoClient.RETRIES + 1
    assert isinstance(c.logger, MemoryCallLog) and c.logger.records[-1].ok is False
    assert c.meter.remaining("field", "retrievals") == 10_000


def test_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEKO_URL", "http://meko.test/mcp")
    monkeypatch.setenv("MEKO_FIELD_API_KEY", "fk")
    monkeypatch.setenv("MEKO_LIBRARIAN_API_KEY", "lk")
    f = MekoClient.from_env("field", logger=MemoryCallLog())
    lib = MekoClient.from_env("librarian", logger=MemoryCallLog())
    assert (f.url, f.api_key, lib.api_key) == ("http://meko.test/mcp", "fk", "lk")
