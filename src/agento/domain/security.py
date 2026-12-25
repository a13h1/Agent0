"""Security primitives: sensitivity tainting, trust levels, risk tiers, and hashing."""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from typing import Any


class Sensitivity(StrEnum):
    """Monotonic data-sensitivity lattice: CLOUD_OK < LOCAL_ONLY."""

    CLOUD_OK = "CLOUD_OK"
    LOCAL_ONLY = "LOCAL_ONLY"


class TrustLevel(StrEnum):
    """Provenance trust level for inputs entering the agent loop."""

    TRUSTED_USER = "TRUSTED_USER"
    UNTRUSTED_EXTERNAL = "UNTRUSTED_EXTERNAL"


class RiskTier(StrEnum):
    """Deterministic tool risk classification enforced outside the LLM."""

    L0_READ = "L0_READ"
    L1_WORKSPACE_WRITE = "L1_WORKSPACE_WRITE"
    L2_HIGH_IMPACT = "L2_HIGH_IMPACT"


class ModelTier(StrEnum):
    """Execution tiers ordered from local free to frontier cloud."""

    T0_FAST = "T0_FAST"
    T0_STRONG = "T0_STRONG"
    T1_CHEAP = "T1_CHEAP"
    T2_FRONTIER = "T2_FRONTIER"

    @property
    def is_local(self) -> bool:
        return self in (ModelTier.T0_FAST, ModelTier.T0_STRONG)


def combine_sensitivity(current: Sensitivity, incoming: Sensitivity) -> Sensitivity:
    """Monotonically combine sensitivity labels; LOCAL_ONLY always dominates."""
    if current == Sensitivity.LOCAL_ONLY or incoming == Sensitivity.LOCAL_ONLY:
        return Sensitivity.LOCAL_ONLY
    return Sensitivity.CLOUD_OK


def canonical_json(data: Any) -> str:
    """Deterministic compact JSON encoding suitable for SHA-256 hashing."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_tool_call_hash(tool_name: str, args: dict[str, Any]) -> str:
    """Compute tamper-evident SHA-256 digest of a tool invocation."""
    payload = canonical_json({"tool": tool_name, "args": args})
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_audit_event_hash(
    *,
    prev_hash: str,
    run_id: str,
    step_num: int,
    event_type: str,
    payload_json: str,
    created_at: str,
) -> str:
    """Compute SHA-256 hash-chain link for an append-only audit event."""
    material = f"{prev_hash}|{run_id}|{step_num}|{event_type}|{payload_json}|{created_at}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()
