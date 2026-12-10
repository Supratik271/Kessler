"""
Automated security verification for Rs.0 public deployment
(Vercel Hobby + Cloudflare Quick Tunnel + localhost Ollama).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from app import config as app_config
from app import main as app_main


@pytest.fixture(autouse=True)
def _reset_limiter():
    app_main._reset_rate_limiter_for_testing()
    yield
    app_main._reset_rate_limiter_for_testing()


@pytest.mark.skipif(
    sys.platform == "win32" and os.getenv("KESSLER_RUN_ASGI_TESTS") != "1",
    reason="Windows sandbox blocks TestClient socketpair; run with KESSLER_RUN_ASGI_TESTS=1",
)
def test_demo_access_code_protection_and_exempt_routes(monkeypatch):
    client = TestClient(app_main.app)
    monkeypatch.setattr(app_config, "KESSLER_DEMO_ACCESS_CODE", "judge-demo-2026")

    # Protected /api/* endpoints reject missing or wrong code
    r_missing = client.get("/api/collisions/capabilities")
    assert r_missing.status_code == 401

    r_wrong = client.get(
        "/api/collisions/capabilities",
        headers={"X-Kessler-Demo-Code": "wrong-code"},
    )
    assert r_wrong.status_code == 401

    r_ai_missing = client.post("/api/ai/chat", json={"user_query": "hello"})
    assert r_ai_missing.status_code == 401

    # Correct code succeeds
    r_ok = client.get(
        "/api/collisions/capabilities",
        headers={"X-Kessler-Demo-Code": "judge-demo-2026"},
    )
    assert r_ok.status_code == 200

    # /health, /ready, and OPTIONS remain exempt from 401 demo-code auth
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code in (200, 503)
    assert client.options("/api/collisions/capabilities").status_code in (200, 204, 405)


@pytest.mark.skipif(
    sys.platform == "win32" and os.getenv("KESSLER_RUN_ASGI_TESTS") != "1",
    reason="Windows sandbox blocks TestClient socketpair; run with KESSLER_RUN_ASGI_TESTS=1",
)
def test_request_size_limit_rate_limit_and_force_refresh_lockdown(monkeypatch):
    client = TestClient(app_main.app)

    # 1. Request size limit (Content-Length) -> 413
    monkeypatch.setattr(app_config, "KESSLER_MAX_REQUEST_BODY_BYTES", 4096)
    oversized = {"user_query": "x" * 5000}
    r_413 = client.post("/api/ai/chat", json=oversized)
    assert r_413.status_code == 413

    # 2. Public force_refresh lockdown -> 403
    monkeypatch.setattr(app_config, "KESSLER_DISABLE_FORCE_REFRESH", True)
    r_403 = client.get("/api/satellites?force_refresh=true")
    assert r_403.status_code == 403

    # 3. Trusted proxy (TestClient peer 'testclient' added to trusted proxies) per-IP rate limit -> 429
    monkeypatch.setattr(app_config, "KESSLER_TRUSTED_PROXY_IPS", ("127.0.0.1", "::1", "testclient"))
    monkeypatch.setattr(app_config, "KESSLER_PUBLIC_RATE_LIMIT_PER_MINUTE", 3)
    hdr_a = {"CF-Connecting-IP": "203.0.113.10"}
    hdr_b = {"CF-Connecting-IP": "203.0.113.11"}
    for _ in range(3):
        assert client.get("/api/collisions/capabilities", headers=hdr_a).status_code == 200
    r_429 = client.get("/api/collisions/capabilities", headers=hdr_a)
    assert r_429.status_code == 429
    assert r_429.headers.get("retry-after") == "60"

    # Different client IP unaffected; /health exempt
    assert client.get("/api/collisions/capabilities", headers=hdr_b).status_code == 200
    assert client.get("/health", headers=hdr_a).status_code == 200


def test_chunked_streaming_body_limit_without_content_length(monkeypatch):
    """Verify PublicTunnelSecurityMiddleware rejects oversized chunked ASGI bodies mid-stream."""
    monkeypatch.setattr(app_config, "KESSLER_MAX_REQUEST_BODY_BYTES", 100)
    monkeypatch.setattr(app_config, "KESSLER_DEMO_ACCESS_CODE", "")

    async def dummy_app(scope, receive, send):
        while True:
            msg = await receive()
            if msg["type"] == "http.request" and not msg.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b'{"ok":true}'})

    mw = app_main.PublicTunnelSecurityMiddleware(dummy_app)
    chunks = [
        {"type": "http.request", "body": b"a" * 60, "more_body": True},
        {"type": "http.request", "body": b"b" * 60, "more_body": True},
        {"type": "http.request", "body": b"c" * 60, "more_body": False},
    ]
    idx = 0
    sent_messages = []

    async def fake_receive():
        nonlocal idx
        msg = chunks[idx]
        idx += 1
        return msg

    async def fake_send(msg):
        sent_messages.append(msg)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/ai/chat",
        "headers": [],
        "client": ("127.0.0.1", 54321),
    }
    asyncio.run(mw(scope, fake_receive, fake_send))

    assert sent_messages[0]["status"] == 413
    payload = json.loads(sent_messages[1]["body"].decode("utf-8"))
    assert "exceeds limit" in payload["detail"].lower()
    # Third chunk was never consumed because middleware aborted on chunk 2
    assert idx == 2


def test_untrusted_proxy_cannot_spoof_forwarded_ip_to_bypass_rate_limit(monkeypatch):
    """Spoofed CF-Connecting-IP / X-Forwarded-For from non-trusted peer must be ignored."""
    monkeypatch.setattr(app_config, "KESSLER_TRUSTED_PROXY_IPS", ("127.0.0.1", "::1"))
    monkeypatch.setattr(app_config, "KESSLER_PUBLIC_RATE_LIMIT_PER_MINUTE", 2)
    monkeypatch.setattr(app_config, "KESSLER_DEMO_ACCESS_CODE", "")

    async def ok_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b'{"ok":true}'})

    mw = app_main.PublicTunnelSecurityMiddleware(ok_app)

    def _call_from(peer_ip: str, spoofed_cf_ip: str) -> int:
        sent = []

        async def _recv():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(msg):
            sent.append(msg)

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/collisions/capabilities",
            "headers": [
                (b"cf-connecting-ip", spoofed_cf_ip.encode("ascii")),
                (b"x-forwarded-for", spoofed_cf_ip.encode("ascii")),
            ],
            "client": (peer_ip, 50000),
        }
        asyncio.run(mw(scope, _recv, _send))
        return sent[0]["status"]

    # Untrusted peer 198.51.100.77 rotating CF-Connecting-IP hits its own bucket on 3rd request
    assert _call_from("198.51.100.77", "10.0.0.1") == 200
    assert _call_from("198.51.100.77", "10.0.0.2") == 200
    assert _call_from("198.51.100.77", "10.0.0.3") == 429

    # Trusted proxy 127.0.0.1 forwarding distinct real client IPs gets separate buckets
    assert _call_from("127.0.0.1", "203.0.113.50") == 200
    assert _call_from("127.0.0.1", "203.0.113.51") == 200


@pytest.mark.skipif(
    sys.platform == "win32" and os.getenv("KESSLER_RUN_ASGI_TESTS") != "1",
    reason="Windows sandbox blocks TestClient socketpair; run with KESSLER_RUN_ASGI_TESTS=1",
)
def test_concurrent_requests_respect_rate_limit(monkeypatch):
    monkeypatch.setattr(app_config, "KESSLER_PUBLIC_RATE_LIMIT_PER_MINUTE", 5)
    monkeypatch.setattr(app_config, "KESSLER_TRUSTED_PROXY_IPS", ("127.0.0.1", "::1", "testclient"))
    client = TestClient(app_main.app)

    def _hit(_idx: int) -> int:
        return client.get(
            "/api/collisions/capabilities",
            headers={"CF-Connecting-IP": "198.51.100.200"},
        ).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(_hit, range(12)))

    assert statuses.count(200) == 5
    assert statuses.count(429) == 7


@pytest.mark.skipif(
    sys.platform == "win32" and os.getenv("KESSLER_RUN_ASGI_TESTS") != "1",
    reason="Windows sandbox blocks TestClient socketpair; run with KESSLER_RUN_ASGI_TESTS=1",
)
def test_restricted_cors_and_disabled_docs_behavior():
    restricted_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    restricted_app.add_middleware(
        CORSMiddleware,
        allow_origins=["https://kessler-app.vercel.app"],
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    @restricted_app.get("/health")
    def _h():
        return {"ok": True}

    c = TestClient(restricted_app)
    r_ok = c.get("/health", headers={"Origin": "https://kessler-app.vercel.app"})
    assert r_ok.status_code == 200
    assert r_ok.headers.get("access-control-allow-origin") == "https://kessler-app.vercel.app"

    r_evil = c.get("/health", headers={"Origin": "https://evil.example"})
    assert r_evil.headers.get("access-control-allow-origin") is None

    # Docs/OpenAPI disabled -> 404
    assert c.get("/docs").status_code == 404
    assert c.get("/redoc").status_code == 404
    assert c.get("/openapi.json").status_code == 404


def test_ollama_localhost_and_docs_flag_defaults():
    # Ollama default base URL stays strictly localhost and remote inference stays disabled
    assert "127.0.0.1:11434" in app_config.AI_BASE_URL
    assert app_config.AI_ALLOW_REMOTE_INFERENCE is False
    assert app_config.KESSLER_DISABLE_DOCS is False


def test_xff_rightmost_untrusted_ip_prevents_left_spoofing(monkeypatch):
    monkeypatch.setattr(app_config, "KESSLER_TRUSTED_PROXY_IPS", ("127.0.0.1", "::1"))
    scope = {"client": ("127.0.0.1", 51234)}
    headers = {"x-forwarded-for": "10.0.0.1, 203.0.113.55, 127.0.0.1"}
    assert app_main._extract_client_ip(scope, headers) == "203.0.113.55"


@pytest.mark.skipif(
    sys.platform == "win32" and os.getenv("KESSLER_RUN_ASGI_TESTS") != "1",
    reason="Windows sandbox blocks local socket binding; run with KESSLER_RUN_ASGI_TESTS=1",
)
def test_actual_uvicorn_no_proxy_headers_trusted_proxy_boundary(monkeypatch):
    """Verify real Uvicorn (--no-proxy-headers) preserves peer IP for PublicTunnelSecurityMiddleware."""
    import socket
    import threading
    import time
    import httpx
    import uvicorn

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    monkeypatch.setenv("KESSLER_SKIP_PRELOAD", "1")
    monkeypatch.setattr(app_config, "KESSLER_DEMO_ACCESS_CODE", "")
    monkeypatch.setattr(app_config, "KESSLER_PUBLIC_RATE_LIMIT_PER_MINUTE", 2)

    config = uvicorn.Config(
        app_main.app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        proxy_headers=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    try:
        base_url = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                r = httpx.get(f"{base_url}/health", timeout=1.0)
                if r.status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)

        # 1. With no trusted proxies, forged forwarded headers cannot bypass rate limit
        monkeypatch.setattr(app_config, "KESSLER_TRUSTED_PROXY_IPS", ())
        app_main._reset_rate_limiter_for_testing()
        assert httpx.get(f"{base_url}/api/collisions/capabilities", headers={"CF-Connecting-IP": "198.51.100.1"}).status_code == 200
        assert httpx.get(f"{base_url}/api/collisions/capabilities", headers={"CF-Connecting-IP": "198.51.100.2"}).status_code == 200
        assert httpx.get(f"{base_url}/api/collisions/capabilities", headers={"CF-Connecting-IP": "198.51.100.3"}).status_code == 429

        # 2. With 127.0.0.1 trusted (cloudflared local proxy), real CF-Connecting-IP separates buckets
        monkeypatch.setattr(app_config, "KESSLER_TRUSTED_PROXY_IPS", ("127.0.0.1", "::1"))
        app_main._reset_rate_limiter_for_testing()
        assert httpx.get(f"{base_url}/api/collisions/capabilities", headers={"CF-Connecting-IP": "198.51.100.10"}).status_code == 200
        assert httpx.get(f"{base_url}/api/collisions/capabilities", headers={"CF-Connecting-IP": "198.51.100.10"}).status_code == 200
        assert httpx.get(f"{base_url}/api/collisions/capabilities", headers={"CF-Connecting-IP": "198.51.100.10"}).status_code == 429
        assert httpx.get(f"{base_url}/api/collisions/capabilities", headers={"CF-Connecting-IP": "198.51.100.11"}).status_code == 200
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
