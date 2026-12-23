"""What the interceptor says about everything other than approving a proposal.

An operator has many other ways to reach a customer's card: edit the policy or
replace it, take the guard off, send the key elsewhere through a provider's
profile, or create a sandbox that starts out open. None of them may work.

These functions get the gateway's payload as it was sent. Names in it that
somebody chose (rules, settings of the guard) are compared as written.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from countersign.attachment import attachment_problem
from countersign.config import Settings, Tenant
from countersign.decisions import Grounds, customer_of_sandbox, outside_scope, single_customer
from countersign.profiles import profile_problem
from countersign.reach import own_fields, policy_reaches, rule_reaches
from countersign.scope import ScopeError
from countersign.verdicts import Decision, Refused, allow, answers, deny

AUTO_APPROVAL_SETTING = "proposal_approval_mode"
MANUAL_MODE = "manual"
NARROWING_OPERATIONS = frozenset({"remove_rule", "remove_endpoint", "remove_binary", "add_deny_rules"})


def _needs_payer(settings: Settings, what: str) -> Refused:
    opens = "one exact request signed by its owner" if settings.service else "a charge signed by the paying customer"
    return Refused("needs_payer", f"{what} would reach {settings.place}. Only {opens} opens that")


def _added_rules(merges: Sequence[Any]) -> list[Any]:
    """The rules a list of merge operations adds, as they were sent. An operation nobody knows is refused."""
    rules: list[Any] = []
    for merge in merges:
        for kind, body in own_fields(merge).items():
            if kind in NARROWING_OPERATIONS:
                continue
            fields = own_fields(body)
            if kind == "add_rule":
                rules.append(fields.get("rule"))
            elif kind == "add_allow_rules":
                target = own_fields(fields.get("target"))
                rules.append({"endpoints": [{"host": target.get("host"), "ports": target.get("ports")}]})
            else:
                raise Refused("unknown_operation", f"unknown policy operation {kind!r}")
    return rules


def _switches_on_auto_approval(change: Mapping[str, Any]) -> bool:
    if change.get("setting_key") != AUTO_APPROVAL_SETTING:
        return False
    if change.get("setting_value") is None:
        return not change.get("delete_setting")
    return own_fields(change["setting_value"]).get("string_value") != MANUAL_MODE


def _require_guard(policy: Any, settings: Settings, tenant: Tenant) -> None:
    problem = attachment_problem(policy, settings, tenant)
    if problem:
        raise Refused("guard_missing", problem)


@answers
def decide_policy_change(authority: Grounds, payload: Mapping[str, Any]) -> Decision:
    """UpdateConfig: settings, single rules and whole policies. Every part is judged.

    Who asks makes no difference: the same holds for the operator, for this
    project's own page and for a sandbox that reports its own start-up policy.
    """
    settings, change = authority.settings, own_fields(payload)
    if _switches_on_auto_approval(change):
        return deny("auto_approval", "automatic approval would bypass the customer's signature")
    policy, merges = change.get("policy"), change.get("merge_operations") or []
    if change.get("global") and (policy is not None or merges):
        return deny("global_policy", "a gateway-wide policy would replace every customer's rules")
    if any(rule_reaches(rule, settings) for rule in _added_rules(merges)):
        raise _needs_payer(settings, "this rule")
    if policy is not None:
        if policy_reaches(policy, settings):
            raise _needs_payer(settings, "this policy")
        tenant = customer_of_sandbox(authority, str(change.get("sandbox") or ""))
        if tenant is not None:
            _require_guard(policy, settings, tenant)
    return outside_scope(settings, "change")


@answers
def decide_draft_edit(authority: Grounds, proposed_rule: Any) -> Decision:
    """EditDraftChunk: a pending proposal may not be edited into a charge."""
    if rule_reaches(proposed_rule, authority.settings):
        raise _needs_payer(authority.settings, "the edited rule")
    return outside_scope(authority.settings, "edited rule")


@answers
def decide_profile_change(authority: Grounds, payload: Mapping[str, Any]) -> Decision:
    """Import/UpdateProviderProfiles: a profile decides where a key is sent."""
    call = own_fields(payload)
    items = call["profiles"] if "profiles" in call else [call.get("profile")]
    if not isinstance(items, list) or not items:
        raise Refused("profile_changed", "a profile call without a profile is refused")
    problems = [profile_problem(own_fields(item).get("profile"), authority.settings) for item in items]
    found = [problem for problem in problems if problem]
    if found:
        raise Refused("profile_changed", "; ".join(found))
    return allow("profile_as_registered", "customers' profiles are as registered")


def _customers_of(authority: Grounds, providers: Sequence[Any]) -> tuple[Tenant, ...]:
    if not all(isinstance(name, str) and name for name in providers):
        raise Refused("provider_changed", "a provider without a readable name is refused")
    try:
        return authority.scope.customers_of_providers(providers)
    except ScopeError as exc:
        raise Refused("lookup_failed", f"cannot tell whose keys are involved: {exc}") from exc


@answers
def decide_provider_update(authority: Grounds, payload: Mapping[str, Any]) -> Decision:
    """UpdateProvider: of a customer's provider only the key itself can be replaced."""
    provider = own_fields(own_fields(payload).get("provider"))
    name, kind = own_fields(provider.get("metadata")).get("name"), str(provider.get("type") or "")
    tenants = _customers_of(authority, [name])
    named = authority.settings.tenant_for_profile(kind)
    owner = tenants[0] if tenants else named
    if owner is None:
        return allow("outside_scope", f"provider {name} is not a customer's")
    if provider.get("config") or kind not in ("", owner.profile):
        raise Refused("provider_changed", f"of the provider of {owner.title} only the key can be replaced")
    return allow("key_replaced", f"the key used for {owner.title} is replaced; nothing else changes")


@answers
def decide_provider_secrets(authority: Grounds, payload: Mapping[str, Any]) -> Decision:
    """ConfigureProviderRefresh, RotateProviderCredential: other ways to change what a key is."""
    name = own_fields(payload).get("provider")
    if _customers_of(authority, [name]):
        raise Refused("provider_changed", "the key used for a customer is only ever set by the host")
    return allow("outside_scope", f"provider {name} is not a customer's")


@answers
def decide_sandbox_create(authority: Grounds, payload: Mapping[str, Any]) -> Decision:
    """CreateSandbox: one customer at most, Stripe closed, the guard on."""
    settings, spec = authority.settings, own_fields(own_fields(payload).get("spec"))
    policy = spec.get("policy")
    tenant = single_customer(_customers_of(authority, spec.get("providers") or []), "the new sandbox")
    if policy is not None and policy_reaches(policy, settings):
        raise _needs_payer(settings, "the new sandbox's policy")
    if tenant is None:
        return outside_scope(settings, "the new sandbox")
    _require_guard(policy, settings, tenant)
    return allow("guard_attached", f"the new sandbox belongs to {tenant.title} and has the guard on")


@answers
def decide_provider_attach(authority: Grounds, sandbox: str, provider: str) -> Decision:
    """AttachSandboxProvider: a running sandbox may lack the guard, so it never gets a customer's key."""
    if _customers_of(authority, [provider]):
        raise Refused(
            "attach_at_creation",
            f"{provider} belongs to a customer; a sandbox gets it when it is created, together with the guard",
        )
    return allow("outside_scope", f"{provider} is not a customer's; {sandbox} may have it")
