# AI vendors and subprocessors

`FLOORFLOW_APPROVED_AI_VENDORS` names the AI vendors with terms in place; production refuses to start if a configured
provider is not on it (`floorflow/checks.py`).

| Vendor | Used for | What it receives | Setting |
|---|---|---|---|
| Anthropic (Claude) | Room hints from a photo (room type, existing floor, obstacles, site checks, as fixed choices); proposal cover notes; customer message drafts | A downscaled room photo without EXIF; room names and product names; the customer's message text with contact details redacted. Never prices to change; numbers in its output are stripped | `anthropic` |
| Self-hosted SAM 2 (optional) | Floor segmentation | The room photo, inside your own AWS account | `sam2-self-hosted` |
| Amazon SES | Sign-in links, proposals, approved messages | Recipient, subject, body | AWS |
| Stripe | Company subscriptions | Company name and owner email; no homeowner data | n/a |
| Langfuse / OTLP endpoint (optional) | Traces | Span names, durations, ids; no content | operator |

Before adding a vendor, confirm in its terms: no training on inputs or outputs, no advertising use, a retention period,
breach notification and deletion on request. Then add it to the list and this page.

Open-source components: OpenCV (Apache-2.0), three.js (MIT, licence served at `/static/LICENSE-three.txt`), ReportLab
(BSD), pypdfium2 (Apache-2.0 / BSD). SAM 2 is Apache-2.0; host it yourself.
