"""Typed domain exceptions for AgentO security and runtime invariants."""

from __future__ import annotations


class AgentOError(Exception):
    """Base error for AgentO."""


class TaintViolationError(AgentOError):
    """Raised when a LOCAL_ONLY tainted session attempts cloud egress."""


class BudgetExceededError(AgentOError):
    """Raised when a run or daily microdollar budget cap would be exceeded."""


class ApprovalIntegrityError(AgentOError):
    """Raised when an L2 approval payload fails SHA-256 or state verification."""


class WorkspaceJailError(AgentOError):
    """Raised when a file operation attempts to escape the workspace jail."""


class SSRFBlockedError(AgentOError):
    """Raised when public_http_fetch targets a disallowed scheme or private/loopback IP."""


class ProviderError(AgentOError):
    """Raised when a local or cloud LLM provider call fails."""


class RunNotFoundError(AgentOError):
    """Raised when a requested session or run does not exist."""


class ApprovalNotFoundError(AgentOError):
    """Raised when a requested approval record does not exist."""
