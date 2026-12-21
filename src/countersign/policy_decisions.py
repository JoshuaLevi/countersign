"""Decisions about everything other than approving a proposal.

An operator has several other ways to give a sandbox network access: editing
policy directly, replacing it, editing a pending proposal, changing a provider
profile, creating a sandbox with a policy, attaching a credential. None of
them may reach further into the supplier than reading and quoting.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from countersign.baseline import policy_problems, rule_problems, rule_reaches_supplier
from countersign.config import SupplierEndpoint
from countersign.decisions import (
    PAYER_HINT,
    Authority,
    Decision,
    allow,
    customer_of_sandbox,
    deny,
    single_customer,
)
from countersign.routes import normalise
from countersign.scope import ScopeError

AUTO_APPROVAL_SETTING = "proposal_approval_mode"
MANUAL_MODE = "manual"
NARROWING_OPERATIONS = frozenset(
    {"remove_rule", "remove_endpoint", "remove_binary", "add_deny_rules"}
)
POLICY_RULE_SECTIONS = ("network_policies", "provider_credential_rules")


def _added_rules(merge: Mapping[str, Any]) -> tuple[list[Mapping[str, Any]], list[str]]:
    """Rules one merge operation adds, plus problems that hold on any sandbox."""
    rules: list[Mapping[str, Any]] = []
    problems: list[str] = []
    for kind, body in merge.items():
        if kind in NARROWING_OPERATIONS:
            continue
        body = body if isinstance(body, Mapping) else {}
        if kind == "add_rule":
            rule = body.get("rule")
            rules.append(rule if isinstance(rule, Mapping) else {})
        elif kind == "add_allow_rules":
            raw_target = body.get("target")
            target: Mapping[str, Any] = raw_target if isinstance(raw_target, Mapping) else {}
            if not target.get("host"):
                problems.append("add-allow must name its target host")
                continue
            endpoint = {
                "host": target["host"],
                "ports": target.get("ports") or [],
                "protocol": "rest",
                "enforcement": "enforce",
                "rules": body.get("rules") or [],
            }
            rules.append({"endpoints": [endpoint]})
        else:
            problems.append(f"unknown policy operation {kind!r}")
    return rules, problems


def _policy_reaches_supplier(policy: Mapping[str, Any], supplier: SupplierEndpoint) -> bool:
    rules = [rule for section in POLICY_RULE_SECTIONS for rule in (policy.get(section) or {}).values()]
    rules.append({"endpoints": policy.get("endpoint_settings") or []})
    return bool(policy.get("cedar_policy")) or any(
        rule_reaches_supplier(rule, supplier) for rule in rules
    )


def _is_auto_approval(operation: Mapping[str, Any]) -> bool:
    if operation.get("setting_key") != AUTO_APPROVAL_SETTING:
        return False
    value = operation.get("setting_value")
    text = value.get("string_value") if isinstance(value, Mapping) else value
    return str(text or "").lower() != MANUAL_MODE


def _needs_payer(problems: list[str]) -> Decision:
    return deny("needs_payer", f"{'; '.join(problems)}. {PAYER_HINT} (signature required)")


def decide_policy_change(
    authority: Authority, payload: Mapping[str, Any], principal: Mapping[str, Any]
) -> Decision:
    """UpdateConfig: settings, incremental merges and full policy replacement.

    ``principal`` is not consulted: the same baseline applies to the operator
    and to a sandbox supervisor syncing its create-time policy.
    """
    del principal
    operation = normalise(payload)
    supplier = authority.settings.supplier
    if _is_auto_approval(operation):
        return deny(
            "auto_approval", "automatic proposal approval would bypass the customer's signature"
        )
    if operation.get("global"):
        if operation.get("policy"):
            return deny("global_policy", "a gateway-wide policy would replace every customer's rules")
        return allow("global_setting", "gateway-wide setting change")
    if operation.get("setting_key"):
        return allow("setting_change", f"setting {operation['setting_key']} may change")
    rules: list[Mapping[str, Any]] = []
    problems: list[str] = []
    for merge in operation.get("merge_operations") or []:
        added, found = _added_rules(merge if isinstance(merge, Mapping) else {})
        rules += added
        problems += found
    if problems:
        return deny("unknown_operation", "; ".join(problems))
    raw_policy = operation.get("policy")
    policy: Mapping[str, Any] = raw_policy if isinstance(raw_policy, Mapping) else {}
    reaching = [rule for rule in rules if rule_reaches_supplier(rule, supplier)]
    if not reaching and not _policy_reaches_supplier(policy, supplier):
        return allow("outside_scope", "change does not reach the supplier; operator decides")
    tenant, refusal = customer_of_sandbox(authority, str(operation.get("sandbox") or ""))
    if refusal is not None:
        return refusal
    account = tenant.account if tenant else None
    for rule in reaching:
        problems += rule_problems(rule, supplier, account)
    problems += policy_problems(policy, supplier, account)
    if problems:
        return _needs_payer(problems)
    return allow("within_baseline", "change stays within reads and quotes at the supplier")


def decide_draft_edit(authority: Authority, sandbox: str, proposed_rule: Any) -> Decision:
    """EditDraftChunk: an operator may not edit a proposal into supplier access."""
    supplier = authority.settings.supplier
    if not rule_reaches_supplier(proposed_rule, supplier):
        return allow("outside_scope", "edited rule does not reach the supplier")
    tenant, refusal = customer_of_sandbox(authority, sandbox)
    if refusal is not None:
        return refusal
    problems = rule_problems(proposed_rule, supplier, tenant.account if tenant else None)
    if problems:
        return _needs_payer(problems)
    return allow("within_baseline", "edited rule stays within the baseline")


def _profiles(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    items = payload.get("profiles")
    if items is None:
        items = [payload.get("profile")]
    return [item.get("profile", item) for item in items if isinstance(item, Mapping)]


def decide_profile_change(authority: Authority, payload: Mapping[str, Any]) -> Decision:
    """Import/UpdateProviderProfiles: profiles add network rules to sandboxes too.

    Only the registered customer profiles may reach the supplier at all, and
    each only within its own customer's baseline.
    """
    supplier = authority.settings.supplier
    problems: list[str] = []
    for profile in _profiles(normalise(payload)):
        rule = {"endpoints": profile.get("endpoints") or []}
        if not rule_reaches_supplier(rule, supplier):
            continue
        profile_id = str(profile.get("id", "?"))
        tenant = authority.settings.tenant_for_profile(profile_id)
        if tenant is None:
            return deny(
                "unregistered_profile",
                f"profile {profile_id} reaches the supplier but is not a registered "
                "customer profile",
            )
        found = rule_problems(rule, supplier, tenant.account)
        problems += [f"profile {profile_id}: {problem}" for problem in found]
    if problems:
        return _needs_payer(problems)
    return allow("within_baseline", "profile stays within reads and quotes at the supplier")


def decide_sandbox_create(authority: Authority, payload: Mapping[str, Any]) -> Decision:
    """CreateSandbox: a new sandbox starts inside the baseline, for one customer."""
    operation = normalise(payload)
    supplier = authority.settings.supplier
    raw_spec = operation.get("spec")
    spec: Mapping[str, Any] = raw_spec if isinstance(raw_spec, Mapping) else {}
    providers = [name for name in spec.get("providers") or [] if isinstance(name, str)]
    try:
        tenants = authority.scope.customers_of_providers(providers)
    except ScopeError as exc:
        return deny("lookup_failed", f"cannot tell whose credentials these are: {exc}")
    tenant, refusal = single_customer(tenants, "the new sandbox")
    if refusal is not None:
        return refusal
    raw_policy = spec.get("policy")
    policy: Mapping[str, Any] = raw_policy if isinstance(raw_policy, Mapping) else {}
    if not _policy_reaches_supplier(policy, supplier):
        return allow("outside_scope", "create-time policy does not reach the supplier")
    problems = policy_problems(policy, supplier, tenant.account if tenant else None)
    if problems:
        return _needs_payer(problems)
    return allow("within_baseline", "create-time policy stays within reads and quotes")


def decide_provider_attach(authority: Authority, sandbox: str, provider: str) -> Decision:
    """AttachSandboxProvider: one sandbox never holds two customers' credentials."""
    try:
        incoming = authority.scope.customers_of_providers([provider])
        if not incoming:
            return allow("outside_scope", f"{provider} is not a customer's supplier credential")
        present = authority.scope.customers_of_sandbox(sandbox)
    except ScopeError as exc:
        return deny("lookup_failed", f"cannot tell whose credentials are involved: {exc}")
    combined = [*present, *[tenant for tenant in incoming if tenant not in present]]
    _, refusal = single_customer(combined, f"sandbox {sandbox}")
    if refusal is not None:
        return refusal
    return allow("single_customer", f"sandbox {sandbox} holds only {incoming[0].title}")
