"""Fail-closed guardian-LLM review for unattended approval contexts (cron smart/always_llm)."""

from __future__ import annotations

from typing import Any

UNATTENDED_LLM_MODES = frozenset({"smart", "always_llm"})


def unattended_modes(gate_module: Any) -> list[tuple[Any, str]]:
    """Resolve each live mode once for this decision, including stacked contexts."""
    return [(ctx, ctx.mode()) for ctx in gate_module._unattended_contexts()]


def unattended_smart_gate(
    gate_module: Any,
    spec: Any,
    command: str,
    description: str,
    pattern_key: str,
    pattern_keys: list[str],
    session_key: str,
) -> dict:
    """Fail-closed guardian-LLM gate for unattended contexts (cron ``smart`` / ``always_llm``).

    Scan-incomplete and manual-only classes fail closed without calling the guardian. Only an
    explicit ``APPROVE`` verdict permits execution; ``DENY``, ``ESCALATE``, and errors all block.
    """
    if gate_module._SCAN_INCOMPLETE_DESCRIPTION in pattern_keys:
        return gate_module._scan_incomplete_block(gate_module._NO_REVIEWER_PRESENT)
    if not gate_module.SMART_MANUAL_ONLY_DESCRIPTIONS.isdisjoint(pattern_keys):
        return gate_module._denied(
            f"BLOCKED: {description} requires explicit human approval and cannot be "
            "approved automatically by smart approval in an unattended session.",
            pattern_key=pattern_key, description=description, outcome="blocked", noun=spec.noun,
        )
    result, _ = gate_module._smart_gate(
        spec, command, description, pattern_key, pattern_keys, session_key, human_present=False,
    )
    if result is not None and result["approved"]:
        return result
    if result is None:
        # The interactive gate would ask a human to resolve an escalation.
        gate_module._record_denial(session_key)
        reason = "The guardian could not verify safety with no user present."
    else:
        reason = f"The {spec.noun} was assessed as unsafe or off-policy."
    return gate_module._denied(
        f"BLOCKED by smart approval: {description}. {reason} Do NOT retry."
        f"{gate_module._denial_breaker_addendum(session_key)}",
        pattern_key=pattern_key, description=description, outcome="blocked", noun=spec.noun, smart_denied=True,
    )


def unattended_command_review(gate_module: Any, command: str) -> dict:
    """Apply deny rules before asking the guardian about a scheduled command."""
    contexts = unattended_modes(gate_module)
    always = any(mode == "always_llm" for _, mode in contexts)
    if not always and gate_module._command_matches_permanent_allowlist(command):
        return gate_module._allowlisted(command)
    for ctx, mode in contexts:
        if mode == "deny" and (result := gate_module._unattended_deny(command, ctx)) is not None:
            return result
    if not always and not any(mode == "smart" for _, mode in contexts):
        return gate_module._approved()

    findings = gate_module._command_findings(command)
    if any(not ctx.person_asked for ctx, _ in contexts):
        keys = {key for key, _ in findings}
        findings.extend((key, f"remote repository write ({key})")
                        for key in gate_module.detect_remote_writes(command) if key not in keys)
    if not always:
        findings = [(key, desc) for key, desc in findings if not gate_module._is_permanently_approved(key)]
        if not findings:
            return gate_module._approved()
    if not findings:
        findings = [("cron_always_llm", "cron always_llm review")]
    return unattended_smart_gate(
        gate_module, gate_module._COMMAND_GATE, command=command,
        description="; ".join(desc for _, desc in findings),
        pattern_key=findings[0][0], pattern_keys=[key for key, _ in findings],
        session_key=gate_module.get_current_session_key(),
    )
