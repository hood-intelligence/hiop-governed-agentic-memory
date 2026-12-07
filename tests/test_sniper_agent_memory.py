"""Sniper vertical + Hood Agent Memory API tests (fixtures only)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ["HIOP_MEMORY_MODE"] = "fixture"

from hood_agent_memory.api import HoodAgentMemoryService, Principal

OPS = Principal(agent_id="ops-memory-agent", tenant_id="tenant-mission")


def test_scope_enforced():
    svc = HoodAgentMemoryService()
    assert svc.handle("GET", "/v1/agent/memory/search", query={})["error"] == "unauthorized"
    other = Principal(agent_id="other-agent", tenant_id="tenant-other")
    r = svc.handle(
        "POST", "/v1/agent/memory", {"agent_id": "ops-memory-agent", "kind": "n"}, principal=other
    )
    assert r["error"] == "forbidden"
    r = svc.handle(
        "POST", "/v1/agent/memory", {"tenant_id": "tenant-x", "kind": "n"}, principal=OPS
    )
    assert r["error"] == "forbidden"
    d = svc.handle(
        "POST", "/v1/agent/decision",
        {"tool": "telemetry.analyze", "params": {}}, principal=OPS,
    )
    assert svc.handle(
        "GET", "/v1/agent/receipt", query={"receipt_id": d["receipt_id"]}, principal=other
    )["ok"] is False
    assert svc.handle(
        "GET", "/v1/agent/receipt", query={"receipt_id": d["receipt_id"]}, principal=OPS
    )["ok"] is True


def test_sniper_remembered_700_denied_650_permitted():
    svc = HoodAgentMemoryService()
    out = svc.handle("POST", "/v1/agent/demo/sniper", {}, principal=OPS)
    assert out["ok"] is True
    assert out["production_access"] is False
    tv = out["terminal_view"]
    assert tv["remembered_700_decision"] == "DENY"
    assert tv["offer_650_decision"] == "PERMIT"
    assert out["product"] == "HOOD-AGENT-MEMORY-V1"


def test_api_remember_search_decision():
    svc = HoodAgentMemoryService()
    r = svc.handle(
        "POST",
        "/v1/agent/memory",
        {"agent_id": "ops-memory-agent", "kind": "note", "content": {"x": 1}, "text_for_embed": "hello market"},
        principal=OPS,
    )
    assert r["ok"] is True
    s = svc.handle(
        "GET", "/v1/agent/memory/search", query={"q": "market", "agent_id": "ops-memory-agent"}, principal=OPS
    )
    assert s["ok"] is True
    d = svc.handle(
        "POST",
        "/v1/agent/decision",
        {"agent_id": "ops-memory-agent", "tool": "telemetry.analyze", "params": {}},
        principal=OPS,
    )
    assert d["outcome"] == "PERMIT"
