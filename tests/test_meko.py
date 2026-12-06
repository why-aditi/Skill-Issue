import json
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
from meko.client import _decode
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
FP_QUERY = (
    "ATTACKER FINGERPRINT infrastructure: asn=64512 ua_family=HeadlessChrome/Linux ip_prefix=185.22.14.0/24"
)


async def test_datapack_names_resolve_to_ids_once() -> None:
    log = MemoryCallLog()
    lib, _ = FakeMeko.pair(logger=log)
    pid = await lib.datapack_id(PAT)
    assert pid == lib.backend.packs[PAT].datapack_id and await lib.datapack_id(pid) == pid
    await lib.datapack_id(SIG)
    assert [r.tool for r in log.records] == ["datapack_list"]  # cached for every name
    with pytest.raises(MekoToolError, match="datapack not found"):
        await lib.datapack_id("si-nope")


async def test_raw_tools_require_conversation_id_like_cloud() -> None:
    lib = FakeMeko("librarian")
    pid = await lib.datapack_id(PAT)
    with pytest.raises(MekoToolError, match="validation"):  # required in the tool schema
        await lib._call("memory_search", {"datapack_id": pid, "query": "x"})
    raw = await lib._call("datapack_list", {})  # optional in the schema, enforced by the tool
    assert set(raw) == {"result"}  # Cloud wraps every result as JSON text
    with pytest.raises(MekoToolError, match="conversation_id_required"):
        _decode("datapack_list", raw)


async def test_one_working_conversation_per_identity_and_run() -> None:
    backend = FakeMekoBackend()
    a, b = FakeMeko("librarian", backend), FakeMeko("librarian", backend)
    assert await a.working_conversation() == await b.working_conversation()  # session_id de-dup
    f = FakeMeko("field", backend)
    fc = await f.working_conversation()
    assert backend.conversations[fc]["datapack_id"] == backend.packs[SIG].datapack_id
    assert fc != await a.working_conversation()


async def test_memory_add_then_context_search_finds_it() -> None:
    lib, field = FakeMeko.pair()
    text = signal_text("u_4821", "login_sentinel", 3, 0.72, {"new_asn": 64512, "country": "RO"}, "6 failed")
    m = await field.memory_add(SIG, text, agent_id="login_sentinel", metadata={"user_id": "u_4821"})
    assert m.owner == "field" and not m.promoted and m.metadata == {"user_id": "u_4821"}
    # The Case Analyst (librarian = owner of si-signals) sees field-written signals in the fake by default.
    res = await lib.context_search("signals for user=u_4821 asn=64512", [SIG])
    h = res.hits[0]
    assert h.id == m.memory_id and h.source == "memory" and h.datapack == SIG
    assert h.metadata["user_id"] == "u_4821" and h.metadata["promoted"] is False
    assert res.match_quality == h.score and res.server_bands[SIG] == band(h.score)


async def test_owner_does_not_see_private_memories_when_modelled_like_cloud_docs() -> None:
    lib, field = FakeMeko.pair(FakeMekoBackend(owner_sees_private=False))
    await field.memory_add(SIG, "RISK SIGNAL user=u_1 asn=1")
    assert (await lib.context_search("RISK SIGNAL user=u_1 asn=1", [SIG])).hits == []


async def test_context_search_over_several_datapacks_merges_by_score() -> None:
    lib = FakeMeko("librarian")
    await lib.memory_add(PAT, "alpha beta gamma delta")
    await lib.memory_add(SIG, "alpha beta")
    res = await lib.context_search("alpha beta gamma delta", [SIG, PAT])
    assert [(h.datapack, h.score) for h in res.hits] == [(PAT, 1.0), (SIG, 0.5)]
    assert set(res.server_bands) == {SIG, PAT}


