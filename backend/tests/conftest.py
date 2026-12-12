"""Pytest session isolation for Kessler backend tests.

1. Copies the persisted SQLite catalog to a session temporary directory so tests
   never mutate ``backend/data/kessler_expanded_master.db``.
2. Restores ``collision_service`` executor state after tests whose ``TestClient``
   lifespan teardown invokes ``shutdown_collision_executor()``.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent
_MASTER_DB = _BACKEND_DIR / "data" / "kessler_expanded_master.db"
_BACKUP_DB = _BACKEND_DIR / "data" / "kessler_cache.db"

if "KESSLER_CACHE_DB_PATH" not in os.environ:
    _tmp_dir = tempfile.mkdtemp(prefix="kessler_pytest_db_")
    _src_db = _MASTER_DB if _MASTER_DB.is_file() else _BACKUP_DB
    _dst_db = Path(_tmp_dir) / _src_db.name
    if _src_db.is_file():
        shutil.copy2(_src_db, _dst_db)
    os.environ["KESSLER_CACHE_DB_PATH"] = str(_dst_db)
else:
    _tmp_dir = tempfile.mkdtemp(prefix="kessler_pytest_db_")

# Never inherit a paired database, access code or live bot from a developer shell.
os.environ["SENTINEL_DB_PATH"] = str(Path(_tmp_dir) / "sentinel_state.db")
os.environ["TELEGRAM_BOT_TOKEN"] = ""
os.environ["KESSLER_DEMO_ACCESS_CODE"] = ""
os.environ["KESSLER_REQUIRE_AUTH"] = "0"


@pytest.fixture(autouse=True)
def _block_live_telegram(monkeypatch):
    from app.services import telegram_service
    monkeypatch.setattr(telegram_service, "_api", lambda *_: pytest.fail("Mock Telegram transport required"))

os.environ.setdefault("STARLINK_SAMPLE_SIZE", "500")


@pytest.fixture(autouse=True)
def _restore_collision_executor_after_test():
    """Prevent TestClient lifespan shutdown from leaking _shutdown_flag across tests."""
    yield
    from app.services import collision_service

    if collision_service._shutdown_flag.is_set():
        collision_service.ensure_collision_executor()
