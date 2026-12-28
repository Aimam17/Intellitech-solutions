# Outreach and compliance controls

These controls support the proposal's non-negotiables and CAN-SPAM-style requirements. They are product
controls, not legal advice; each business confirms current rules for its channels and markets before launch.

## Before anything is sent

`services/outreach.py` `check_sendable` refuses a message when any of these fails:

* the business is not paused, and has a verified from-address and a postal address;
* the campaign is active and the sequence was approved by a manager;
* the contact is active, has a marketing lawful basis (`consent`, `legitimate_interest_b2b`, `existing_customer`)
  and is not suppressed (by address or domain);
* the business's daily and hourly limits and the sequence's daily limit are not reached
  (platform ceilings: 200 a day, 40 an hour; businesses can only tighten them).

## Every email

* From the business's own verified identity, with its reply-to.
* Footer: business name, postal address, why the person is receiving it, and an unsubscribe link.
* `List-Unsubscribe` and `List-Unsubscribe-Post: List-Unsubscribe=One-Click` headers.
* The unsubscribe link is a signed, stateless token; it works without signing in and takes effect at once.

## Suppression

* Unsubscribes, bounces and complaints suppress immediately and stop active sequences.
* A positive or negative reply stops the sequence for that contact; out-of-office does not count as a reply.
* Bounce and complaint suppressions cannot be removed; others only by an owner.
* Erasing a contact keeps the address on the suppression list so it is never contacted again.

## Sources and audiences

* Imports record their source and lawful basis; consent imports must include the consent text.
* Free-mail addresses are refused for B2B outreach.
* Sources that look like patient, student or candidate data are refused, and product events carrying health,
  grade or candidate fields are rejected: those people are never marketing audiences.
* Booking-page requests use a `request` basis that allows replying to the request but not marketing.

## Regulated businesses

A business marked `regulated` (Pristine Health in the configs) needs a compliance reviewer's sign-off on every
public item, health language is checked as a blocking claim, and the configuration cannot be unmarked except by an
owner. Paid search for health topics must follow the ad platform's health policies.

## Ads and spend

The platform drafts ad campaigns for approval but holds no write access to ad accounts. Spend is imported or
entered; `spend.guard` runs every 15 minutes, pauses a campaign at its total or daily cap, notifies at 80% of the
business's monthly budget and pauses the whole business at 100%. Raising a cap needs the owner.