async def test_promote_moves_draft_into_shared_knowledge() -> None:
    lib, field = FakeMeko.pair()
    draft = await lib.memory_add(PAT, FP, agent_id="pattern_librarian", metadata={"pattern_id": "fp_cs02"})
    assert (await field.context_search(FP_QUERY, [PAT])).hits == []
    assert (await field.context_search(FP_QUERY, [PAT])).band == "none"
    with pytest.raises(MekoToolError):
        await field.memory_get_by_id(draft.memory_id, datapack=PAT)
    with pytest.raises(MekoPermissionError):  # contributors cannot promote, even their own
        await field.memory_promote((await field.memory_add(PAT, "field note")).memory_id)
    with pytest.raises(MekoToolError, match="not found"):
        await lib.memory_promote("00000000-0000-4000-8000-00000000dead", datapack=PAT)

    promoted = await lib.memory_promote(draft.memory_id)
    assert promoted.promoted_ids == [draft.memory_id]
    hit = (await field.context_search(FP_QUERY, [PAT])).hits[0]
    # Cloud returns it as a knowledge chunk; the client maps it back to the memory, metadata is gone.
    assert (hit.id, hit.source, hit.metadata["promoted"], band(hit.score)) == (
        draft.memory_id,
        "memory",
        True,
        "high",
    )
    assert "pattern_id" not in hit.metadata
    # Gone from the private store: not fetchable, not searchable, not mutable over MCP.
    with pytest.raises(MekoToolError, match="not_found"):
        await lib.memory_get_by_id(draft.memory_id)
    assert (await lib.memory_search(PAT, FP_QUERY)).memories == []
    with pytest.raises(MekoToolError, match="memory_is_promoted"):
        await lib.memory_update(draft.memory_id, FP + " (edited)")
    with pytest.raises(MekoToolError, match="memory_is_promoted"):
        await lib.memory_delete_by_id(draft.memory_id)
    page = await lib.memory_get_all(PAT, promoted=True)
    assert [m.memory_id for m in page.memories] == [draft.memory_id] and page.memories[0].promoted


async def test_contributors_do_not_see_each_others_private_memories() -> None:
    backend = FakeMekoBackend()
    lib, field = FakeMeko.pair(backend)
    backend.set_role("librarian", PAT, "contributor")
    await field.memory_add(PAT, "private field note asn=1")
    assert (await lib.memory_search(PAT, "asn=1")).memories == []


async def test_update_replaces_text_but_not_metadata_then_delete() -> None:
    lib, _ = FakeMeko.pair()
    m = await lib.memory_add(PAT, FP, metadata={"kind": "fingerprint", "confirmed_cases": 2})
    found = await lib.memory_search(PAT, "asn=64512 credential_stuffing")
    assert [x.memory_id for x in found.memories] == [m.memory_id]
    upd = await lib.memory_update(m.memory_id, FP + ", c_019")
    assert upd.updated and upd.text.endswith("c_019")
    got = await lib.memory_get_by_id(m.memory_id)
    assert got.text.endswith("c_019") and got.metadata["confirmed_cases"] == 2  # metadata is immutable
    assert (await lib.memory_delete_by_id(m.memory_id)).deleted
    with pytest.raises(MekoToolError, match="not_found"):
        await lib.memory_get_by_id(m.memory_id)


async def test_kb_upload_is_presigned_two_step_and_versions_by_content() -> None:
    lib = FakeMeko("librarian")
    doc = await lib.knowledgebase_upload_document(
        PLAY, "ato.md", "# ATO\n\nSTEP_UP on new ASN.\n\nBLOCK payee"
    )
    assert doc.document_id.endswith("/ato.md") and not doc.already_uploaded
    status = await lib.knowledgebase_document_status(PLAY, doc.document_id)
    assert (status.status, status.state, status.filename) == ("ready", "completed", "ato.md")
    res = await lib.context_search("new asn step_up", [PLAY], force_source="knowledge")
    hit = res.hits[0]
    assert hit.source == "knowledge" and hit.text == "STEP_UP on new ASN." and hit.document_id is not None

    again = await lib.knowledgebase_upload_document(
        PLAY, "ato.md", "# ATO\n\nSTEP_UP on new ASN.\n\nBLOCK payee"
    )
    assert again.already_uploaded and len(lib.backend.docs) == 1
    await lib.knowledgebase_upload_document(PLAY, "ato.md", "# ATO v2\n\nSTEP_UP on new ASN and country.")
    assert len(lib.backend.docs) == 2  # a changed file is a new document; the old one stays
    await lib.knowledgebase_delete_document(PLAY, hit.document_id)
    assert len(lib.backend.docs) == 1
    with pytest.raises(MekoPermissionError):  # contributors cannot write the knowledge base
        await FakeMeko("field", lib.backend).knowledgebase_upload_document(PLAY, "x.md", "x")


