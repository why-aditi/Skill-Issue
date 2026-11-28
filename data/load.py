"""Truncate + load data/out/{users,events}.jsonl into Postgres. Usage: python -m data.load"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import insert, text

from api.db import Base, EventRow, SessionLocal, User, engine
from data.schema import Event, UserProfile

OUT_DIR = Path("data/out")


def load(out_dir: Path = OUT_DIR) -> dict[str, int]:
    users = [UserProfile.model_validate_json(line).model_dump() for line in (out_dir / "users.jsonl").open()]
    events = [Event.model_validate_json(line).model_dump() for line in (out_dir / "events.jsonl").open()]
    Base.metadata.create_all(engine)  # no-op for existing tables; alembic owns real migrations
    with SessionLocal.begin() as s:
        # CASCADE also clears scores/cases/decisions that point at the old events
        s.execute(text("TRUNCATE events, users CASCADE"))
        s.execute(insert(User), users)
        s.execute(insert(EventRow), events)
    return {"users": len(users), "events": len(events)}


if __name__ == "__main__":
    print(load())
