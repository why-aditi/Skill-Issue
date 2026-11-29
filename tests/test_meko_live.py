"""Opt-in smoke test against the REAL Meko Cloud MCP API: `MEKO_LIVE=1 pytest tests/test_meko_live.py`.

Uses only MEKO_LIVE_API_KEY or MEKO_LIBRARIAN_API_KEY from .env, and only the dev-* datapacks (never si-*
or the default datapack); it never creates or deletes datapacks. It cleans up after itself, except:
- the promoted test memory: Meko cannot delete promoted memories over MCP (memory_is_promoted), so each
  run leaves one "SKILL-ISSUE LIVE SMOKE" memory in dev-patterns' shared knowledge (remove it in the
  Cloud UI, Learnings / Collective Memory);
- self-learning: the context_search calls stay in dev-patterns' search log (kept ~30 days).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from dotenv import dotenv_values

from meko import MekoClient, MekoToolError, MemoryCallLog, QuotaMeter, band
from meko.models import Document, SearchHit

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.getenv("MEKO_LIVE") != "1", reason="live Meko Cloud test: set MEKO_LIVE=1"),
]

SIG, PAT, PLAY, OPS = "dev-signals", "dev-patterns", "dev-playbooks", "dev-ops"
DEV = {SIG, PAT, PLAY, OPS}


class DevOnlyClient(MekoClient):
    """Refuses, before any network call, to touch a datapack outside DEV (safety net for this test)."""

    async def _request(self, tool: str, args: dict[str, Any], **kw: Any) -> Any:
        dp = kw.get("dp")
        dp_id = args.get("datapack_id")
        if (dp is not None and dp not in DEV) or (dp_id is not None and self._dp_names.get(dp_id) not in DEV):
            raise AssertionError(f"live test refused {tool} on non-dev datapack {dp or dp_id}")
        return await super()._request(tool, args, **kw)


def live_client(log: MemoryCallLog, monkeypatch: pytest.MonkeyPatch) -> MekoClient:
    env = {**dotenv_values(), **os.environ}
    key = env.get("MEKO_LIBRARIAN_API_KEY")
    if not key:
        pytest.skip("MEKO_LIBRARIAN_API_KEY not set")
    monkeypatch.setenv("MEKO_DATAPACK_PREFIX", "dev")  # every default datapack (si-ops, ...) -> dev-*
    url = env.get("MEKO_URL") or "https://mcp.mekodata.ai/mcp"
    return DevOnlyClient(
        "librarian",
        url,
        key,
        logger=log,
        meter=QuotaMeter("cloud"),
        run_id="live-smoke",
        work_datapack=OPS,
    )


async def until[T](
    check: Callable[[], Awaitable[T | None]], timeout_s: float = 120.0, every_s: float = 3.0
) -> T | None:
    """Poll an async `check` until it returns something truthy (or the timeout passes)."""
    deadline = time.monotonic() + timeout_s
    while True:
        out = await check()
        if out or time.monotonic() > deadline:
            return out
        await asyncio.sleep(every_s)


async def test_live_meko_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    log = MemoryCallLog()
    c = live_client(log, monkeypatch)
    tag = uuid.uuid4().hex[:8]
    report: dict[str, object] = {"tag": tag}
    try:
        # 1. datapack names -> ids
        ids = {name: await c.datapack_id(name) for name in (SIG, PAT, PLAY, OPS)}
        assert len(set(ids.values())) == 4
        report["datapack_ids"] = ids
        report["working_conversation"] = await c.working_conversation()

        # 2. memory: add -> context_search finds it -> update -> promote
        text = (
            f"SKILL-ISSUE LIVE SMOKE {tag} | ATTACKER FINGERPRINT fp_smoke_{tag} | type=live_smoke | "
            f"infrastructure: asn=6{int(tag, 16) % 100000:05d}, ua_family=SmokeBot{tag}/1.0"
        )
        mem = await c.memory_add(
            PAT, text, metadata={"kind": "live_smoke", "tag": tag}, agent_id="si_live_smoke"
        )
        query = f"live smoke attacker fingerprint SmokeBot{tag}"

        async def found() -> SearchHit | None:
            res = await c.context_search(query, [PAT], limit=5)
            return next((h for h in res.hits if h.id == mem.memory_id), None)

        hit = await until(found, 60)
        assert hit is not None, "memory_add -> context_search did not find the memory"
        assert hit.metadata["tag"] == tag and hit.source == "memory"
        report["search_hit"] = {"score": hit.score, "band": band(hit.score)}

        await c.memory_update(mem.memory_id, text + " | updated")
        got = await c.memory_get_by_id(mem.memory_id)
        assert got.text.endswith("| updated") and got.metadata["tag"] == tag  # metadata survives update

        promoted = await c.memory_promote(mem.memory_id)
        assert promoted.promoted_ids == [mem.memory_id]
        with pytest.raises(MekoToolError, match="not_found"):
            await c.memory_get_by_id(mem.memory_id)
        with pytest.raises(MekoToolError, match="memory_is_promoted"):
            await c.memory_delete_by_id(mem.memory_id)
        shared = await c.memory_get_all(PAT, promoted=True, page_size=100)
        assert mem.memory_id in [m.memory_id for m in shared.memories]
        res = await c.context_search(query, [PAT])
        report["promoted_visible_to_context_search"] = any(h.id == mem.memory_id for h in res.hits)

        # 3. a second memory, deleted (the full private lifecycle)
        tmp = await c.memory_add(
            SIG, f"SKILL-ISSUE LIVE SMOKE {tag} temporary signal", agent_id="si_live_smoke"
        )
        assert (await c.memory_delete_by_id(tmp.memory_id)).deleted

        # 4. artifact put + get in dev-ops
        body = json.dumps({"smoke": tag})
        ref = await c.artifact_put(OPS, f"smoke-{tag}.json", body)
        art = await c.artifact_get(ref.hash)
        assert art.content == body and art.name == f"smoke-{tag}.json"

        # 5. knowledge base: presigned upload -> poll -> search -> delete
        kb = f"# Live smoke {tag}\n\nZebra{tag} porting fraud: STEP_UP on first login from a new SIM.\n"
        doc = await c.knowledgebase_upload_document(PLAY, f"smoke-{tag}.md", kb)

        async def indexed() -> Document | None:
            st = await c.knowledgebase_document_status(PLAY, doc.document_id)
            return st if st.status != "processing" else None

        st = await until(indexed, 180, 5)
        assert st is not None and st.state == "completed", st
        report["kb_state"] = st.state
        kres = await c.context_search(
            f"zebra{tag} porting fraud playbook new SIM", [PLAY], force_source="knowledge"
        )
        khit = next((h for h in kres.hits if tag in h.text), None)
        assert khit is not None and khit.document_id
        report["kb_hit_score"] = khit.score
        await c.knowledgebase_delete_document(PLAY, khit.document_id)

        # 6. self-learning status + shortfalls; token usage on the working conversation
        status = await c.selflearning_status(PAT, last=1)
        assert status.todos
        report["selflearning_todos"] = {t.kind: (t.state, t.count) for t in status.todos}
        short = await c.selflearning_shortfalls(PAT, last=1)
        report["shortfalls"] = len(short.entries)
        usage = await c.track_token_usage("live-smoke-model", 12, 3, name="live smoke")
        assert usage.recorded
    finally:
        if c.conversation_id is not None:
            await c.conversation_delete(c.conversation_id)
        touched = {r.datapack for r in log.records if r.datapack is not None}
        assert touched <= DEV, f"touched non-dev datapacks: {touched - DEV}"
        report["calls"] = len(log.records)
        report["failed_calls"] = [r.tool for r in log.records if not r.ok]
        print("\nLIVE REPORT", json.dumps(report, indent=1, default=str))