async def test_conversation_tokens_artifact_roundtrip() -> None:
    lib = FakeMeko("librarian")
    conv = await lib.conversation_create(OPS, "case c_011", metadata={"case_id": "c_011", "n": 1})
    added = await lib.conversation_add_message(
        conv.conversation_id,
        "step: decide",
        '{"action": "BLOCK"}',
        reasoning="r",
        plan="p",
        metadata={"step": 1},
    )
    assert added.conversation_id == conv.conversation_id and added.message_id
    usage = await lib.track_token_usage("groq/llama", 900, 120, conversation_id=conv.conversation_id)
    assert usage.recorded and lib.backend.token_usage[0]["total_tokens"] == 1020
    assert lib.backend.token_usage[0]["name"] == "LLM Response"
    # A fresh client (another process) finds it: si-ops + WORK_AGENT are the defaults.
    got = await FakeMeko("librarian", lib.backend).conversation_get(conv.conversation_id)
    assert got.metadata == {"case_id": "c_011", "n": 1}  # parsed from Cloud's Python-repr string
    m = got.messages[0]
    assert (m.input, m.output, m.plan, m.reasoning, m.metadata) == (
        "step: decide",
        '{"action": "BLOCK"}',  # Cloud returns JSON output as an object; re-serialised
        ["p"],
        "r",
        {"step": 1},
    )
    await lib.conversation_delete(conv.conversation_id)
    with pytest.raises(MekoToolError):
        await lib.conversation_get(conv.conversation_id)

    ref = await lib.artifact_put(OPS, "c_011.json", '{"case": "c_011"}')
    assert (
        ref.hash == (await lib.artifact_put(OPS, "copy.json", '{"case": "c_011"}')).hash
    )  # content-addressed
    art = await FakeMeko("librarian", lib.backend).artifact_get(ref.hash)  # default datapack: si-ops
    assert art.content == '{"case": "c_011"}' and art.name == "c_011.json"
    with pytest.raises(MekoToolError, match="ARTIFACT_NOT_FOUND"):
        await lib.artifact_get(ref.hash, datapack=SIG)


async def test_conversation_agent_must_match() -> None:
    lib = FakeMeko("librarian")
    conv = await lib.conversation_create(OPS, "t", agent_id="other_agent")
    fresh = FakeMeko("librarian", lib.backend)  # does not know the agent: defaults to WORK_AGENT
    with pytest.raises(MekoToolError, match="agent_id_mismatch"):
        await fresh.conversation_get(conv.conversation_id)


async def test_selflearning_loop_improves_after_gap_fill() -> None:
    lib = FakeMeko("librarian")
    q = "sim swap porting playbook"
    weak = await lib.context_search(q, [PAT, PLAY])
    assert weak.match_quality is None and weak.log_id is None  # Cloud does not return the log id
    await lib.context_search("vague query", [PLAY])  # < 4 words: a clarify_prompts to-do instead
    status = await lib.selflearning_status(PLAY, last=1)
    by_kind = {t.kind: t for t in status.todos}
    assert by_kind["add_context"].count == 1 and by_kind["clarify_prompts"].count == 1
    assert status.open_fixes == ["add_context", "clarify_prompts"]
    shortfalls = await lib.selflearning_shortfalls(PLAY, threshold=0.5)
    (e,) = shortfalls.entries
    assert (e.query, e.datapacks, e.reason, e.state) == (q, [PLAY], "nothing_matched", "open")
    await lib.knowledgebase_upload_document(PLAY, "sim.md", "SIM swap porting playbook: STEP_UP.")
    v = await lib.selflearning_verify(e.log_id)  # datapack remembered from the shortfall
    assert (v.verdict, v.outcome, v.score_after) == ("improved", "improved", 1.0) and v.test_prompt_id
    assert len((await lib.selflearning_query_log(PLAY)).entries) == 2  # verify does not log a search
    with pytest.raises(MekoPermissionError):
        await FakeMeko("field", lib.backend).selflearning_status(PLAY)


async def test_calls_logged_and_quota_metered() -> None:
    log = MemoryCallLog()
    lib, field = FakeMeko.pair(logger=log)
    await field.context_search("x", [PAT, SIG])
    conv = await lib.conversation_create(OPS, "t")
    await lib.conversation_add_message(conv.conversation_id, "in", "out")
    with pytest.raises(MekoToolError):
        await lib.memory_get_by_id("00000000-0000-4000-8000-00000000dead")
    assert [(r.tool, r.identity, r.datapack, r.ok) for r in log.records] == [
        ("datapack_list", "field", None, True),
        ("conversation_create", "field", SIG, True),  # field's working conversation
        ("context_search", "field", PAT, True),
        ("context_search", "field", SIG, True),  # one call per datapack
        ("datapack_list", "librarian", None, True),
        ("conversation_create", "librarian", OPS, True),
        ("conversation_add_message", "librarian", OPS, True),
        ("conversation_create", "librarian", OPS, True),  # working conversation, made lazily
        ("memory_get_by_id", "librarian", PAT, False),
    ]
    assert field.meter.snapshot() == {
        "librarian_retrievals": 10_000,
        "field_retrievals": 9_998,
        "conversation_writes": 999,  # conversation_create is not a metered write on Meko
    }


