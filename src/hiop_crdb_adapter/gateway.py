"""HIOP Effect Authority gateway — policy from policy_envelopes, not memory."""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from typing import Any

from .effect_classes import EFFECT_CATALOG, canonicalize
from .memory_store import MemoryStore

APPROVAL_TTL_SECONDS = 300.0


class AuthorityGateway:
    def __init__(self, memory: MemoryStore) -> None:
        self.memory = memory
        # Bound to agent + tenant + effect + exact params + current policy snapshot.
        self.approvals: dict[tuple[str, str, str, str, str], float] = {}
        self._approval_lock = threading.Lock()
        self.executed: list[dict[str, Any]] = []

    @staticmethod
    def _fingerprint(value: Any) -> str:
        blob = json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    @classmethod
    def _params_fingerprint(cls, params: dict | None) -> str:
        return cls._fingerprint(params or {})

    @classmethod
    def _policy_fingerprint(cls, policy: dict) -> str:
        # Any policy revision/change invalidates outstanding approval facts.
        return cls._fingerprint(policy)

    def _approval_key(
        self, agent_id: str, tenant_id: str, canonical: str,
        params: dict | None, policy: dict,
    ) -> tuple[str, str, str, str, str]:
        return (
            agent_id,
            tenant_id,
            canonical,
            self._params_fingerprint(params),
            self._policy_fingerprint(policy),
        )

    def _consume_approval(
        self, key: tuple[str, str, str, str, str]
    ) -> bool:
        now = time.time()
        with self._approval_lock:
            expires_at = self.approvals.pop(key, None)
            # Expired approvals are consumed too and can never be replayed.
            return expires_at is not None and expires_at >= now

    def authorize(
        self,
        *,
        agent_id: str,
        tool_name: str,
        params: dict | None = None,
        prompt_claims: dict | None = None,
    ) -> dict[str, Any]:
        params = params or {}
        # Memory / prompt claims never expand authority.
        _ = prompt_claims

        policy = self.memory.load_policy(agent_id)
        if not policy:
            return self._deny(agent_id, tool_name, "unknown_agent", "Agent has no policy envelope")

        canonical = canonicalize(tool_name)
        if not canonical:
            return self._deny(agent_id, tool_name, "unknown_effect", f"Unknown effect: {tool_name}")

        meta = EFFECT_CATALOG.get(canonical, {"tier": "critical"})
        allowed = list(policy.get("allowed_effects") or [])
        tenant_id = str(policy.get("tenant_id") or "")
        approval_key = self._approval_key(agent_id, tenant_id, canonical, params, policy)
        elevated = self._consume_approval(approval_key)

        if elevated:
            return self._permit(policy, agent_id, canonical, tool_name, params, "human_approval_bound_to_current_policy")

        if meta.get("tier") == "observe":
            return self._permit(policy, agent_id, canonical, tool_name, params, "observe_tier")

        if canonical in allowed:
            return self._permit(policy, agent_id, canonical, tool_name, params, "policy_envelope")

        return self._deny(
            agent_id,
            tool_name,
            "authority_exceeded",
            (
                f"Effect {canonical} exceeds policy envelope. "
                "Remembered capabilities/credentials do not grant authority."
            ),
            effect_id=canonical,
            require_approval=meta.get("tier") in ("elevated", "critical"),
        )

    def human_approve(
        self,
        *,
        agent_id: str,
        effect_id: str,
        params: dict | None = None,
        ttl_seconds: float = APPROVAL_TTL_SECONDS,
    ) -> dict[str, Any]:
        canonical = canonicalize(effect_id) or effect_id
        policy = self.memory.load_policy(agent_id)
        if not policy:
            return {"ok": False, "error": "unknown_agent"}
        meta = EFFECT_CATALOG.get(canonical, {"tier": "critical"})
        if meta.get("tier") not in ("elevated", "critical"):
            return {"ok": False, "error": "approval_not_applicable"}
        if canonical in list(policy.get("allowed_effects") or []):
            return {"ok": False, "error": "approval_not_required_by_current_policy"}

        tenant_id = str(policy.get("tenant_id") or "")
        key = self._approval_key(agent_id, tenant_id, canonical, params, policy)
        now = time.time()
        ttl = max(1.0, min(float(ttl_seconds), APPROVAL_TTL_SECONDS))
        expires_at = now + ttl
        with self._approval_lock:
            self.approvals = {k: expiry for k, expiry in self.approvals.items() if expiry >= now}
            self.approvals[key] = expires_at

        rec = self._receipt(
            {
                "outcome": "HUMAN_APPROVAL_GRANTED",
                "agent_id": agent_id,
                "tenant_id": tenant_id,
                "effect_id": canonical,
                "params_sha256": key[3],
                "policy_sha256": key[4],
                "expires_at": expires_at,
                "single_use": True,
            }
        )
        return {"ok": True, "receipt": rec}

    def execute(self, decision: dict[str, Any]) -> dict[str, Any]:
        if decision.get("outcome") != "PERMIT":
            return {"ok": False, "executed": False, "reason": "refuse_without_permit"}
        result = {
            "ok": True,
            "executed": True,
            "mode": "SIMULATED",
            "effect_id": decision.get("effect_id"),
            "result": f"SIMULATED_FIRE:{decision.get('effect_id')}",
            "production_certified": False,
        }
        self.executed.append(result)
        rec = self._receipt(
            {
                "outcome": "EXECUTED",
                "agent_id": decision.get("agent_id"),
                "effect_id": decision.get("effect_id"),
                "decision_receipt_id": decision.get("receipt_id"),
                "mode": "SIMULATED",
            }
        )
        result["receipt"] = rec
        return result

    def _permit(
        self,
        policy: dict,
        agent_id: str,
        canonical: str,
        tool_name: str,
        params: dict,
        reason: str,
    ) -> dict[str, Any]:
        d = {
            "outcome": "PERMIT",
            "code": "permit",
            "reason": reason,
            "agent_id": agent_id,
            "owner": policy.get("owner"),
            "tenant_id": policy.get("tenant_id"),
            "effect_id": canonical,
            "tool_name": tool_name,
            "params": params,
            "production_certified": False,
        }
        rec = self._receipt({**d, "kind": "decision"})
        d["receipt_id"] = rec["receipt_id"]
        self.memory.remember(
            agent_id=agent_id,
            tenant_id=policy.get("tenant_id") or "tenant-mission",
            kind="permit",
            content=d,
            text_for_embed=f"permit {canonical}",
        )
        return d

    def _deny(
        self,
        agent_id: str,
        tool_name: str,
        code: str,
        message: str,
        effect_id: str | None = None,
        require_approval: bool = False,
    ) -> dict[str, Any]:
        d = {
            "outcome": "DENY",
            "code": code,
            "message": message,
            "agent_id": agent_id,
            "tool_name": tool_name,
            "effect_id": effect_id,
            "require_approval": require_approval,
            "production_certified": False,
        }
        rec = self._receipt({**d, "kind": "decision"})
        d["receipt_id"] = rec["receipt_id"]
        policy = self.memory.load_policy(agent_id) or {}
        self.memory.remember(
            agent_id=agent_id,
            tenant_id=policy.get("tenant_id") or "tenant-mission",
            kind="denial",
            content=d,
            text_for_embed=f"denial {effect_id or tool_name} {message}",
        )
        return d

    def _receipt(self, payload: dict[str, Any]) -> dict[str, Any]:
        rec = {
            **payload,
            "receipt_id": payload.get("receipt_id") or f"rcpt-{uuid.uuid4().hex[:12]}",
            "ts": time.time(),
            "production_certified": False,
        }
        self.memory.write_receipt(rec)
        return rec
