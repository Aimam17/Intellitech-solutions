"""Credential and employment verification providers.

Only candidate-authorized checks through approved providers. Results are objective comparisons of what the
candidate stated with what the source reports; any difference becomes a task for a person. Identity checks use
document verification from the provider, never facial-expression, voice or behavioural analysis.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class VerificationResult:
    status: str  # pending, consistent, discrepancy, unable_to_verify
    reported: dict = field(default_factory=dict)  # what the source says (minimal)
    discrepancies: list[str] = field(default_factory=list)


class VerificationProvider(ABC):
    name = "base"
    consumer_report = False  # True for consumer reporting agencies (FCRA applies)

    @abstractmethod
    def request(self, kind: str, claim: dict, subject: dict) -> str: ...

    @abstractmethod
    def result(self, ref: str) -> VerificationResult: ...


class FakeVerification(VerificationProvider):
    """Deterministic: claims containing 'MISMATCH' come back with a discrepancy; 'UNKNOWN' cannot be verified."""

    name = "fake"
    _requests: dict[str, dict] = {}

    def request(self, kind, claim, subject):
        ref = f"vf-{len(self._requests) + 1}"
        self._requests[ref] = {"kind": kind, "claim": claim}
        return ref

    def result(self, ref):
        claim = self._requests[ref]["claim"]
        text = " ".join(str(v) for v in claim.values())
        if "UNKNOWN" in text:
            return VerificationResult("unable_to_verify", {}, [])
        if "MISMATCH" in text:
            reported = {k: (f"{v} (source differs)" if k in ("title", "end", "credential") else v) for k, v in claim.items()}
            return VerificationResult("discrepancy", reported, [f"{k}: stated '{v}', source reports something different"
                                                                for k, v in claim.items() if k in ("title", "end", "credential")])
        return VerificationResult("consistent", dict(claim), [])


class ManualVerification(VerificationProvider):
    """A person checks the source (registrar, certification body lookup, former employer) and records the
    result in the dashboard. The agent only opens the task."""

    name = "manual"

    def request(self, kind, claim, subject):
        return "manual"

    def result(self, ref):
        return VerificationResult("pending")
