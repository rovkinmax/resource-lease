"""Entry point for disposable Android emulator leases."""
import argparse
import sys

from .android_cli import main as android_main


def entrypoint():
    args = sys.argv[1:]
    if args[:1] == ["android"]:
        return android_main(args[1:])
    parser = argparse.ArgumentParser(
        prog="resource-lease", description="Lease a fresh Android emulator.",
    )
    parser.add_argument("command", choices=("android",), help="Android emulator lease commands")
    parser.parse_args(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(entrypoint())
