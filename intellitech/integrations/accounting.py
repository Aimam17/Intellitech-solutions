"""Accounting system of record adapters.

The firm's accounting software stays the system of record. Bots only stage and propose; an approved
proposal is posted through one of these adapters. ``StagingOnlyLedger`` is the default for the pilot:
approved entries are marked approved and exported for the accountant to post by hand.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date
from decimal import Decimal


@dataclass
class ExpenseEntry:
    txn_date: date
    vendor: str
    amount: Decimal
    category: str
    memo: str | None
    reference: str  # staged transaction id, used as an idempotency reference in the target system


class LedgerAdapter(ABC):
    name = "base"

    @abstractmethod
    def post_expense(self, entry: ExpenseEntry) -> str | None:
        """Post an approved expense. Return the external id once the system confirms, or None if not posted."""


class StagingOnlyLedger(LedgerAdapter):
    name = "staging_only"

    def post_expense(self, entry):
        return None  # nothing leaves the platform; the accountant posts from the export


class QuickBooksLedger(LedgerAdapter):
    """Placeholder for QuickBooks Online (Purchase endpoint, OAuth 2.0). Not enabled in the pilot."""

    name = "quickbooks"

    def __init__(self, realm_id: str, access_token: str):
        self.realm_id = realm_id
        self.access_token = access_token

    def post_expense(self, entry):
        raise NotImplementedError(
            "QuickBooks posting is phase 2. Confirm API access, the chart-of-accounts mapping and the firm's "
            "sign-off before enabling it."
        )
