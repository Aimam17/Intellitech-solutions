"""One-time Google sign-in for a firm's mailbox and calendar.

Creates the OAuth token file the Gmail and Calendar adapters read. Run it on a machine with a browser:

    pip install -e ".[google]"
    python scripts/google_oauth.py --client-secrets client_secret.json --out data/google_token.json

Use an OAuth client from the firm's own Google Cloud project (Desktop app type). Only the scopes below are
requested: read/label mail, create and send drafts, read free/busy, and create calendar events.
"""

import argparse
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

from intellitech.integrations.calendar import CALENDAR_SCOPES
from intellitech.integrations.mail import GMAIL_SCOPES


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--client-secrets", required=True)
    p.add_argument("--out", default="data/google_token.json")
    args = p.parse_args()
    flow = InstalledAppFlow.from_client_secrets_file(args.client_secrets, GMAIL_SCOPES + CALENDAR_SCOPES)
    creds = flow.run_local_server(port=0)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(creds.to_json())
    out.chmod(0o600)
    print(f"Saved token to {out}. Keep it out of git; in AWS store it in Secrets Manager.")


if __name__ == "__main__":
    main()
