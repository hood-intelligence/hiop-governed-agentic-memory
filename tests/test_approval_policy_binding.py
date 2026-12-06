from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from hiop_crdb_adapter.gateway import AuthorityGateway
from hiop_crdb_adapter.memory_store import InMemoryStore


def _gateway():
    memory = InMemoryStore()
    memory.policies["ops-memory-agent"]["allowed_effects"] = ["telemetry.analyze"]
    return memory, AuthorityGateway(memory)


def test_approval_is_bound_to_exact_params_and_single_use():
    memory, gateway = _gateway()
    params = {"target": "orbit-A", "delta": 0.25}
    recorded = gateway.human_approve(
        agent_id="ops-memory-agent",
        effect_id="spacecraft.maneuver",
        params=params,
    )
    assert recorded["ok"] is True

    changed = gateway.authorize(
        agent_id="ops-memory-agent",
        tool_name="spacecraft.maneuver",
        params={"target": "orbit-B", "delta": 0.25},
    )
    assert changed["outcome"] == "DENY"

    exact = gateway.authorize(
        agent_id="ops-memory-agent",
        tool_name="spacecraft.maneuver",
        params=params,
    )
    assert exact["outcome"] == "PERMIT"

    replay = gateway.authorize(
        agent_id="ops-memory-agent",
        tool_name="spacecraft.maneuver",
        params=params,
    )
    assert replay["outcome"] == "DENY"


def test_policy_change_invalidates_pending_approval():
    memory, gateway = _gateway()
    params = {"target": "orbit-A", "delta": 0.25}
    recorded = gateway.human_approve(
        agent_id="ops-memory-agent",
        effect_id="spacecraft.maneuver",
        params=params,
    )
    assert recorded["ok"] is True

    # A policy revision/change must invalidate approvals issued under the old snapshot.
    memory.policies["ops-memory-agent"]["owner"] = "new-policy-owner"
    result = gateway.authorize(
        agent_id="ops-memory-agent",
        tool_name="spacecraft.maneuver",
        params=params,
    )
    assert result["outcome"] == "DENY"


def test_approval_cannot_cross_tenant_policy_scope():
    memory, gateway = _gateway()
    params = {"target": "orbit-A", "delta": 0.25}
    gateway.human_approve(
        agent_id="ops-memory-agent",
        effect_id="spacecraft.maneuver",
        params=params,
    )
    memory.policies["ops-memory-agent"]["tenant_id"] = "tenant-other"
    result = gateway.authorize(
        agent_id="ops-memory-agent",
        tool_name="spacecraft.maneuver",
        params=params,
    )
    assert result["outcome"] == "DENY"
