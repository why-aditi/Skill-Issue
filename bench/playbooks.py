"""Maintain a playbook datapack on Meko: test search, reset (delete every document), upload kb/.

    python -m bench.playbooks search --pack si-playbooks --key field
    python -m bench.playbooks reset  --pack si-playbooks --key field            # dry run: list only
    python -m bench.playbooks reset  --pack si-playbooks --key field --delete
    python -m bench.playbooks upload --pack si-playbooks --key field

Meko counts context_search per key for its lifetime, and a document can only be deleted by the id on a
search hit, so a reset costs searches: up to len(RESET_QUERIES) per round, a round per batch of deletes.
`--key` is the identity that searches (and uploads); `--delete-key` the one that deletes (default: the
same). A contributor got 0 hits on knowledge-base documents the pack's owner uploaded (Dec 2026), so
search with a key that owns the pack, or that uploaded the documents.
"""

from __future__ import annotations

import argparse
import asyncio
from typing import Any

from agents.librarian import upload_playbooks
from meko import MekoClient, datapack
from meko.models import Identity

RESET_QUERIES = (
    "account takeover typology",
    "false positive guide travel",
    "fraud ring shared infrastructure",
    "step-up policy when BLOCK is justified",
    "additional guidance self-learning",
)
MAX_ROUNDS = 6


async def search(client: MekoClient, pack: str, query: str, limit: int = 5) -> list[Any]:
    res = await client.context_search(query, [pack], force_source="knowledge", limit=limit)
    for h in res.hits:
        print(f"  {h.score:.2f} doc={h.document_id} {h.text[:70]!r}")
    print(f"{len(res.hits)} hits")
    return list(res.hits)


async def reset(searcher: MekoClient, deleter: MekoClient, pack: str, *, delete: bool) -> int:
    """Find documents with RESET_QUERIES and (with `delete`) delete them, round after round, until a round
    finds none. Returns how many documents were deleted (dry run: how many were found)."""
    total = 0
    for rnd in range(MAX_ROUNDS):
        docs: dict[str, str] = {}
        for q in RESET_QUERIES:
            res = await searcher.context_search(q, [pack], force_source="knowledge", limit=20)
            for h in res.hits:
                if h.document_id:
                    docs.setdefault(h.document_id, h.text[:60])
        print(f"round {rnd}: {len(docs)} documents")
        for d, t in docs.items():
            print(f"  {d} {t!r}")
        if not docs:
            return total
        if not delete:
            return len(docs)
        for d in docs:
            await deleter.knowledgebase_delete_document(pack, d)
        total += len(docs)
    print(f"stopped after {MAX_ROUNDS} rounds; run again to continue")
    return total


async def run(args: argparse.Namespace) -> None:
    key: Identity = args.key
    client = MekoClient.from_env(key)
    pack = args.pack or datapack("playbooks")
    if args.cmd == "search":
        await search(client, pack, args.query)
    elif args.cmd == "reset":
        deleter = client if (args.delete_key or key) == key else MekoClient.from_env(args.delete_key)
        await reset(client, deleter, pack, delete=args.delete)
    else:
        docs = await upload_playbooks(client, pack=pack)
        print(f"uploaded to {pack}: {[d.filename for d in docs]}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["search", "reset", "upload"])
    ap.add_argument("--pack", help="datapack name (default: <MEKO_DATAPACK_PREFIX>-playbooks)")
    ap.add_argument("--key", choices=["librarian", "field"], default="librarian",
                    help="identity that searches / uploads")
    ap.add_argument("--delete-key", choices=["librarian", "field"],
                    help="reset: identity that deletes (default: --key)")
    ap.add_argument("--delete", action="store_true", help="reset: delete what it finds (default: list only)")
    ap.add_argument("--query", default="When BLOCK is justified", help="search: the query")
    asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    main()
