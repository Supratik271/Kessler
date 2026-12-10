"""
Automated post-deployment verification script for Kessler backend.

Usage:
    python scripts/verify_deployment.py --base-url https://api.your-domain.example --expected-objects 2000
"""

from __future__ import annotations

import argparse
import sys
import uuid
from typing import Any, Dict, List

import httpx


def _check(name: str, cond: bool, detail: str, results: List[Dict[str, Any]]) -> None:
    status = "PASS" if cond else "FAIL"
    results.append({"check": name, "status": status, "detail": detail})
    print(f"[{status}] {name}: {detail}")


def run_verification(
    base_url: str,
    expected_objects: int,
    check_ai: bool,
    timeout_s: float,
    demo_code: str = "",
) -> int:
    base = base_url.rstrip("/")
    session_id = f"deploy_verify_{uuid.uuid4().hex[:12]}"
    headers: Dict[str, str] = {"X-Kessler-Session-Id": session_id}
    if demo_code.strip():
        headers["X-Kessler-Demo-Code"] = demo_code.strip()
    results: List[Dict[str, Any]] = []

    with httpx.Client(base_url=base, timeout=timeout_s, follow_redirects=True, headers=headers) as client:
        # 1. Health & Readiness
        r_health = client.get("/health")
        _check("GET /health", r_health.status_code == 200, f"HTTP {r_health.status_code}", results)

        r_ready = client.get("/ready")
        _check("GET /ready", r_ready.status_code == 200, f"HTTP {r_ready.status_code}", results)

        # 2. Catalog Summary & 2,000-object Orbit Positions
        r_sum = client.get("/api/satellites/summary")
        sum_ok = r_sum.status_code == 200
        total_tracked = r_sum.json().get("total_tracked", 0) if sum_ok else 0
        _check(
            "GET /api/satellites/summary",
            sum_ok and total_tracked >= expected_objects,
            f"HTTP {r_sum.status_code}, total_tracked={total_tracked} (expected >= {expected_objects})",
            results,
        )

        r_pos = client.get(f"/api/orbits/positions?limit={expected_objects}")
        pos_ok = r_pos.status_code == 200
        pos_data = r_pos.json() if pos_ok else {}
        sel_cnt = pos_data.get("selected_count", 0)
        ok_cnt = pos_data.get("successful_count", 0)
        fail_cnt = pos_data.get("failed_count", -1)
        _check(
            f"GET /api/orbits/positions?limit={expected_objects}",
            pos_ok and sel_cnt >= expected_objects and ok_cnt >= int(expected_objects * 0.98),
            f"HTTP {r_pos.status_code}, selected={sel_cnt}, successful={ok_cnt}, failed={fail_cnt}",
            results,
        )

        # 3. 168-hour Collision Capabilities
        r_caps = client.get("/api/collisions/capabilities")
        caps = r_caps.json() if r_caps.status_code == 200 else {}
        _check(
            "GET /api/collisions/capabilities",
            r_caps.status_code == 200 and caps.get("bg_max_horizon_hours") == 168.0,
            f"HTTP {r_caps.status_code}, bg_max_horizon_hours={caps.get('bg_max_horizon_hours')}",
            results,
        )

        # 4. Archived Mode A Simulation + Avoidance + PDF Export + Cleanup
        r_sim = client.post(
            "/api/simulations/archived-demo",
            json={"mode": "predicted_close_approach"},
            headers=headers,
        )
        sim_id = r_sim.json().get("scenario_id") if r_sim.status_code == 200 else None
        _check(
            "POST /api/simulations/archived-demo",
            r_sim.status_code == 200 and bool(sim_id),
            f"HTTP {r_sim.status_code}, scenario_id={sim_id}",
            results,
        )

        if sim_id:
            r_av = client.post(
                f"/api/simulations/{sim_id}/avoidance",
                json={"target_role": "primary", "along_track_m_s": 1.0, "lead_time_seconds": 1800.0},
                headers=headers,
            )
            adj_km = r_av.json().get("adjusted_miss_distance_km", 0.0) if r_av.status_code == 200 else 0.0
            _check(
                "POST /api/simulations/{id}/avoidance",
                r_av.status_code == 200 and abs(adj_km - 3.346294) < 0.01,
                f"HTTP {r_av.status_code}, adjusted_miss_km={adj_km:.6f}",
                results,
            )

            r_pdf = client.get(f"/api/simulations/{sim_id}/report.pdf", headers=headers)
            _check(
                "GET /api/simulations/{id}/report.pdf",
                r_pdf.status_code == 200 and r_pdf.content.startswith(b"%PDF-1.4"),
                f"HTTP {r_pdf.status_code}, bytes={len(r_pdf.content)}",
                results,
            )

            r_del = client.delete(f"/api/simulations/{sim_id}", headers=headers)
            _check(
                "DELETE /api/simulations/{id}",
                r_del.status_code == 200,
                f"HTTP {r_del.status_code}",
                results,
            )

        # 5. Knowledge Base & AI Status
        r_kb = client.get("/api/knowledge/status")
        kb_data = r_kb.json() if r_kb.status_code == 200 else {}
        _check(
            "GET /api/knowledge/status",
            r_kb.status_code == 200 and kb_data.get("state") == "ready",
            f"HTTP {r_kb.status_code}, state={kb_data.get('state')}, eligible={kb_data.get('eligible_chunks_count')}",
            results,
        )

        r_ai = client.get("/api/ai/status?probe_provider=false")
        ai_data = r_ai.json() if r_ai.status_code == 200 else {}
        llm_info = ai_data.get("llm") or {}
        _check(
            "GET /api/ai/status",
            r_ai.status_code == 200 and bool(llm_info),
            f"HTTP {r_ai.status_code}, enabled={llm_info.get('enabled')}, provider={llm_info.get('provider')}",
            results,
        )

        if check_ai:
            r_chat = client.post(
                "/api/ai/chat",
                json={"user_query": "What is the NASA CARA screening threshold?"},
                timeout=max(timeout_s, 120.0),
            )
            c_data = r_chat.json() if r_chat.status_code == 200 else {}
            _check(
                "POST /api/ai/chat",
                r_chat.status_code == 200 and bool(c_data.get("direct_answer")),
                f"HTTP {r_chat.status_code}, outcome={c_data.get('outcome_status')}",
                results,
            )

    failed = sum(1 for r in results if r["status"] != "PASS")
    print(f"\nSummary: {len(results) - failed}/{len(results)} checks passed.")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify a deployed Kessler backend instance.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="Backend base URL")
    parser.add_argument("--expected-objects", type=int, default=2000, help="Expected active catalog objects")
    parser.add_argument("--check-ai", action="store_true", help="Also execute one POST /api/ai/chat probe")
    parser.add_argument("--timeout", type=float, default=30.0, help="HTTP request timeout in seconds")
    parser.add_argument("--demo-code", default="", help="Optional X-Kessler-Demo-Code header value")
    args = parser.parse_args()
    return run_verification(args.base_url, args.expected_objects, args.check_ai, args.timeout, args.demo_code)


if __name__ == "__main__":
    sys.exit(main())
