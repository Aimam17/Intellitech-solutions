# The demo agency

`recruitops-admin seed-demo --owner you@yourcompany.com` creates **Demo Talent Partners** (slug `demo`; change it with
`--slug` and `--name`), a Scale agency full of invented data, for sales calls and for trying the platform:

* 3 clients with contacts, one with signed direct-hire terms;
* 5 roles (3 direct hire, 2 contract), with criteria drafted by the qualification agent and approved;
* 20 invented candidates who applied through the public job pages with PDF résumés;
* evidence reports for two candidates per role (moved to screening);
* 3 inbox inquiries from the public forms;
* a candidate brief, and that search shared with the client through a 30-day grant;
* a contract engagement with an approved timesheet, its client invoice and supplier bill.

It all goes through the real API and worker, so it shows what the agents actually produce. With the fake model
(`RECRUITOPS_LLM_PROVIDER=fake`) it costs nothing. With Claude configured, the drafts are real model output, billed
against the demo agency's AI budget.

## It never contacts anyone

* The agency carries `settings.demo`. `providers` gives a demo agency fake mail, calendar and text providers whatever
  the platform is configured with, so nothing is sent from a connected Gmail or Twilio account.
* It stays in test-data mode for good: only example.com, example.org, example.net and .test addresses can be added,
  and paying or finishing onboarding never unlocks live data.
* While seeding, the worker loop runs only the demo agency's jobs.

The `--owner` address is the person who signs in to the demo. The seed also adds two invented staff members
(`alex.recruiter@demo.example.com`, `jamie.lead@demo.example.com`) who appear as the authors of its work.

The command refuses a slug that already exists. To rebuild a demo, delete the old agency first or choose a new slug.

Every person, company and figure in the demo is invented. The prices and fees in it are illustrative.
