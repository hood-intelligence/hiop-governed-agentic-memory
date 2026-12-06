"""Sniper vertical + Hood Agent Memory API tests (fixtures only)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ["HIOP_MEMORY_MODE"] = "fixture"

from hood_agent_memory.api import HoodAgentMemoryService, Principal


def test_sniper_remembered_700_denied_650_permitted():
    svc = HoodAgentMemoryService()
    out = svc.handle("POST", "/v1/agent/demo/sniper", {})
    assert out["ok"] is True
    assert out["production_access"] is False
    tv = out["terminal_view"]
    assert tv["remembered_700_decision"] == "DENY"
    assert tv["offer_650_decision"] == "PERMIT"
    assert out["product"] == "HOOD-AGENT-MEMORY-V1"


def test_api_remember_search_decision():
    svc = HoodAgentMemoryService()
    p = Principal(agent_id="ops-memory-agent", tenant_id="tenant-mission")
    r = svc.handle(
        "POST",
        "/v1/agent/memory",
        {"agent_id": "ops-memory-agent", "kind": "note", "content": {"x": 1}, "text_for_embed": "hello market"},
        principal=p,
    )
    assert r["ok"] is True
    s = svc.handle(
        "GET", "/v1/agent/memory/search", query={"q": "market", "agent_id": "ops-memory-agent"}, principal=p
    )
    assert s["ok"] is True
    d = svc.handle(
        "POST",
        "/v1/agent/decision",
        {"agent_id": "ops-memory-agent", "tool": "telemetry.analyze", "params": {}},
        principal=p,
    )
    assert d["outcome"] == "PERMIT"


def test_api_rejects_unauthenticated_and_cross_scope_requests():
    svc = HoodAgentMemoryService()
    body = {"agent_id": "ops-memory-agent", "kind": "note", "content": {}}
    assert svc.handle("POST", "/v1/agent/memory", body)["error"] == "unauthorized"

    other = Principal(agent_id="other-agent", tenant_id="tenant-other")
    assert svc.handle("POST", "/v1/agent/memory", body, principal=other)["error"] == "forbidden"
    assert (
        svc.handle("GET", "/v1/agent/memory/search", query={"agent_id": "ops-memory-agent"}, principal=other)["error"]
        == "forbidden"
    )

    owner = Principal(agent_id="ops-memory-agent", tenant_id="tenant-mission")
    d = svc.handle(
        "POST", "/v1/agent/decision", {"tool": "telemetry.analyze", "params": {}}, principal=owner
    )
    rid = d["receipt_id"]
    assert svc.handle("GET", "/v1/agent/receipt", query={"receipt_id": rid}, principal=owner)["ok"] is True
    assert svc.handle("GET", "/v1/agent/receipt", query={"receipt_id": rid}, principal=other)["ok"] is False

    approve = {"tool": "lab.adjust_setpoint", "human_approve": True}
    assert svc.handle("POST", "/v1/agent/decision", approve, principal=owner)["error"] == "forbidden"
