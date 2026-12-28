# AI vendors and subprocessors

The plan's requirement: approved contracts, with no unauthorized training or targeted advertising using student
records. The platform enforces the list: `EDUFLOW_APPROVED_AI_VENDORS` names the vendors with terms in place, and
production refuses to start if a configured provider is not on it (`eduflow/checks.py`). The list is logged at
startup.

| Vendor | Used for | What it receives | Setting |
|---|---|---|---|
| Anthropic (Claude) | rubric drafts, fill-in meaning checks, question drafting, tutor hints, report narratives; optional handwriting reading | answer text (no names), rubric criteria, curriculum excerpts; answer-box crops or student-uploaded pages if `ocr_provider=claude` | `anthropic` |
| AWS Textract | handwriting in answer boxes | one cropped box image at a time | `aws-textract` |
| Voyage AI | curriculum embeddings | curriculum text only, never student data | `voyage` |
| Amazon SES | sending teacher-approved reports and messages | recipient address, subject, body | AWS |
| Stripe | teacher subscriptions | the teacher's name and email; no student data | n/a |
| LMS platforms | rosters, coursework, grade passback | approved grades for that class | per school |
| Langfuse / OTLP endpoint (optional) | traces | span names, durations, ids; no content | operator |

Before adding a vendor, confirm in its contract or API terms:

* no training on inputs or outputs;
* no advertising use;
* a retention period;
* US data residency if a district requires it;
* breach notification;
* deletion on request.

Then add it to the list and to this page. Review commercial licences of optional components (PaddleOCR: Apache-2.0;
Docling: MIT). PyMuPDF is not used (AGPL).
