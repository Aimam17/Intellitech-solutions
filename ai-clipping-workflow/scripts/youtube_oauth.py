"""One-time YouTube sign-in for a brand account. Creates the token file the YouTube publisher reads.

    pip install -e ".[google]"
    python scripts/youtube_oauth.py --client-secrets client_secret.json --account-id <ACCOUNT_ID>

Scopes requested: upload videos and read channel data. Nothing else.
"""

import argparse
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

from clipflow.integrations.publishers import YouTubePublisher


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--client-secrets", required=True)
    p.add_argument("--account-id", required=True)
    p.add_argument("--token-dir", default="data/tokens")
    a = p.parse_args()
    creds = InstalledAppFlow.from_client_secrets_file(a.client_secrets, YouTubePublisher.SCOPES).run_local_server(port=0)
    out = Path(a.token_dir) / f"youtube_{a.account_id}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(creds.to_json())
    out.chmod(0o600)
    print(f"Saved {out}. Keep it out of git; on the server, encrypt it with SOPS.")


if __name__ == "__main__":
    main()
