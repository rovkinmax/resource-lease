from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import errno
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event, current_thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from resourcelease.admission import Admission
from resourcelease.android_cli import _acquire, _read_receipt, main
from resourcelease.android_lease_store import AndroidLeases, Receipt
from resourcelease.backends import android_adb
from resourcelease.backends.android_images import installed_image
from resourcelease.cli import read_json, write_private_receipt
from resourcelease.model import LeaseError
from resourcelease.service import Guard
from test_resource_lease_android import make_fake_android_sdk


PACKAGE = "system-images;android-36.1;google_apis_playstore;arm64-v8a"
_CLI = """
from pathlib import Path
import sys
from resourcelease.android_cli import main
raise SystemExit(main(sys.argv[2:], home=Path(sys.argv[1])))
"""


class AndroidReceiptPublicationTests(unittest.TestCase):
    def test_same_path_contenders_register_the_published_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "lease.json"
            args = SimpleNamespace(lease=path, image=PACKAGE, device=None, wait=0)
            blocked = Event()
            proceed = Event()
            coordinator = current_thread()
            fdopen = os.fdopen
            db = Mock()
            db.lookup.return_value = None
            db.poll_acquire.return_value = ({}, False)

            def pause_writer(*args, **kwargs):
                if current_thread() is not coordinator:
                    blocked.set()
                    if not proceed.wait(10):
                        raise TimeoutError("receipt writer was not resumed")
                return fdopen(*args, **kwargs)

            with (
                patch("resourcelease.cli.os.fdopen", side_effect=pause_writer),
                patch("resourcelease.android_cli.installed_image", return_value=SimpleNamespace(package=PACKAGE)),
                patch("resourcelease.android_cli.asdict", return_value={}),
                patch("resourcelease.android_cli._cancelled", side_effect=lambda: nullcontext(Event())),
                patch("resourcelease.android_cli.snapshot", return_value={"state": "active"}),
                patch("resourcelease.android_cli._print"),
                ThreadPoolExecutor(max_workers=1) as executor,
            ):
                first = executor.submit(_acquire, args, root, root, root, root, db)
                try:
                    self.assertTrue(blocked.wait(10))
                    self.assertFalse(path.exists())
                    self.assertEqual(_acquire(args, root, root, root, root, db), 0)
                    published = _read_receipt(path)
                finally:
                    proceed.set()
                self.assertEqual(first.result(timeout=10), 0)
            self.assertEqual([call.args[0] for call in db.register.call_args_list], [published, published])
            self.assertEqual(_read_receipt(path).id, published.id)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(root.iterdir()), [path])

    def test_process_exit_before_publication_leaves_final_name_available(self):
        child = """
import os
from pathlib import Path
import sys
from unittest.mock import patch
from resourcelease.cli import write_private_receipt
with patch("resourcelease.cli.os.fdopen", side_effect=lambda *args: os._exit(42)):
    write_private_receipt(Path(sys.argv[1]), {})
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lease.json"
            result = subprocess.run([sys.executable, "-c", child, str(path)], timeout=10)
            self.assertEqual(result.returncode, 42)
            self.assertFalse(path.exists())
            original = Receipt.create(PACKAGE, None)
            write_private_receipt(path, original.document())
            with self.assertRaises(FileExistsError):
                write_private_receipt(path, Receipt.create(PACKAGE, None).document())
            self.assertEqual(_read_receipt(path).id, original.id)

    def test_existing_invalid_bytes_are_not_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lease.json"
            path.touch(mode=0o600)
            path.write_bytes(b"invalid receipt")
            with self.assertRaises(FileExistsError):
                write_private_receipt(path, Receipt.create(PACKAGE, None).document())
            self.assertEqual(path.read_bytes(), b"invalid receipt")


class RetiredAndroidRunTests(unittest.TestCase):
    def test_reports_replacement_without_using_host_or_payload(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            marker = root / "payload-ran"
            for arguments in (["--help"], [
                "--image", PACKAGE, "--", sys.executable, "-c",
                f"from pathlib import Path; Path({str(marker)!r}).touch()",
            ]):
                with self.subTest(arguments=arguments):
                    result = subprocess.run(
                        [sys.executable, "-B", "-c", _CLI, str(root), "run", *arguments],
                        capture_output=True, text=True, timeout=10, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(
                        "'android run' was removed. Use 'android acquire', 'android exec', and "
                        "'android release' with the same --lease file. Use 'android renew' while holding a lease.",
                        result.stderr,
                    )
                    self.assertNotIn(str(marker), result.stderr)
                    self.assertEqual(list(root.iterdir()), [])


class PrivateAdbListenerTests(unittest.TestCase):
    def test_allocator_skips_occupied_default_and_unsettled_ports(self):
        with tempfile.TemporaryDirectory() as temporary:
            guards = Path(temporary)
            occupied, default, marked, available = [Mock(spec=socket.socket) for _ in range(4)]
            occupied.bind.side_effect = OSError(errno.EADDRINUSE, "occupied")
            default.getsockname.return_value = ("127.0.0.1", 5037)
            marked.getsockname.return_value = ("127.0.0.1", 49153)
            available.getsockname.return_value = ("127.0.0.1", 49154)
            key = "tcp-port:49153"
            with Guard(guards, (key,), "previous", "old-generation"):
                pass  # The original processes/locks vanished, but custody is still unknown.
            with patch.object(android_adb.socket, "socket", side_effect=[occupied, default, marked, available]):
                listener, guard = android_adb.reserve_listener(guards, "new-generation", Event())
            try:
                for rejected in (occupied, default, marked):
                    rejected.close.assert_called_once_with()
                    rejected.listen.assert_not_called()
                self.assertIs(listener, available)
                self.assertTrue(guard.marked)
                marker = guards / (hashlib.sha256(key.encode()).hexdigest() + ".lock")
                self.assertEqual(json.loads(marker.read_bytes())["lease"], "old-generation")
                guard.clear()
            finally:
                listener.close()
                guard.__exit__(None, None, None)


class SeparateAndroidLeaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.sdk = make_fake_android_sdk(self.home / "fixture")
        package = self.sdk.sdk_root.joinpath(*PACKAGE.split(";"))
        package.mkdir(parents=True)
        (package / "system.img").write_bytes(b"exact installed image")
        (package / "package.xml").write_text(
            f'<repository><localPackage path="{PACKAGE}"><revision><major>4</major>'
            "</revision></localPackage></repository>",
        )
        self.root = self.home / ".local/state/resource-lease/android-host"
        self.assertEqual(main([
            "configure", "--sdk", str(self.sdk.sdk_root), "--java-home", str(self.sdk.java_home),
        ], home=self.home), 0)

    def argv(self, args):
        return [sys.executable, "-B", "-c", _CLI, str(self.home), *args]

    def command(self, *args, **options):
        return subprocess.run(self.argv(args), capture_output=True, text=True, timeout=18, **options)

    def success(self, *args, **options):
        result = self.command(*args, **options)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def acquire(self, receipt):
        return json.loads(self.success(
            "acquire", "--lease", str(receipt), "--image", PACKAGE, "--wait", "12",
        ))

    def release_if_present(self, receipt):
        if receipt.exists():
            result = self.command("release", "--lease", str(receipt), "--wait", "12")
            if result.returncode and result.stdout:
                status = json.loads(result.stdout)
                self.assertEqual(status["state"], "quarantined", result.stderr)
            elif result.returncode:
                self.assertIn("request not found", result.stderr)

    def inspect(self, receipt):
        return json.loads(self.success("inspect", "--lease", str(receipt)))

    def adb_guard(self, status):
        port = status["endpoint"]["adb_server_socket"].rsplit(":", 1)[1]
        key = hashlib.sha256(f"tcp-port:{port}".encode()).hexdigest()
        return self.root.parent / "guards" / f"{key}.lock"

    def spawn(self, *args):
        process = subprocess.Popen(self.argv(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True)
        self.addCleanup(self.finish_process, process)
        return process

    @staticmethod
    def finish_process(process):
        if process.poll() is None:
            process.terminate()
        process.communicate(timeout=20)

    def await_condition(self, condition, description):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(0.025)
        self.fail(description)

    def start_waiter(self, name):
        receipt = self.home / (name + ".json")
        self.addCleanup(self.release_if_present, receipt)
        process = self.spawn("acquire", "--image", PACKAGE, "--lease", str(receipt), "--wait", "15")

        def registered_waiting():
            if not receipt.exists():
                return False
            result = self.command("inspect", "--lease", str(receipt))
            if result.returncode:
                return False
            return json.loads(result.stdout)["state"] == "waiting"

        self.await_condition(registered_waiting, f"{name} did not wait")
        return receipt, process

    def test_acquire_returns_and_two_separate_execs_share_the_same_device(self):
        receipt = self.home / "caller.lease.json"
        self.addCleanup(self.release_if_present, receipt)
        first = self.acquire(receipt)
        self.assertEqual(first["state"], "active")
        guard = self.adb_guard(first)
        self.assertEqual(json.loads(guard.read_bytes())["lease"], first["id"])
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        retry = self.acquire(receipt)
        self.assertEqual(retry["id"], first["id"])
        self.assertEqual(retry["endpoint"], first["endpoint"])
        self.assertEqual(len(self.sdk.calls("emulator")), 1)

        payload = "import os; print(os.environ['ANDROID_SERIAL'], os.environ['ADB_SERVER_SOCKET'])"
        for _ in range(2):
            output = self.success("exec", "--lease", str(receipt), "--", sys.executable, "-c",
                                  payload, env={**os.environ, "ADB_SERVER_SOCKET": "tcp:127.0.0.1:5037",
                                                "ANDROID_SERIAL": "foreign"})
            self.assertEqual(output.strip().split(), [
                first["endpoint"]["adb_serial"], first["endpoint"]["adb_server_socket"],
            ])
        self.assertNotEqual(first["endpoint"]["adb_server_socket"], "tcp:127.0.0.1:5037")
        self.assertEqual(len(self.sdk.calls("emulator")), 1)
        finished = json.loads(self.success("release", "--lease", str(receipt), "--wait", "8"))
        self.assertEqual(finished["state"], "released")
        self.assertFalse(finished["cleanup_pending"])
        self.assertEqual(guard.read_bytes(), b"")
        self.assertEqual(list((self.root / "generations").iterdir()), [])
        self.assertEqual(list((self.sdk.root / "running").iterdir()), [])
        self.assertNotEqual(self.command(
            "acquire", "--image", PACKAGE, "--lease", str(receipt),
        ).returncode, 0)
        next_receipt = self.home / "new.lease.json"
        self.addCleanup(self.release_if_present, next_receipt)
        next_lease = self.acquire(next_receipt)
        self.assertNotEqual(next_lease["generation"], first["generation"])
        self.assertNotEqual(next_lease["id"], first["id"])
        avds = [call["args"] for call in self.sdk.calls("avdmanager")]
        self.assertNotEqual(avds[0][3], avds[1][3])
        self.assertTrue(all(args[args.index("-k") + 1] == PACKAGE for args in avds))

    def test_only_three_leases_oldest_waiter_promotes_and_next_can_cancel(self):
        owners = [self.home / f"owner-{index}.json" for index in range(3)]
        for owner in owners:
            self.addCleanup(self.release_if_present, owner)
            self.acquire(owner)
        oldest, acquiring = self.start_waiter("fourth")
        cancelled, cancelling = self.start_waiter("fifth")
        self.assertEqual(len(self.sdk.calls("emulator")), 3)
        cancelling.send_signal(signal.SIGINT)
        out, err = cancelling.communicate(timeout=8)
        self.assertEqual(cancelling.returncode, 130, err)
        self.assertEqual(json.loads(out)["state"], "cancelled")
        self.assertEqual(self.inspect(cancelled)["state"], "cancelled")
        self.success("release", "--lease", str(owners[0]), "--wait", "8")
        out, err = acquiring.communicate(timeout=12)
        self.assertEqual(acquiring.returncode, 0, err)
        self.assertEqual(json.loads(out)["id"], self.inspect(oldest)["id"])
        self.assertEqual(len(self.sdk.calls("emulator")), 4)

    def test_expiry_drains_live_command_and_cannot_be_renewed(self):
        receipt = self.home / "expiring.json"
        self.addCleanup(self.release_if_present, receipt)
        original = self.acquire(receipt)
        alive = self.home / "payload-started"
        process = self.spawn(
            "exec", "--lease", str(receipt), "--", sys.executable, "-c",
            "from pathlib import Path; import sys,time; Path(sys.argv[1]).touch(); time.sleep(30)",
            str(alive),
        )
        self.await_condition(alive.exists, "foreground command did not start")
        self.assertNotEqual(self.command(
            "exec", "--lease", str(receipt), "--", "true",
        ).returncode, 0)
        before = self.inspect(receipt)
        renewed = json.loads(self.success("renew", "--lease", str(receipt)))
        self.assertGreater(renewed["expires_in"], before["expires_in"])
        with AndroidLeases(self.root)._transaction() as db:
            db.execute("UPDATE android_leases SET expires=? WHERE id=?",
                       (time.time() - 1, original["id"]))
        _, err = process.communicate(timeout=10)
        self.assertIn("lease ended", err)
        stopped = json.loads(self.success("release", "--lease", str(receipt), "--wait", "8"))
        self.assertEqual(stopped["state"], "expired")
        self.assertIsNone(stopped["endpoint"])
        self.assertEqual(self.command("renew", "--lease", str(receipt)).returncode, 1)
        self.assertEqual(list((self.sdk.root / "running").iterdir()), [])

    def test_uncertain_command_cleanup_quarantines_and_does_not_return_capacity(self):
        owners = [self.home / f"uncertain-owner-{index}.json" for index in range(3)]
        for owner in owners:
            self.addCleanup(self.release_if_present, owner)
            self.acquire(owner)
        db = AndroidLeases(self.root)
        # An operation published its custody but vanished before attesting
        # completion; test the resulting crash footprint without stray children.
        db.claim_command(Receipt.parse(read_json(owners[0], private=True)))
        waiting, acquisition = self.start_waiter("pending-after-unknown")
        failed = self.command("release", "--lease", str(owners[0]), "--wait", "12")
        self.assertEqual(failed.returncode, 1)
        self.assertEqual(json.loads(failed.stdout)["state"], "quarantined")
        self.assertIsNone(self.inspect(owners[0])["endpoint"])
        self.assertEqual(self.inspect(waiting)["state"], "waiting")
        self.assertEqual(len(self.sdk.calls("emulator")), 3)
        self.success("cancel", "--lease", str(waiting))
        acquisition.communicate(timeout=8)
        self.assertEqual(acquisition.returncode, 1)

    def test_no_run_command_or_missing_exact_image_fallback(self):
        self.assertEqual(self.command("run", "--help").returncode, 2)
        result = self.command("acquire", "--lease", str(self.home / "missing.json"),
                              "--image", PACKAGE.replace("36.1", "36"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("not installed", result.stderr)
        self.assertEqual(self.sdk.calls(), [])

    def test_owned_command_observation_and_uncertainty_handoff(self):
        receipt = self.home / "device-provider.json"
        self.addCleanup(self.release_if_present, receipt)
        first = self.acquire(receipt)
        env = {key: value for key, value in os.environ.items()
               if key != "RESOURCE_LEASE_ANDROID_COMMAND"}
        rejected = self.command("inspect", "--lease", str(receipt), "--owned-command", env=env)
        self.assertEqual(rejected.returncode, 1)
        self.assertEqual(rejected.stdout, "")
        args = self.argv(["inspect", "--owned-command", "--lease", str(receipt)])
        payload = (
            "import json,os,subprocess,sys; "
            "lease=json.loads(subprocess.check_output(sys.argv[1:])); "
            "assert lease['endpoint']['adb_server_socket']==os.environ['ADB_SERVER_SOCKET']; "
            "assert lease['endpoint']['adb_serial']==os.environ['ANDROID_SERIAL']; "
            "print(lease['generation'])"
        )
        result = self.success("exec", "--lease", str(receipt), "--", sys.executable,
                              "-c", payload, *args)
        self.assertEqual(int(result.strip()), first["generation"])
        uncertain = self.command(
            "exec", "--lease", str(receipt), "--", sys.executable, "-c",
            "import os; os.write(int(os.environ['RESOURCE_LEASE_ANDROID_UNSAFE_FD']), b'!')",
        )
        self.assertEqual(uncertain.returncode, 1)
        self.assertIn("cleanup is unconfirmed", uncertain.stderr)
        stopped = self.command("release", "--lease", str(receipt), "--wait", "8")
        self.assertEqual(stopped.returncode, 1)
        self.assertEqual(json.loads(stopped.stdout)["state"], "quarantined")

    def test_borrowed_native_scope_must_attest_settlement_after_start(self):
        receipt = self.home / "borrowed-native.json"
        self.addCleanup(self.release_if_present, receipt)
        original = self.acquire(receipt)
        guard = self.adb_guard(original)
        payload = (
            "import os,signal,sys; "
            "os.write(int(os.environ['RESOURCE_LEASE_ANDROID_UNSAFE_FD']), "
            "sys.argv[1].encode()); "
            "sys.exit(7) if sys.argv[1]=='BC' else os.kill(os.getpid(),signal.SIGKILL)"
        )
        args = ("exec", "--lease", str(receipt), "--", sys.executable, "-c", payload)
        self.assertEqual(self.command(*args, "BC").returncode, 7)
        self.assertEqual(self.inspect(receipt)["generation"], original["generation"])
        lost = self.command(*args, "B")
        self.assertEqual(lost.returncode, 1)
        self.assertIn("cleanup is unconfirmed", lost.stderr)
        stopped = self.command("release", "--lease", str(receipt), "--wait", "8")
        self.assertEqual(stopped.returncode, 1)
        self.assertEqual(json.loads(stopped.stdout)["state"], "quarantined")
        self.assertEqual(json.loads(guard.read_bytes())["lease"], original["id"])

    def test_missing_keeper_lock_hides_live_record_without_unreserving_it(self):
        store = AndroidLeases(self.root)
        receipt = Receipt.create(PACKAGE, None)
        stored = self.home / "interrupted.json"
        write_private_receipt(stored, receipt.document())
        store.register(receipt, vars(installed_image(self.sdk.sdk_root, PACKAGE)))
        self.assertIsNotNone(store.claim(receipt.id))
        self.assertTrue(store.publish(receipt.id, {
            "adb_serial": "emulator-5586", "adb_server_socket": "tcp:127.0.0.1:61000",
        }))
        view = self.inspect(stored)
        self.assertEqual(view["state"], "owner_unavailable")
        self.assertIsNone(view["endpoint"])
        self.assertEqual(self.command("exec", "--lease", str(stored), "--", "true").returncode, 1)
        for _ in range(2):
            waiter = Receipt.create(PACKAGE, None)
            store.register(waiter, {})
            self.assertIsNotNone(store.claim(waiter.id))
        overflow = Receipt.create(PACKAGE, None)
        store.register(overflow, {})
        self.assertIsNone(store.claim(overflow.id))
        self.assertEqual(store.lookup(receipt)["state"], "active")
        self.assertEqual(self.sdk.calls(), [])

    def test_old_authority_upgrade_is_empty_only_and_fences_stale_clients(self):
        old = self.home / "admission.sqlite3"
        v1 = Admission.initialize(self.home)
        waiting = v1.enqueue()
        with self.assertRaisesRegex(LeaseError, "not empty"):
            AndroidLeases(self.home).configure()
        v1.cancel_waiting(waiting)
        AndroidLeases(self.home).configure()
        with self.assertRaises(sqlite3.OperationalError):
            v1.enqueue()
        self.assertTrue(old.exists())
