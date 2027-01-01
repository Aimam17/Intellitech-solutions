# Opt-in interview text reminders

Candidates can ask for a text message the day before each scheduled interview. It is off unless the candidate turns
it on themselves; staff cannot turn it on for them.

## For the candidate

In the portal (`GET/PUT/DELETE /portal/api/candidate/text-reminders`) the candidate enters a US or Canadian mobile
number and ticks a box under the consent text:

> Text me interview reminders from {agency} at the number I entered. Up to one message per scheduled interview;
> message and data rates may apply. Reply STOP to stop or HELP for help. Agreeing is not a condition of any
> application.

That records consent `sms_reminders` (version `2026-12-v1`) like every other consent, with the time and how it was
given. Turning reminders off in the portal, or replying STOP (or STOPALL, UNSUBSCRIBE, CANCEL, END, QUIT, REVOKE,
OPTOUT), revokes the consent and clears the number. To turn them on again, the candidate opts in again in the portal.

## What a reminder says

> {agency}: reminder of your interview Tue Jan 5 at 2:00 PM EST (45 min). Details are in your candidate portal. Reply
> STOP to stop these texts.

It never names the employer, the role or the interviewers, because a text can show on a locked screen.

## How it runs

* The scheduler queues `interview.sms_reminder_sweep` (interview agent) every hour while text reminders are on.
* The sweep finds scheduled interviews starting in about `RECRUITOPS_SMS_REMINDER_HOURS` (24) for candidates with
  consent, and queues one `interview.sms_reminder` per interview. The job key includes the start time: a repeated
  sweep never sends twice, and a rescheduled interview gets a new reminder.
* The reminder checks consent again just before sending. If the provider is down it retries every 10 minutes until
  the interview starts.
* Sends are audited (`sms_reminder.sent`, with the provider's message id). Logs never carry a number or message text.

## Setup

| Setting | Values |
|---|---|
| `RECRUITOPS_SMS_PROVIDER` | `off` (default: no opt-in shown), `fake` (local runs and tests: texts kept in memory), `twilio` |
| `RECRUITOPS_TWILIO_ACCOUNT_SID`, `RECRUITOPS_TWILIO_AUTH_TOKEN`, `RECRUITOPS_TWILIO_FROM_NUMBER` | Twilio credentials, in the integrations secret |

In Terraform set `sms_provider = "twilio"`. In Twilio, point the sending number's incoming-message webhook at
`https://<your domain>/webhooks/sms/twilio`. The app checks every request's `X-Twilio-Signature` against the auth
token and refuses unsigned ones. Twilio's built-in STOP handling also blocks further messages at the carrier level.

US sending needs a registered A2P 10DLC campaign (or a verified toll-free number) before carriers deliver messages.
The consent text and message wording above are a starting point: have counsel confirm them against the TCPA and any
state rules before turning text reminders on. Demo agencies always use the fake provider.
