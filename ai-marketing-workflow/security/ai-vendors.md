# AI vendors

| Vendor | Used for | Data sent |
|---|---|---|
| Anthropic (Claude) | research summaries, strategy plans, drafts, reply classification | business facts, approved claims and offers, research notes, the text of a reply; no contact lists |

* Only vendors in `approved_ai_vendors` may be configured; production refuses others at startup.
* Reply classification runs rules first (opt-out, out-of-office, bounce) so opt-outs never depend on a model.
* Model output is a draft: it is checked against approved claims and needs approval before it is published or sent.
* Per-business monthly AI budgets and per-agent caps; usage is recorded per agent and purpose (`llm_usage`).
* Prompts and outputs are not written to logs or traces.

Lead data providers (Apollo, Clay and similar) are not AI vendors but data sources: one is enabled only when its
contract allows the intended outreach use (`lead_data_provider`; CSV imports by default).
