"""bench.playbooks: reset finds documents through search hits and deletes them round by round."""

from __future__ import annotations

import pytest

from agents import librarian
from agents.librarian import upload_playbooks
from bench.playbooks import reset, search
from meko import FakeMeko

PACK = "own-playbooks"


@pytest.fixture(autouse=True)
def fresh_playbooks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(librarian, "_playbooks", {})


async def test_upload_search_and_reset_on_a_pack_the_key_owns() -> None:
    lib, field = FakeMeko.pair()
    await field.datapack_create(PACK)
    assert await reset(field, field, PACK, delete=False) == 0  # empty pack
    docs = await upload_playbooks(field, pack=PACK)
    assert len(docs) == 4
    assert await search(field, PACK, "When BLOCK is justified")
    assert await reset(field, field, PACK, delete=False) == 4  # dry run deletes nothing
    assert len(field.backend.docs) == 4
    assert await reset(field, field, PACK, delete=True) == 4
    assert field.backend.docs == {}


async def test_reset_can_search_with_one_key_and_delete_with_another() -> None:
    lib, field = FakeMeko.pair()
    await upload_playbooks(lib)  # dev/si-playbooks, owned by the librarian
    pack = next(iter(lib.backend.docs.values()))["datapack_id"]
    name = next(p for p, v in lib.backend.packs.items() if v.datapack_id == pack)
    assert await reset(field, lib, name, delete=True) == 4
    assert lib.backend.docs == {}
