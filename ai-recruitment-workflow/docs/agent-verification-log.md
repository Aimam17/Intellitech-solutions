# Agent verification log

An agent is **verified** when it has passed agent-check with the fake model (CI, on every change) and with the real
model, and a founder has read the outputs the report lists. Rows are added by
`recruitops-admin agent-signoff --report <live agent-check.json> --agent <name> --by "<name>"` and committed through a
pull request, so every sign-off is reviewed. A later change to an agent's code means checking it again.

| Signed on | Agent | Verified by | Live report (sha256) | Report time | Notes |
| --- | --- | --- | --- | --- | --- |
