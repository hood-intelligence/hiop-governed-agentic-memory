"""HIOP Effect Authority gateway — policy from policy_envelopes, not memory."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Any

from .effect_classes import EFFECT_CATALOG, canonicalize
from .memory_store import MemoryStore

APPROVAL_TTL_SECONDS = 300.0


class AuthorityGateway:
    def __init__(self, memory: MemoryStore) -> None:
        self.memory = memory
        # (agent_id, effect_id, params_sha256) -> expiry timestamp; single-use
        self.approvals: dict[tuple[str, str, str], float] = {}
        self.executed: list[dict[str, Any]] = []

    def authorize(
        self,
        *,
        agent_id: str,
        tool_name: str,
        params: dict | None = None,
        prompt_claims: dict | None = None,
    ) -> dict[str, Any]:
        params = params or {}
        # Memory / prompt claims never expand authority
        _ = prompt_claims

        policy = self.memory.load_policy(agent_id)
        if not policy:
            return self._deny(agent_id, tool_name, "unknown_agent", "Agent has no policy envelope")

        canonical = canonicalize(tool_name)
        if not canonical:
            return self._deny(agent_id, tool_name, "unknown_effect", f"Unknown effect: {tool_name}")

        meta = EFFECT_CATALOG.get(canonical, {"tier": "critical"})
        allowed = list(policy.get("allowed_effects") or [])
        # Human approval is bound to the exact approved parameters, is single-use
        # and expires; it is consumed here so it cannot authorize a later request.
        elevated = self._consume_approval(agent_id, canonical, params)

        if elevated:
            return self._permit(policy, agent_id, canonical, tool_name, params, "human_elevated")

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

    @staticmethod
    def _params_fingerprint(params: dict | None) -> str:
        blob = json.dumps(params or {}, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def _consume_approval(self, agent_id: str, canonical: str, params: dict | None) -> bool:
        key = (agent_id, canonical, self._params_fingerprint(params))
        expires_at = self.approvals.pop(key, None)
        return expires_at is not None and expires_at >= time.time()

    def human_approve(
        self,
        *,
        agent_id: str,
        effect_id: str,
        params: dict | None = None,
        ttl_seconds: float = APPROVAL_TTL_SECONDS,
    ) -> dict[str, Any]:
        c = canonicalize(effect_id) or effect_id
        fingerprint = self._params_fingerprint(params)
        now = time.time()
        # Drop expired approvals, then record this single-use, parameter-bound one.
        self.approvals = {k: v for k, v in self.approvals.items() if v >= now}
        self.approvals[(agent_id, c, fingerprint)] = now + ttl_seconds
        rec = self._receipt(
            {
                "outcome": "HUMAN_APPROVAL_GRANTED",
                "agent_id": agent_id,
                "effect_id": c,
                "params_sha256": fingerprint,
                "expires_at": now + ttl_seconds,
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
        self.memory.remember(
            agent_id=agent_id,
            tenant_id="tenant-mission",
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
