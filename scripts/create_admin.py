r"""CLI script to create or rotate a local admin account in SQLite.

Usage (PowerShell):
  .\.venv\Scripts\python.exe scripts\create_admin.py --username admin
"""

import argparse
import getpass
import os
from pathlib import Path
import sys

# Allow importing `app.*` from `backend/` when invoked from repo root.
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.core.config import get_settings  # noqa: E402
from app.services.auth import create_or_update_admin  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Create or update a local admin account.")
    parser.add_argument("--username", required=True, help="Admin username (min 3 chars)")
    parser.add_argument(
        "--password-env",
        default=None,
        help="Optional environment variable name holding the password (avoids shell history).",
    )
    args = parser.parse_args()

    if args.password_env:
        password = os.environ.get(args.password_env, "")
        if not password:
            print(f"Error: environment variable {args.password_env} is empty or unset.")
            return 1
    else:
        password = getpass.getpass("Enter admin password (min 10 chars): ")
        confirm = getpass.getpass("Confirm admin password: ")
        if password != confirm:
            print("Error: passwords did not match.")
            return 1

    settings = get_settings()
    try:
        admin = create_or_update_admin(settings.sqlite_db_path, args.username, password)
    except ValueError as exc:
        print(f"Error: {exc}")
        return 1

    print(f"Admin user '{admin.username}' (id={admin.id}) saved to {settings.sqlite_db_path}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
