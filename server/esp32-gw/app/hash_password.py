#!/usr/bin/env python3
"""Print a GW_AUTH_PASSWORD_HASH value for .env. Never echoes the password."""

import getpass
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from auth import hash_password  # noqa: E402  (path set above)


def main() -> int:
    password = getpass.getpass("Password: ")
    if not password:
        print("empty password refused", file=sys.stderr)
        return 1
    if getpass.getpass("Repeat: ") != password:
        print("passwords do not match", file=sys.stderr)
        return 1
    print(hash_password(password))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
