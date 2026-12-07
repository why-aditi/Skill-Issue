import os

import pytest

# Pin the datapack prefix before any test module computes datapack names at import time. Otherwise the
# first `load_dotenv()` (api.db, MekoClient.from_env) sets MEKO_DATAPACK_PREFIX from .env mid-session,
# and names computed before and after it disagree (si-patterns vs dev-patterns). A value already in the
# shell environment wins, and load_dotenv never overrides it.
os.environ.setdefault("MEKO_DATAPACK_PREFIX", "si")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "live: hits the real Meko Cloud API (opt-in: MEKO_LIVE=1)")


@pytest.fixture(autouse=True)
def _fresh_case_analyst_caches() -> None:
    """The Case Analyst caches retrieval per run id; tests reuse run ids like "r1" across fake Mekos.
    The night shift remembers datapacks that ran out of saved test prompts."""
    from agents.case_analyst import clear_retrieval_caches
    from agents.selflearn import clear_verify_full

    clear_retrieval_caches()
    clear_verify_full()
