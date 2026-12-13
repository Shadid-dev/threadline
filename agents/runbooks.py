"""Trusted runbooks. Written by the team and kept in the repository, never taken from a signal.

The Action Drafter may only draft a rollback when a runbook exists for the affected service
and the Change Attributor is highly confident about one code change. The prerequisites are
the team's own statements for CartNow checkout:
  target_verified        the executor checks again, when the proposal is approved, that the
                         change is still the newest commit on main before it opens anything
  compatibility_checked  CartNow has no database migrations, so undoing one commit is safe
  responder_identified   H2 already requires a named person for every approval
"""
from __future__ import annotations

RUNBOOKS = {
    "checkout": {"runbook_id": "RB-CHECKOUT-ROLLBACK", "service": "checkout", "response": "rollback",
                 "repository": "Shadid-dev/cartnow",
                 "prerequisites": {"target_verified": True, "compatibility_checked": True,
                                   "responder_identified": True}},
}


def rollback_runbook(service: str | None, attribution: dict | None) -> dict | None:
    """The runbook to give the Action Drafter, or None when a rollback must not even be drafted."""
    runbook = RUNBOOKS.get(service or "")
    attribution = attribution or {}
    change = attribution.get("attributed_change_signal_id")
    if not runbook or not change or attribution.get("confidence") != "high":
        return None
    return dict(runbook, target_release=f"the commit before {change}", rollback_of=change)
