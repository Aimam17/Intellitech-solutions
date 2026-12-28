# Lead qualification and the claims checker

## Lead score

`mktflow/services/scoring.py` follows the proposal's weights:

| Factor | Weight | Where the value comes from |
|---|---|---|
| ICP fit | 30% | the account's industry, size, region and locations against the business's ICP |
| Intent | 25% | events (demo requested, trial, pricing page), positive replies, recorded company signals |
| Budget | 20% | what the prospect declared, otherwise a size proxy |
| Decision-maker access | 15% | the contact's title against the ICP's buyer titles |
| Timing | 10% | what the prospect declared, or recent demo requests and trials |

Score = Σ weight × value (0–100). The proposal's example (90, 75, 80, 85, 70) gives **81.5**; a test checks it.

| Band | Score | Meaning |
|---|---|---|
| prioritize | 80+ | eligible for sales follow-up first |
| nurture | 60–79 | eligible for approved sequences |
| low | below 60 | no outreach unless someone chooses it |

**Unknowns are flagged, never assumed.** A factor without evidence counts as 0, the lead shows "no evidence yet"
for it, and the score shows the maximum it could reach once the unknowns are known. Each factor stores its
evidence and who set it (`rules`, or `user:<email>`); a person's value is kept when rules run again, and a value
without evidence is flagged.

## Claims checker

`mktflow/services/claims.py` reads drafts sentence by sentence and compares them with the business's **approved
claims** (each with evidence and an optional expiry) and its **offers**.

| Finding | Severity |
|---|---|
| A figure or percentage not in an approved claim | block |
| A price not in the business's offers | block |
| Results, case studies or testimonials not approved | block |
| Superlatives ("best", "#1") and guarantees | block |
| Health or treatment language for a regulated business | block |
| `[NEEDS APPROVED CLAIM]` left by the model | block |
| An approved figure used in new wording | review |

Durations ("20-minute demo") and years are ignored. Blocking findings stop submission and publication; review
findings are shown to the approver. The model is told the same rules: use only approved claims and offers, mark
missing evidence with `[NEEDS APPROVED CLAIM]`, and use `{{first_name}}`, `{{company}}` and `{{personal_note}}`
placeholders instead of inventing details.

## Personalization

`{{personal_note}}` is filled from evidence recorded on that contact (a note with its source, such as a company
news page). When there is none, the sentence containing it is removed; a fact about one prospect is never sent to
another.
