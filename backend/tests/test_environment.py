"""Configuration contracts run without a developer dotenv or external services."""
import ast
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading

from dotenv import dotenv_values
import pytest

BACKEND = Path(__file__).resolve().parents[1]
FRONTEND = BACKEND.parent / "frontend"
EXAMPLE = BACKEND / ".env.example"
# Still parsed for compatibility, without a runtime consumer.
INTERNAL = {
    "OPTIMIZATION_DEFAULT_WALL_CLOCK_SECONDS", "SECONDARY_DEFAULT_HORIZON_HOURS",
    "SECONDARY_DEFAULT_THRESHOLD_KM", "SECONDARY_MIN_SEPARATION_KM",
    "STEP4_ASSESS_MAX_FINALISTS", "KB_RETRIEVAL_DEFAULT_TOP_K", "KB_RETRIEVAL_MAX_TOP_K",
}


def test_template_keys():
    keys = set()
    for path in (BACKEND / "app").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
                if ast.unparse(node.func) in {
                    "os.getenv", "os.environ.get", "_parse_int_env", "_parse_float_env",
                    "_parse_bool_env", "_parse_optional_utc_env",
                }:
                    keys.add(node.args[0].value)
    raw = EXAMPLE.read_text(encoding="utf8")
    active = re.findall(r"^(\w+)=", raw, re.M)
    assert len(active) == len(set(active))
    documented = set(re.findall(r"^(?:# )?(\w+)=", raw, re.M))
    assert documented == keys - INTERNAL
    assert keys - set(active) <= {
        "KESSLER_CACHE_DB_PATH", "KESSLER_DEMO_REFERENCE_TIME", "SIMULATION_ARCHIVED_DEMO_PATH",
        *(k for k in keys if k.startswith("KB_") and k.endswith(("_DIR", "_PATH"))),
    } | INTERNAL


@pytest.fixture
def clean_config(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    shutil.copy(BACKEND / "app/config.py", app)

    def run(**overrides):
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH", "TEMP", "TMP") if k in os.environ}
        return subprocess.run(
            [sys.executable, "-c", "import config as c, json; print(json.dumps({k:str(v) for k,v in vars(c).items() if k.isupper()}))"],
            cwd=app, env={**env, **overrides}, capture_output=True, text=True, timeout=15,
        )
    return run


def test_copy_matches_defaults_and_process_wins(tmp_path, clean_config):
    defaults = json.loads(clean_config().stdout)
    shutil.copy(EXAMPLE, tmp_path / ".env")
    copied = json.loads(clean_config().stdout)
    assert not {k for k in defaults if defaults[k] != copied[k]}
    assert copied["KESSLER_REQUIRE_AUTH"] == "False"
    assert not any(copied[k] for k in ("AI_API_KEY", "TELEGRAM_BOT_TOKEN", "KESSLER_DEMO_ACCESS_CODE"))
    assert copied["AI_ENABLED"] == "False"
    (tmp_path / ".env").write_text("REQUEST_TIMEOUT_SECONDS=12\nSENTINEL_ENABLED=no\n")
    actual = json.loads(clean_config(REQUEST_TIMEOUT_SECONDS="42").stdout)
    assert actual["REQUEST_TIMEOUT_SECONDS"] == "42"
    assert actual["SENTINEL_ENABLED"] == "False"


@pytest.mark.parametrize("key,value", [
    ("KESSLER_REQUIRE_AUTH", "1"), ("KESSLER_SKIP_PRELOAD", "maybe"), ("CACHE_DURATION_SECONDS", "7199"),
    ("REQUEST_TIMEOUT_SECONDS", ""), ("CATALOG_MAX_OBJECTS", "2001"),
    ("SENTINEL_SCAN_TIMEOUT_SECONDS", "nan"), ("SENTINEL_DEFAULT_HORIZON_HOURS", "48"),
    ("SENTINEL_DEFAULT_SCAN_INTERVAL_SECONDS", "86401"), ("SENTINEL_ALERT_RISK_LEVELS", "HIGH,TYPO"),
    ("KESSLER_CORS_ORIGINS", "https://example.org/path"), ("CELESTRAK_BASE_URL", "file:///tmp"),
    ("ORBIT_MAX_DURATION_HOURS", "2"), ("SENTINEL_DB_PATH", ""),
])
def test_invalid_config(clean_config, key, value):
    result = clean_config(**{key: value})
    assert result.returncode and key in result.stderr


def test_frontend_contract():
    values = dotenv_values(FRONTEND / ".env.example")
    source = (FRONTEND / "src/lib/env.ts").read_text()
    keys = set(re.findall(r"import\.meta\.env\.(VITE_\w+)", source))
    assert set(values) == keys
    assert len(re.findall(r"^VITE_\w+=", (FRONTEND / ".env.example").read_text(), re.M)) == len(keys)
    assert values["VITE_API_BASE_URL"] == ""
    assert "http://127.0.0.1:8000" in (FRONTEND / "vite.config.ts").read_text()
    backend = dotenv_values(EXAMPLE)
    assert "http://localhost:5173" in backend["KESSLER_CORS_ORIGINS"].split(",")
    for key, limit in [("POSITIONS_LIMIT", "POSITIONS_MAX_LIMIT"),
                       ("TRAJECTORY_HOURS", "MAX_DURATION_HOURS"),
                       ("TRAJECTORY_STEP_SECONDS", "MAX_STEP_SECONDS")]:
        assert 0 < int(values["VITE_DEFAULT_" + key]) <= int(backend["ORBIT_" + limit])


def test_sentinel_seed_once(tmp_path, monkeypatch):
    from app import config
    from app.services import sentinel_store
    monkeypatch.setattr(config, "SENTINEL_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(config, "SENTINEL_DEFAULT_SCAN_INTERVAL_SECONDS", 45)
    monkeypatch.setattr(config, "SENTINEL_ALERT_RISK_LEVELS", ("CRITICAL",))
    sentinel_store.init_sentinel_db()
    monkeypatch.setattr(config, "SENTINEL_ALERT_RISK_LEVELS", ("HIGH",))
    with sentinel_store.sentinel_transaction() as conn:
        row = conn.execute("SELECT * FROM sentinel_config").fetchone()
        assert row["frequency_preset"] == "custom" and row["scan_interval_seconds"] == 45
        assert json.loads(row["telegram_alert_levels_json"]) == ["CRITICAL"]


def test_invalid_saved_scan_cannot_report_success(tmp_path, monkeypatch):
    from app import config
    from app.services import sentinel_service as service
    from app.services.sentinel_store import sentinel_transaction
    monkeypatch.setattr(config, "SENTINEL_DB_PATH", str(tmp_path / "bad.db"))
    for name in ("_latest_encounters", "_worker_state", "_last_error"):
        monkeypatch.setattr(service, name, getattr(service, name))
    monkeypatch.setattr(service, "_stop_event", threading.Event())
    with sentinel_transaction() as conn:
        conn.execute("UPDATE sentinel_config SET horizon_hours=48")
    service._run_scan_cycle(manual=True)
    status = service.get_status()
    assert status.worker_health == "failed"
    assert not status.last_scan_complete
