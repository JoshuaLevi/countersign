"""One gateway, two agents that work at GitHub, and the two people whose yes counts there."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from countersign.config import Processor, Settings, Tenant
from countersign.evidence import Evidence
from countersign.request_decisions import RequestAuthority, decide_request
from countersign.request_statements import RequestStatement, build_request_statement
from countersign.routes import request_route
from countersign.service import Service
from countersign.signing import SoftwareSigner, payer_key_from_jwk
from countersign.storage import PayerKeyStore, SignatureStore, UsedStore
from countersign.verdicts import Decision

from .factories import AGENT_BINARIES, ENFORCE
from .worlds import CHUNK, NOW, TOKEN, FakeChunks, FakeGateway, FakeScope

HOST = "api.github.com"
DELETE_BRANCH = "DELETE /repos/*/*/git/refs/heads/**"
SAYS = "Delete the branch {3} of {1}/{2}"
AS_SETTINGS = {
    "name": "github", "host": HOST, "port": 443, "key": "GITHUB_TOKEN",
    "open": ["GET /repos/*/*/branches", "GET /repos/*/*/pulls", "POST /repos/*/*/issues/*/comments"],
    "needs_a_yes": {DELETE_BRANCH: SAYS},
}  # fmt: skip
SERVICE = Service.from_dict(AS_SETTINGS)
ME = Tenant("me", "my-agent", "Me", service="github")
ADA = Tenant("ada", "adas-agent", "Ada", service="github")
LOGIN, OLD = "/repos/ada/shop/git/refs/heads/feature/login", "/repos/ada/shop/git/refs/heads/old-prices"


def service_settings(state: Path = Path("state"), **overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "tenants": (ME, ADA), "processor": Processor(HOST, 443), "agent_binaries": AGENT_BINARIES,
        "state_dir": state, "company": "My own agent", "service": SERVICE,
    }  # fmt: skip
    return Settings(**{**base, **overrides})


def request_rule(path: str = LOGIN, method: str = "DELETE", **overrides: Any) -> dict[str, Any]:
    """A proposal rule as the gateway reports it for one request."""
    endpoint = {
        "host": HOST, "port": 443, "ports": [443], "protocol": "rest", "enforcement": ENFORCE,
        "rules": [{"allow": {"method": method, "path": path}}], "advisor_proposed": True, **overrides,
    }  # fmt: skip
    return {"name": "ask_1", "endpoints": [endpoint], "binaries": [{"path": AGENT_BINARIES[0]}]}


class ServiceWorld:
    def __init__(self, state: Path, **overrides: Any) -> None:
        self.now, self.state, self.settings = NOW, state, service_settings(state, **overrides)
        self.chunks, self.scope = FakeChunks(), FakeScope()
        self.scope.sandboxes = {ME.sandbox: (ME,), ADA.sandbox: (ADA,)}
        self.scope.providers = {ME.provider: ME, ADA.provider: ADA}
        self.keys, self.signatures = PayerKeyStore(state / "payers"), SignatureStore(state / "signatures")
        self.used = UsedStore(state / "used")
        self.evidence = Evidence(self.keys, self.signatures, self.clock, RequestStatement.from_bytes, "request")
        self.phone, self.adas_phone = SoftwareSigner.generate(), SoftwareSigner.generate()
        for tenant, phone in ((ME, self.phone), (ADA, self.adas_phone)):
            key = payer_key_from_jwk(phone.public_jwk(), label=f"phone of {tenant.title}", enrolled_at="t")
            self.keys.enroll(tenant.name, key)
        self.authority = RequestAuthority(
            settings=self.settings, chunks=self.chunks, scope=self.scope, evidence=self.evidence, used=self.used
        )
        self.gateway = FakeGateway(self.approve)

    def clock(self) -> datetime:
        return self.now

    def propose(
        self, path: str = LOGIN, tenant: Tenant = ME, chunk_id: str = CHUNK, note: str = "", **overrides: Any
    ) -> dict[str, Any]:
        """The agent asks the gateway for the one route of this request."""
        rule = request_rule(path, **overrides)
        self.chunks.rules[(tenant.sandbox, chunk_id)] = rule
        self.gateway.offer(rule, tenant.sandbox, chunk_id, note)
        return rule

    def statement(self, path: str = LOGIN, tenant: Tenant = ME, **overrides: Any) -> RequestStatement:
        settings = self.settings
        route = request_route(request_rule(path), settings)
        base: dict[str, Any] = {
            "tenant": tenant, "sandbox": tenant.sandbox, "chunk_id": CHUNK, "review_token": TOKEN, "route": route,
            "says": SERVICE.says(route.method, route.path), "now": self.now, "ttl_seconds": 600,
        }  # fmt: skip
        return build_request_statement(**{**base, **overrides})

    def sign(self, path: str = LOGIN, phone: SoftwareSigner | None = None, **overrides: Any) -> RequestStatement:
        statement = self.statement(path, **overrides)
        self.signatures.put(statement.about, (phone or self.phone).sign(statement.to_bytes()))
        return statement

    def approve(self, sandbox: str = ME.sandbox, chunk_id: str = CHUNK, review_token: str = TOKEN) -> Decision:
        return decide_request(self.authority, sandbox, chunk_id, review_token)
