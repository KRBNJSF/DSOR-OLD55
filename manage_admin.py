"""Manage CMS access for an account in this server checkout."""

import sys

import run


run.load_env()
run.load_package()

from dso_server.services.admin import main


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]) or 0)
