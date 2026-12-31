"""Typed domain exceptions for AgentO security, storage, MCP, and coordinator invariants."""

from __future__ import annotations


class AgentOError(Exception):
    """Base error for AgentO."""


class TaintViolationError(AgentOError):
    """Raised when a LOCAL_ONLY tainted session attempts unauthorized cloud egress."""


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


class ProviderUncertainDeliveryError(ProviderError):
    """Raised when a network timeout or disconnect leaves cloud delivery/billing uncertain."""


class SecretStoreError(AgentOError):
    """Raised when a connector secret cannot be stored safely; never contains the secret."""


class RunNotFoundError(AgentOError):
    """Raised when a requested session or run does not exist."""


class ApprovalNotFoundError(AgentOError):
    """Raised when a requested approval record does not exist."""


class ProcessLockError(AgentOError):
    """Raised when another AgentO process already holds the data-directory lock."""


class MigrationError(AgentOError):
    """Raised when a versioned SQLite migration fails or leaves state unready."""


class ScrubMigrationIncompleteError(MigrationError):
    """Raised when egress history is requested before required scrub migration completed."""


class McpBoundaryError(AgentOError):
    """Base error for isolated local stdio MCP runtime violations."""


class McpSchemaDriftError(McpBoundaryError):
    """Raised when a pinned MCP tool is missing or its input schema hash changed."""


class McpAuthError(McpBoundaryError):
    """Raised when a provider reports authentication failure (stops retries until reconnect)."""


class McpRateLimitError(McpBoundaryError):
    """Raised when a provider returns a rate-limit error with optional retry hint."""

    def __init__(self, message: str, *, retry_after_seconds: int | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class McpSizeLimitError(McpBoundaryError):
    """Raised when an MCP page or aggregate snapshot exceeds configured byte bounds."""


class McpInvalidCursorError(McpBoundaryError):
    """Raised when a stored provider delta cursor is rejected and requires bounded resync."""


class InvalidAvailabilityError(AgentOError):
    """Raised when availability settings fail validation or are unconfigured."""


class CloudQuoteUnavailableError(AgentOError):
    """Raised when verified pricing, token bounds, or an active quote path is unavailable."""


class CloudConsentError(AgentOError):
    """Raised when one-use cloud consent is missing, expired, mismatched, or already consumed."""


class CloudQuoteOverrunError(AgentOError):
    """Raised when actual settled provider cost exceeds the approved maximum quote."""
