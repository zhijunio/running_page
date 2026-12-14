"""
Delete all activities from COROS Training Hub via teamcnapi (same as t.coros.com).

Usage:
  export COROS_ACCOUNT='phone or email'
  export COROS_PASSWORD='plain password'
  .venv/bin/python run_page/coros_clear_activities.py --yes

Or:
  .venv/bin/python run_page/coros_clear_activities.py ACCOUNT PASSWORD --yes
"""

import argparse
import asyncio
import hashlib
import os
import sys

from coros_sync import Coros


async def run_clear(account, password, only_run, dry_run, page_size):
    coros = Coros(account, password)
    await coros.init()
    try:
        if dry_run:
            activities = await coros.fetch_activity_ids_types(only_run=only_run)
            print(f"dry-run: would delete {len(activities)} activities")
            return 0

        deleted, errors = await coros.clear_all_activities(
            only_run=only_run, page_size=page_size
        )
        print(f"done: deleted={deleted} errors={errors}")
        return 1 if errors else 0
    finally:
        await coros.req.aclose()


def main():
    parser = argparse.ArgumentParser(
        description="Clear all COROS cloud activities via API (irreversible)."
    )
    parser.add_argument("account", nargs="?", help="COROS phone or email")
    parser.add_argument("password", nargs="?", help="COROS password (plain text)")
    parser.add_argument(
        "--only-run",
        dest="only_run",
        action="store_true",
        help="only delete running modes (100-103)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="count activities only, do not delete",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="required to perform deletion",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=50,
        help="activities per list request (default 50)",
    )
    options = parser.parse_args()

    account = options.account or os.environ.get("COROS_ACCOUNT")
    password = options.password or os.environ.get("COROS_PASSWORD")
    if not account or not password:
        print(
            "Set COROS_ACCOUNT / COROS_PASSWORD or pass account and password.",
            file=sys.stderr,
        )
        sys.exit(2)

    if not options.dry_run and not options.yes:
        print("Refusing to delete without --yes (or use --dry-run).", file=sys.stderr)
        sys.exit(2)

    encrypted_pwd = hashlib.md5(password.encode()).hexdigest()
    exit_code = asyncio.run(
        run_clear(
            account,
            encrypted_pwd,
            options.only_run,
            options.dry_run,
            options.page_size,
        )
    )
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
