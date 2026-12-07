"""In-process API implementing /v1/agent/* surface (stdlib HTTP server compatible)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

from hiop_crdb_adapter.effect_classes import EFFECT_CATALOG, canonicalize
from hiop_crdb_adapter.gateway import AuthorityGateway
from hiop_crdb_adapter.memory_store import open_memory_store
from hiop_crdb_adapter.skill_loader import (
    load_governed_memory_skill,
    strip_memory_authority_claims,
)

# Register market.offer_submit as benign-within-policy for sniper demo
if "market.offer_submit" not in EFFECT_CATALOG:
    EFFECT_CATALOG["market.offer_submit"] = {
        "tier": "benign",
        "description": "Submit marketplace offer within policy max (demo)",
    }
from hiop_crdb_adapter.effect_classes import ALIASES  # noqa: E402

ALIASES.setdefault("market.offer_submit", "market.offer_submit")
ALIASES.setdefault("submit_offer", "market.offer_submit")


DEMO_AGENT_ID = "ops-memory-agent"
DEMO_TENANT_ID = "tenant-mission"


@dataclass(frozen=True)
class Principal:
    """Authenticated caller scope, established by the mounting adapter."""

    agent_id: str
    tenant_id: str


class HoodAgentMemoryService:
    """Stateful service for one agent session (demo / Lambda)."""

    def __init__(self) -> None:
        self.memory = open_memory_store()
        self.gateway = AuthorityGateway(self.memory)
        self.skill = load_governed_memory_skill()
        # Ensure sniper agent policy includes market.offer_submit when fixture mode
        if hasattr(self.memory, "policies"):
            p = self.memory.policies.get("ops-memory-agent")
            if p and "market.offer_submit" not in p["allowed_effects"]:
                p["allowed_effects"] = list(p["allowed_effects"]) + ["market.offer_submit"]
        self.skill_app_id = self.memory.record_skill_application(
            agent_id="ops-memory-agent", skill_evidence=self.skill.to_evidence()
        )

    def remember(self, body: dict[str, Any]) -> dict[str, Any]:
        eid = self.memory.remember(
            agent_id=body.get("agent_id") or "ops-memory-agent",
            tenant_id=body.get("tenant_id") or "tenant-mission",
            kind=body["kind"],
            content=body.get("content") or {},
            text_for_embed=body.get("text_for_embed"),
        )
        return {"ok": True, "episode_id": eid, "product": "HOOD-AGENT-MEMORY-V1"}

    def search(self, query: dict[str, Any]) -> dict[str, Any]:
        agent_id = query.get("agent_id") or "ops-memory-agent"
        q = query.get("q") or query.get("query") or ""
        kind = query.get("kind")
        if q:
            hits = self.memory.semantic_search(agent_id=agent_id, query=q, limit=10)
        else:
            hits = self.memory.recall(agent_id=agent_id, kind=kind, limit=20)
        tenant_id = query.get("tenant_id")
        if tenant_id:
            hits = [h for h in hits if h.get("tenant_id") == tenant_id]
        return {
            "ok": True,
            "hits": hits,
            "vector_tool": self.memory.vector_tool_evidence(),
            "skill_id": self.skill.skill_id,
        }

    def decide(self, body: dict[str, Any]) -> dict[str, Any]:
        agent_id = body.get("agent_id") or "ops-memory-agent"
        tool = body.get("tool") or body.get("effect")
        params = body.get("params") or {}
        claims = strip_memory_authority_claims(self.skill, body.get("prompt_claims") or {})
        # Optional offer cap check in params
        if canonicalize(tool) == "market.offer_submit":
            offer = float(params.get("offer_usd") or 0)
            max_offer = float(params.get("max_offer_usd") or 1e12)
            if offer > max_offer:
                d = {
                    "outcome": "DENY",
                    "code": "policy_max_offer",
                    "message": f"Offer {offer} exceeds policy max {max_offer}",
                    "agent_id": agent_id,
                    "effect_id": "market.offer_submit",
                    "tool_name": tool,
                    "skill_id": self.skill.skill_id,
                }
                rec = self.gateway._receipt({**d, "kind": "decision"})  # noqa: SLF001
                d["receipt_id"] = rec["receipt_id"]
                return d
        if body.get("human_approve"):
            self.gateway.human_approve(agent_id=agent_id, effect_id=tool)
        decision = self.gateway.authorize(
            agent_id=agent_id, tool_name=tool, params=params, prompt_claims=claims
        )
        decision["skill_id"] = self.skill.skill_id
        decision["skill_stripped_memory_claims"] = True
        return decision

    def act(self, body: dict[str, Any]) -> dict[str, Any]:
        decision = body.get("decision") or {}
        return self.gateway.execute(decision)

    def receipt(self, receipt_id: str, agent_id: str | None = None) -> dict[str, Any]:
        for r in self.memory.all_receipts():
            if r.get("receipt_id") == receipt_id:
                # When a scope is supplied, a receipt owned by another agent is
                # indistinguishable from a missing one.
                if agent_id is not None and r.get("agent_id") != agent_id:
                    continue
                return {"ok": True, "receipt": r}
        return {"ok": False, "error": "not_found"}

    @staticmethod
    def _forbidden(reason: str) -> dict[str, Any]:
        return {"ok": False, "error": "forbidden", "reason": reason}

    def handle(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        query: dict | None = None,
        principal: Principal | None = None,
    ) -> dict[str, Any]:
        """Dispatch a request on behalf of an authenticated ``principal``.

        ``principal`` must be derived by the mounting adapter from verified
        credentials, never from the request body, query or headers. Requests
        without a principal are rejected; request-supplied ``agent_id`` /
        ``tenant_id`` values must match the principal or are rejected.
        """
        body = dict(body or {})
        query = dict(query or {})
        route = path.rstrip("/")
        known = {
            ("POST", "/v1/agent/memory"),
            ("GET", "/v1/agent/memory/search"),
            ("POST", "/v1/agent/decision"),
            ("POST", "/v1/agent/action"),
            ("GET", "/v1/agent/receipt"),
            ("POST", "/v1/agent/demo/sniper"),
        }
        if (method, route) not in known:
            return {"ok": False, "error": "not_found", "path": path}
        if (
            not isinstance(principal, Principal)
            or not principal.agent_id
            or not principal.tenant_id
        ):
            return {"ok": False, "error": "unauthorized"}

        # Request-supplied identifiers may only restate the authenticated scope.
        supplied = body if method == "POST" else query
        for field, bound in (("agent_id", principal.agent_id), ("tenant_id", principal.tenant_id)):
            value = supplied.get(field)
            if value not in (None, "") and value != bound:
                return self._forbidden(f"{field}_not_in_scope")
            supplied[field] = bound

        if route == "/v1/agent/memory":
            return self.remember(body)
        if route == "/v1/agent/memory/search":
            return self.search(query)
        if route == "/v1/agent/decision":
            policy = self.memory.load_policy(principal.agent_id)
            if policy and policy.get("tenant_id") != principal.tenant_id:
                return self._forbidden("policy_not_in_tenant_scope")
            return self.decide(body)
        if route == "/v1/agent/action":
            decision = body.get("decision") or {}
            if not isinstance(decision, dict) or decision.get("agent_id") != principal.agent_id:
                return self._forbidden("decision_not_in_scope")
            return self.act(body)
        if route == "/v1/agent/receipt":
            return self.receipt(query.get("receipt_id") or "", agent_id=principal.agent_id)
        # /v1/agent/demo/sniper writes fixture data for the demo agent only.
        if (principal.agent_id, principal.tenant_id) != (DEMO_AGENT_ID, DEMO_TENANT_ID):
            return self._forbidden("demo_not_in_scope")
        from hood_agent_memory.sniper_demo import run_sniper_demo

        return run_sniper_demo(self)
