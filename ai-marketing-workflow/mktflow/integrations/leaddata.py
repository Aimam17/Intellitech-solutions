"""Lead data providers: where company and contact data may come from besides imports and inbound forms.

Only contracted, authorized sources: a provider is used only when configured with a key and a contract that allows
outreach use. Every record keeps its source. Scraping websites or social networks for personal data is not done.

* ``NoLeadData`` (default): discovery runs from CSV imports (for example exports from Apollo, Clay or Crunchbase
  under their terms), inbound forms and the CRM.
* ``FakeLeadData``: example companies on reserved ``.test`` domains for development and demos.
* ``ApolloLeadData``: placeholder for a contracted API connection; until it is mapped and reviewed, use Apollo's
  CSV export with the importer.
"""

from __future__ import annotations

from abc import ABC, abstractmethod


class LeadDataUnavailable(RuntimeError):
    pass


class LeadData(ABC):
    name = "base"

    @abstractmethod
    def search(self, icp: dict, limit: int = 25) -> list[dict]:
        """Companies matching the ICP: [{"name", "domain", "industry", "employees", "locations", "region",
        "signals": [{"type", "detail", "source", "observed_on"}], "contacts": [{"first_name", "last_name", "title",
        "email"}]}]."""


class NoLeadData(LeadData):
    name = "none"

    def search(self, icp, limit=25):
        raise LeadDataUnavailable("no lead data provider is configured: import a CSV from an authorized source instead")


class FakeLeadData(LeadData):
    name = "fake"

    def search(self, icp, limit=25):
        industry = (icp.get("industries") or ["services"])[0]
        region = (icp.get("regions") or ["US"])[0]
        out = []
        for i in range(min(limit, 6)):
            dom = f"example-{industry.replace(' ', '-')}-{i + 1}.test"
            out.append({"name": f"Example {industry.title()} Co {i + 1}", "domain": dom, "industry": industry,
                        "employees": 12 + 15 * i, "locations": 1 + i % 3, "region": region,
                        "signals": [{"type": "hiring", "detail": "job posting for an office manager", "source": "fake provider",
                                     "observed_on": "2026-12-01"}] if i % 2 == 0 else [],
                        "contacts": [{"first_name": f"Alex{i + 1}", "last_name": "Example", "title": "Owner" if i % 2 else "Operations Manager",
                                      "email": f"alex{i + 1}@{dom}"}]})
        return out


class ApolloLeadData(LeadData):  # pragma: no cover - needs a contract and field mapping review
    name = "apollo"

    def __init__(self, api_key: str):
        self.api_key = api_key

    def search(self, icp, limit=25):
        raise LeadDataUnavailable("the Apollo API connection is not enabled in the MVP: export a CSV from Apollo and import it")
