"""Command-line lifecycle for disposable Android emulator leases."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import pwd
import re
import signal
import sqlite3
import subprocess
import sys
from threading import Event
import time
from typing import Iterator

from .android_keeper import POLL, launch, owner_alive, snapshot
from .android_lease_store import AndroidLeases, Receipt, TERMINAL
from .backends.android import DEVICE_PROFILE
from .backends.android_adb import OwnedAdb
from .backends.android_images import installed_image, list_images
from .model import LeaseError, QuarantineError
from .private_io import private_directory, read_json, write_private_receipt


_COMMAND_PROOF_ENV = "RESOURCE_LEASE_ANDROID_COMMAND"
_RECEIPT_ENV = "RESOURCE_LEASE_ANDROID_RECEIPT"
_UNSAFE_FD_ENV = "RESOURCE_LEASE_ANDROID_UNSAFE_FD"


def _host_home() -> Path:
    # HOME and RESOURCE_LEASE_HOME are not authority selectors in this mode.
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve(strict=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="resource-lease android")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list", help="list exact IDs of installed Android images")
    acquire = commands.add_parser("acquire", help="queue or reconcile one disposable lease")
    acquire.add_argument("--image", required=True, help="exact package ID from android list")
    acquire.add_argument("--device", help="SDK hardware profile ID when the image needs one")
    acquire.add_argument("--headless", action="store_true", help="launch without a visible emulator window")
    acquire.add_argument("--create-only", action="store_true", help="require exclusive creation of a new receipt")
    acquire.add_argument("--wait", type=_wait_seconds, default=300)
    execute = commands.add_parser("exec", help="run a command without closing the lease")
    for action, subparser in (
        ("acquire", acquire), ("exec", execute),
        ("inspect", commands.add_parser("inspect", help="read lease state without renewal")),
        ("renew", commands.add_parser("renew", help="extend a still-active lease")),
        ("cancel", commands.add_parser("cancel", help="cancel a request before it becomes active")),
        ("release", commands.add_parser("release", help="fence the lease and wait for teardown")),
    ):
        subparser.add_argument("--lease", required=True, type=Path, help="path to the private receipt")
        if action != "acquire":
            subparser.add_argument("--expect-id", type=_receipt_id, help="require this exact original receipt ID")
        if action == "inspect":
            subparser.add_argument("--owned-command", action="store_true",
                                   help="require the current android exec command binding")
        if action in {"cancel", "release"}:
            subparser.add_argument("--wait", type=_wait_seconds, default=120)
    execute.add_argument("command", nargs=argparse.REMAINDER, metavar="-- COMMAND [ARG ...]")
    configure = commands.add_parser("configure", help="initialize this host once")
    configure.add_argument("--sdk", required=True, type=Path)
    configure.add_argument("--java-home", required=True, type=Path)
    return parser


def _wait_seconds(value: str) -> float:
    result = float(value)
    if not math.isfinite(result) or not 0 <= result <= 86400:
        raise argparse.ArgumentTypeError("wait must be a finite number of seconds in 0..86400")
    return result


def _receipt_id(value: str) -> str:
    if re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise argparse.ArgumentTypeError("expected 32 lowercase hexadecimal digits")
    return value


def _configure(root: Path, sdk: Path, java_home: Path) -> None:
    sdk = sdk.expanduser().resolve(strict=True)
    java_home = java_home.expanduser().resolve(strict=True)
    if not (sdk / "system-images").is_dir() or not os.access(java_home / "bin/java", os.X_OK):
        raise LeaseError("configure a local Android SDK with images and an installed JDK")
    private_directory(root)
    settings = {"sdk": str(sdk), "java_home": str(java_home)}
    try:
        write_private_receipt(root / "host.json", settings)
    except FileExistsError:
        if read_json(root / "host.json", private=True) != settings:
            raise LeaseError("Android host is already configured with different SDK/JDK paths")
    AndroidLeases(root).configure()


@contextmanager
def _cancelled() -> Iterator[Event]:
    event = Event()

    def cancel(_signum, _frame):
        event.set()

    previous = {sig: signal.signal(sig, cancel) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield event
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _stop_payload(process: subprocess.Popen) -> None:
    if process.poll() is None:
        try:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired) as error:
            if process.poll() is None:
                raise QuarantineError("lease command did not exit; release not confirmed") from error


def _read_receipt(path: Path) -> Receipt:
    return Receipt.parse(read_json(path, private=True))


def _result(root: Path, db: AndroidLeases, receipt: Receipt) -> dict:
    row = db.lookup(receipt)
    if row is None:
        raise LeaseError("Android lease request not found")
    return snapshot(root, db, row)


def _print(result: dict) -> None:
    print(json.dumps(result, sort_keys=True), flush=True)


def _acquire(args, root: Path, guards: Path, sdk: Path, java: Path, db: AndroidLeases) -> int:
    if args.device is not None and not DEVICE_PROFILE.fullmatch(args.device):
        raise LeaseError("expected an SDK hardware profile ID")
    receipt = None
    if not args.create_only:
        try:
            receipt = _read_receipt(args.lease)
        except FileNotFoundError:
            pass
    if receipt is None:
        image = installed_image(sdk, args.image)
        receipt = Receipt.create(image.package, args.device, headless=args.headless)
        try:
            write_private_receipt(args.lease, receipt.document())
        except FileExistsError:
            if args.create_only:
                _print({"schema": "resource-lease-android-acquire-v1", "outcome": "receipt_exists"})
                return 3
            receipt = _read_receipt(args.lease)
    if (receipt.image, receipt.device) != (args.image, args.device):
        raise LeaseError("existing Android lease receipt uses a different image or device")
    if receipt.headless != args.headless:
        raise LeaseError("existing Android lease receipt uses a different launch mode")
    if db.lookup(receipt) is None:
        db.register(receipt, asdict(installed_image(sdk, receipt.image)))
    deadline = time.monotonic() + args.wait
    with _cancelled() as cancelled:
        worker = None
        said_waiting = False
        while True:
            row, should_launch = db.poll_acquire(receipt)
            view = snapshot(root, db, row)
            if view["state"] == "active":
                _print(view)
                return 0
            if view["state"] in TERMINAL or view["state"] == "owner_unavailable":
                _print(view)
                return 1
            if cancelled.is_set() or time.monotonic() >= deadline:
                try:
                    db.request_stop(receipt, cancel=True)
                except LeaseError:
                    if _result(root, db, receipt)["state"] != "active":
                        raise
                _print(_result(root, db, receipt))
                return 130 if cancelled.is_set() else 1
            if should_launch:
                if worker is not None and worker.poll() not in (None, 0):
                    raise LeaseError("could not start Android lease owner")
                if worker is None or worker.poll() == 0:
                    worker = launch(root, guards, sdk, java, receipt.id, headless=receipt.headless)
            elif view["state"] == "waiting" and not said_waiting:
                print("Waiting for an Android lease…", file=sys.stderr, flush=True)
                said_waiting = True
            cancelled.wait(POLL)


def _wait_payload(args, root, sdk, db, receipt, token, endpoint, cancelled, unsafe_fd) -> int:
    if _result(root, db, receipt)["state"] != "active":
        raise LeaseError("Android lease is no longer active")
    if cancelled.is_set():
        return 130
    environment = OwnedAdb.environment(
        os.environ, int(endpoint["adb_server_socket"].rsplit(":", 1)[1]),
        serial=endpoint["adb_serial"],
    )
    environment.update(
        ANDROID_HOME=str(sdk), ANDROID_SDK_ROOT=str(sdk),
        PATH=os.pathsep.join((str(sdk / "platform-tools"), environment.get("PATH", os.defpath))),
    )
    environment[_COMMAND_PROOF_ENV] = token
    environment[_RECEIPT_ENV] = str(args.lease)
    environment[_UNSAFE_FD_ENV] = str(unsafe_fd)
    process = subprocess.Popen(args.command[1:], env=environment, pass_fds=(unsafe_fd,))
    try:
        while not cancelled.is_set():
            if _result(root, db, receipt)["state"] != "active":
                raise LeaseError("Android lease ended while running the command")
            try:
                result = process.wait(timeout=POLL)
            except subprocess.TimeoutExpired:
                continue
            return result if result >= 0 else 128 - result
        return 130
    finally:
        _stop_payload(process)


def _exec(args, root: Path, sdk: Path, db: AndroidLeases, receipt: Receipt) -> int:
    if len(args.command) < 2 or args.command[0] != "--":
        raise LeaseError("expected -- COMMAND after the exec options")
    read_fd, write_fd = os.pipe()
    try:
        os.set_blocking(read_fd, False)
        with _cancelled() as cancelled:
            token, endpoint = db.claim_command(receipt)
            uncertain = False
            try:
                result = _wait_payload(
                    args, root, sdk, db, receipt, token, endpoint, cancelled, write_fd,
                )
            except QuarantineError:
                uncertain = True
                raise
            finally:
                try:
                    # A borrower may declare one native process scope. Its
                    # missing confirmation is evidence even if the borrower died.
                    uncertain |= os.read(read_fd, 3) not in {b"", b"BC"}
                except BlockingIOError:
                    pass
                if uncertain:
                    db.mark_command_uncertain(receipt, token)
                else:
                    db.finish_command(receipt, token)
            if uncertain:
                raise QuarantineError("Android lease device-command cleanup is unconfirmed")
            return result
    finally:
        os.close(read_fd)
        os.close(write_fd)


def _stop(args, root: Path, db: AndroidLeases, receipt: Receipt) -> int:
    db.request_stop(receipt, cancel=args.action == "cancel")
    deadline = time.monotonic() + args.wait
    with _cancelled() as cancelled:
        while True:
            result = _result(root, db, receipt)
            if result["state"] in TERMINAL or result["state"] == "owner_unavailable":
                _print(result)
                return int(result["cleanup_pending"])
            if cancelled.is_set() or time.monotonic() >= deadline:
                _print(result)
                return 130 if cancelled.is_set() else 1
            cancelled.wait(POLL)


def main(argv: list[str], *, home: Path | None = None) -> int:
    parser = _parser()
    if argv[:1] == ["run"]:
        parser.error(
            "'android run' was removed. Use 'android acquire', 'android exec', and "
            "'android release' with the same --lease file. Use 'android renew' while holding a lease. "
            "See 'resource-lease android --help'."
        )
    args = parser.parse_args(argv)
    base = (home or _host_home()) / ".local/state/resource-lease"
    root = base / "android-host"
    try:
        if args.action == "configure":
            _configure(root, args.sdk, args.java_home)
            return 0
        settings = read_json(root / "host.json", private=True)
        if not isinstance(settings, dict) or set(settings) != {"sdk", "java_home"} or not all(
            isinstance(value, str) and Path(value).is_absolute() for value in settings.values()
        ):
            raise LeaseError("invalid Android host configuration")
        sdk = Path(settings["sdk"])
        if args.action == "list":
            for image in list_images(sdk):
                print(image.package)
            return 0
        args.lease = args.lease.expanduser().absolute()
        db = AndroidLeases(root)
        if args.action == "acquire":
            return _acquire(args, root, base / "guards", sdk, Path(settings["java_home"]), db)
        receipt = _read_receipt(args.lease)
        if args.expect_id is not None and receipt.id != args.expect_id:
            raise LeaseError("Android receipt identity differs from --expect-id")
        if args.action == "exec":
            return _exec(args, root, sdk, db, receipt)
        if args.action in {"cancel", "release"}:
            return _stop(args, root, db, receipt)
        if args.action == "renew":
            if not owner_alive(root, receipt.id):
                raise LeaseError("Android lease owner is unavailable")
            result = snapshot(root, db, db.renew(receipt))
            _print(result)
            return int(result["state"] != "active")
        if args.owned_command:
            row = db.command_observation(receipt, os.environ.get(_COMMAND_PROOF_ENV, ""))
            result = snapshot(root, db, row)
            if result["state"] != "active":
                raise LeaseError("Android lease is no longer active")
        else:
            result = _result(root, db, receipt)
        _print(result)
        return 0
    except (LeaseError, OSError, sqlite3.Error) as error:
        print(f"resource-lease android: {error}", file=sys.stderr)
        return 1