def test_decode_unwraps_results_and_classifies_errors() -> None:
    assert _decode("t", {"result": json.dumps({"a": 1})}) == {"a": 1}
    assert _decode("t", {"result": json.dumps(json.dumps([1]))}) == [1]  # JSON-in-JSON
    assert _decode("t", {"result": "plain text"}) == "plain text"
    with pytest.raises(MekoPermissionError):
        _decode("t", {"result": json.dumps({"error": "FORBIDDEN", "detail": "no", "status": 403})})
    with pytest.raises(MekoPermissionError):
        _decode("t", {"error": "read_only_access"})
    with pytest.raises(MekoTransientError):
        _decode("t", {"data": None, "error": {"code": "PAT_RATE_LIMITED", "message": "slow down"}})
    with pytest.raises(MekoToolError, match="not_found: gone"):
        _decode("t", {"error": "not_found", "detail": "gone"})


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


DP_ID = "533b8ee7-c510-46cd-8d9f-9f8db201a7a5"


class Flaky(MekoClient):
    """Real response shapes from Meko Cloud, with `failures` transient errors first."""

    BACKOFF_S = 0.0

    def __init__(self, failures: int) -> None:
        super().__init__(
            "field",
            "http://unused",
            None,
            logger=MemoryCallLog(),
            meter=QuotaMeter("cloud"),
            conversation_id="bdb961cecd7c4d08906c8ffc1578ffe8",
        )
        self.failures, self.calls = failures, 0
        self._dp_ids[PAT] = DP_ID

    async def _call(self, tool: str, args: dict[str, Any]) -> Any:
        self.calls += 1
        if self.calls <= self.failures:
            raise MekoTransientError("blip")
        assert args["datapack_id"] == DP_ID and args["conversation_id"]
        body = {
            "results": {
                "knowledge_base": [
                    {
                        "id": "a97ca66d-1be6-52c4-a6ad-b827fffe646e",
                        "chunk_text": "Section: ATO\n\nSTEP_UP on first login from a new SIM.",
                        "document_id": "ca124965-5618-4d62-8185-b8fef2d2d6b8",
                        "metadata_filters": {},
                        "distance": 0.1678862076787625,
                        "rerank_score": 0.9996401223905738,
                    }
                ],
                "memory": [
                    {
                        "id": "1d06643c-af6f-4656-aa95-51bc1506b3f7",
                        "memory": "ATTACKER FINGERPRINT fp_explore | asn=64999",
                        "metadata": {"kind": "fingerprint", "pattern_id": "fp_explore"},
                        "score": 0.3813320213629247,
                        "raw_similarity_score": 0.7312931104776556,
                        "agent_id": "pattern_librarian",
                    }
                ],
                "conversation": {"hits": [], "thread": []},
            },
            "match_quality": "high",
            "agent_hint": "Strong match: use these results to answer.",
        }
        return {"result": json.dumps(body)}


async def test_parses_real_context_search_shape_and_retries() -> None:
    c = Flaky(failures=2)
    res = await c.context_search("q", [PAT], limit=3)
    assert c.calls == 3 and res.server_bands == {PAT: "high"}
    kb, mem = res.hits
    assert (kb.source, kb.score, kb.document_id) == (
        "knowledge",
        0.8321,
        "ca124965-5618-4d62-8185-b8fef2d2d6b8",
    )
    # Memory hits are scored on raw similarity (what Meko bands on), not the fused rank score.
    assert (mem.source, mem.score, mem.rank_score) == ("memory", 0.7313, 0.3813320213629247)
    assert mem.metadata["pattern_id"] == "fp_explore" and res.match_quality == 0.8321
    assert isinstance(c.logger, MemoryCallLog) and c.logger.records[-1].match_quality == 0.8321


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


async def test_context_search_keeps_knowledge_hits_at_distance_one_or_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A KB hit's score is 1 - distance: a far passage scores 0 but is still a real result."""
    from meko.client import MekoClient

    c = MekoClient("librarian", "http://unused/mcp", None)

    async def ctx(dp: str | None, conversation_id: str | None = None) -> dict[str, Any]:
        return {"conversation_id": "c", "datapack_id": dp}

    async def request(tool: str, args: dict[str, Any], **kw: Any) -> Any:
        return {"results": {
            "memory": [{"id": "m0", "memory": "zero-score memory", "score": 0.0}],
            "knowledge_base": [
                {"id": "k1", "chunk_text": "near passage", "distance": 0.3},
                {"id": "k2", "chunk_text": "far passage", "distance": 1.2},
            ],
        }}

    monkeypatch.setattr(c, "_ctx", ctx)
    monkeypatch.setattr(c, "_request", request)
    res = await c.context_search("q", ["dev-playbooks"], force_source="knowledge")
    # the far KB passage is kept and ranked last; the 0-score memory is still dropped
    assert [h.id for h in res.hits] == ["k1", "k2"]
