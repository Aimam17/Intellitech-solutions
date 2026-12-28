# Business configurations

One file per portfolio business (proposal section 01): website, brand, offers and prices, ideal customer profile,
geography, pain points, competitors, conversion goal, channels, budgets and compliance requirements. Load one with
`mktflow-admin create-business --config <name> --owner <email>`.

* Prices are the proposal's **proposed test prices**, not confirmed pricing (each offer says so).
* Monthly budgets are the proposal's example $5,000 allocation (flooring $1,500, DevSecOps $1,250, recruitment
  $1,000, education $750, e-books $500). Accounting, clipping and Pristine Health start at $0 until set.
* `sender` is empty on purpose: outreach is refused until a verified from-address and a postal address are set.
* `launch_order` follows the proposal: flooring, DevSecOps, recruitment, accounting, education, e-books, clipping,
  health.
* Pristine Health is `regulated`: every public item needs a compliance reviewer's sign-off, and health conditions
  are never used for targeting.
* Websites use `.example` placeholders; replace them with the real sites.
