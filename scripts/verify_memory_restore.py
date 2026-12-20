"""Check an offline restored database against independently retained current epochs.

Keep writers stopped throughout verification and cutover. An old backup of
the local epoch directory is not an independent source of current epochs.
This command never changes a database row or replaces an epoch. It creates
per-owner read/write holds before checking, lifting only verified holds.
"""

from pathlib import Path
import argparse
import json
import os
import sqlite3
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentbridge.core import conversation_memory as memory


def _verified(local, latest, stamp):
    try:
        return memory._matches(local, stamp) and memory._matches(latest, stamp) and not latest.samefile(local)
    except OSError:
        return False


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def verify(database, latest_epochs):
    if not database.is_file() or database.is_symlink():
        raise ValueError("Expected an offline database file")
    db = sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True)
    try:
        db.execute("BEGIN IMMEDIATE")
        checks = []
        for subject, stamp in db.execute("SELECT subject,stamp FROM conversation_memory_settings"):
            local = memory._fence(db, subject)
            directory = local.parent
            directory.mkdir(mode=0o700, exist_ok=True)
            if directory.is_symlink():
                raise ValueError("Invalid local epoch directory")
            hold = local.with_suffix(".hold")
            if not hold.exists():
                fd = os.open(hold, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
            checks.append((local, latest_epochs / local.name, stamp))
        if checks:
            _sync(directory)
        # Recheck after the entire first pass, detecting a new revocation
        # while other owners were being inspected. Never copy old stamps.
        accepted = [check for check in checks if _verified(*check)]
        verified = 0
        for check in accepted:
            if _verified(*check):
                check[0].with_suffix(".hold").unlink()
                verified += 1
        if checks:
            _sync(directory)
        return {"checked": len(checks), "verified": verified, "blocked": len(checks) - verified}
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--latest-epochs", type=Path, required=True)
    args = parser.parse_args()
    try:
        status = verify(args.database, args.latest_epochs)
    except (OSError, sqlite3.Error, ValueError):
        print("Memory restore verification incomplete. Keep the service stopped.", file=sys.stderr)
        return 2
    print(json.dumps(status))
    return int(bool(status["blocked"]))


if __name__ == "__main__":
    raise SystemExit(main())
