# Governance: rights, child safety and platform rules

This guide maps the platform's controls to the risks in the specification (section 12). It is not legal advice.
Platform terms change, so check the KDP, Shopify and advertising terms the controls rely on before launch and at
least quarterly.

## Originality and rights

| Control | Where |
|---|---|
| Characters, titles and brands owned by others are refused: in ideas, character names, franchises, prompts, manuscripts, listing keywords | `content/safety_policy.json` → `third_party_ip`; `content.scan`; `policy.py` (`content.third_party_ip` is FORBIDDEN) |
| No imitation of living authors' styles | `living_author_style` list; writer guardrail prompt |
| Every asset has a rights record: origin, provider, model, terms, commercial-use flag, prompt hash, the assets it was derived from | `AssetRight`, `assets.save_asset` |
| Licensed music and art are used only after a person verifies the licence | `POST /assets/{id}/verify-license`; QA `rights_and_provenance` |
| Characters stay consistent: prompts come from the approved character bible; reference sheets are passed to every illustration | `agents/studio.py`; QA `visual_consistency` |
| New stories are checked against the studio's own catalog for overlap (word 5-gram similarity) | QA `originality` |
| Franchise names must be trademark-checked by a publisher before anything is published | `POST /franchises/{id}/trademark-check`; QA `trademark_clearance` |
| The studio's human creative contribution is recorded and printed in each book's AI statement | `Story.human_contribution`; QA `marketplace_disclosure` |

Copyright protection for AI-generated material depends on meaningful human authorship. Editors should make real
creative choices: selecting and shaping ideas, revising text, directing and rejecting art. Record those choices in
the story's contribution note.

## Child safety and editorial review

- The content policy (`content/safety_policy.json`), owned by the editors:
  - **Blocked themes** fail QA.
  - **Unsafe imitation** fails QA. These are behaviours that would be dangerous for a child to copy.
  - **Review terms** ask an editor to look closely.
- Age bands set page counts, words per page, sentence length and video length:

  | Ages | Pages | Video |
  |---|---|---|
  | 2–4 | 12–20 | 2–4 min |
  | 3–6 | 16–32 | 3–6 min |
  | 4–6 | 20–32 | 4–6 min |
  | 6–8 | 24–40 | 5–10 min |
  | 8–10 | 40–80 | 8–15 min |

  The MVP starts with ages 3–6.
- People approve every idea, character, manuscript version and final book and video. Final sign-off needs every
  checklist item confirmed, for example "read every page aloud", "no unsafe behaviour" and "captions accurate".

## Children's privacy (COPPA)

The store sells to adults: parents, educators and gift buyers. It does not collect personal information from
children.
- Orders hold the buyer's email (for delivery) and, for physical items, a shipping address. Both are erased after
  the retention period (default 400 days; `order_pii_days`) or on a Shopify `customers/redact` request.
- Download pages ask for nothing.
- `children.collect_personal_data` and `ads.target_children` are FORBIDDEN in the policy table. Campaign audiences
  below 18, or described as children, are refused.

The FTC's amended COPPA Rule took effect on 23 June 2025, and operators had until 22 April 2026 to comply.
Get counsel's review before adding anything child-facing, such as a reading app, accounts, personalized books
built from a child's name or photo, or school licensing.

## Amazon KDP

- **No unofficial automation.** KDP has no general publishing API. The Amazon agent prepares a package and a person
  uploads it (`kdp.unofficial_automation` is FORBIDDEN).
- **AI disclosure.** KDP asks publishers to disclose AI-generated text, images and translations. Content that a
  person wrote and then refined with AI tools ("AI-assisted") does not need disclosure. Each package's
  `metadata.json` holds the disclosure answers from the story's flags. Both flags default to "AI-generated"
  because the writer and illustrator agents generate the first drafts.
- **KDP Select** requires the e-book to be sold exclusively on Amazon, including off the studio's own website. The
  platform refuses Select enrolment while the story's e-book is on sale in the Shopify store.
- **Royalties.** The 70% e-book option applies from $2.99 to $12.99 on Amazon.com, less a delivery cost per
  megabyte. The Amazon agent estimates the royalty in the package, and price changes outside the band are flagged
  in the approval.
- **Print files:**
  - Interiors have 0.125" bleed on the outside edge and 0.25" extra height.
  - Text sits inside a safe area of at least 0.375" (more at the gutter).
  - Images are checked at 300 DPI and all fonts are embedded.
  - Page counts are even, with a 24-page minimum.
  - Covers are bleed + back + spine + front + bleed wide.

  Artwork generated below print resolution is upscaled and flagged. Order a printed proof before release.

## Shopify

- New custom apps (since 1 January 2026) are created in the Dev Dashboard. They exchange the client ID and secret
  for an Admin API token with the client-credentials grant, and the adapter refreshes the token as it expires.
- Products are created as drafts and published only after approval.
- Every webhook is verified (`X-Shopify-Hmac-Sha256`) and deduplicated by webhook id. The mandatory privacy topics
  are handled: `customers/redact` erases buyer data; `customers/data_request` and `shop/redact` open a task.
- Digital delivery uses the platform's own signed links:
  - Each link is a random token, stored only as an HMAC.
  - Links expire (30 days) and are capped (10 downloads).
  - Links are revoked on a full refund.

## Money

- Per-agent monthly caps and a per-story cap. Paid work stops before a cap would be exceeded.
- Ad campaigns have a daily cap per campaign and a monthly cap across all campaigns. Both are checked again at
  approval, and spend stops a campaign at its total budget.
- Purchase orders, refunds and price changes always need an approver who is not the requester.

## Audit

Every agent action, approval, state change, licence verification, download and webhook effect is written to
`audit_events`. The log holds references and decisions, not manuscripts or customer messages.
