from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext, redirect_stdout
import errno
import hashlib
import io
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

from resourcelease.android_cli import _acquire, _parser, _read_receipt, main
from resourcelease.android_lease_store import AndroidLeases, Receipt
from resourcelease.backends import android_adb
from resourcelease.backends.android_images import installed_image
from resourcelease.private_io import read_json, write_private_receipt
from resourcelease.model import LeaseError
from resourcelease.guard import Guard
from test_resource_lease_android import make_fake_android_sdk


PACKAGE = "system-images;android-36.1;google_apis_playstore;arm64-v8a"
_CLI = """
from pathlib import Path
import sys
from resourcelease.android_cli import main
raise SystemExit(main(sys.argv[2:], home=Path(sys.argv[1])))
"""
_RACING_CLI = """
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch
from resourcelease.android_cli import main

home, own, other = map(Path, sys.argv[1:4])
link = os.link

def publish(staged, target):
    own.touch()
    deadline = time.monotonic() + 10
    while not other.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("other creator did not reach receipt publication")
        time.sleep(0.01)
    return link(staged, target)

with patch("resourcelease.private_io.os.link", side_effect=publish):
    raise SystemExit(main(sys.argv[4:], home=home))
"""


class AndroidReceiptPublicationTests(unittest.TestCase):
    def test_create_only_collision_never_reads_or_registers_competing_receipt(self):
        for concurrent in (False, True):
            with self.subTest(concurrent=concurrent), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / "lease.json"
                competing = Receipt.create(PACKAGE, None)
                if not concurrent:
                    write_private_receipt(path, competing.document())

                def publish(target, document):
                    if concurrent:
                        with ThreadPoolExecutor(max_workers=1) as pool:
                            pool.submit(write_private_receipt, path, competing.document()).result(timeout=3)
                    write_private_receipt(target, document)

                args = _parser().parse_args(["acquire", "--image", PACKAGE, "--lease", str(path), "--create-only"])
                db = Mock()
                output = io.StringIO()
                with patch("resourcelease.android_cli.installed_image", return_value=SimpleNamespace(package=PACKAGE)), \
                     patch("resourcelease.android_cli.write_private_receipt", side_effect=publish), \
                     patch("resourcelease.android_cli._read_receipt") as read, \
                     patch("resourcelease.android_cli.launch") as launch, redirect_stdout(output):
                    self.assertEqual(_acquire(args, root, root, root, root, db), 3)
                    self.assertEqual(read.call_count, 0)
                    self.assertEqual(launch.call_count, 0)
                    self.assertEqual(db.mock_calls, [])
                self.assertEqual(json.loads(output.getvalue()), {
                    "schema": "resource-lease-android-acquire-v1", "outcome": "receipt_exists",
                })
                self.assertEqual(_read_receipt(path), competing)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_same_path_contenders_register_the_published_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "lease.json"
            args = SimpleNamespace(lease=path, image=PACKAGE, device=None, wait=0, headless=False, create_only=False)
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
                patch("resourcelease.private_io.os.fdopen", side_effect=pause_writer),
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
from resourcelease.private_io import write_private_receipt
with patch("resourcelease.private_io.os.fdopen", side_effect=lambda *args: os._exit(42)):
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

    def test_simultaneous_create_only_commands_register_one_request(self):
        path = self.home / "shared.json"
        self.addCleanup(self.release_if_present, path)
        ready = [self.home / name for name in ("first-ready", "second-ready")]
        commands = []
        for own, other in (ready, ready[::-1]):
            command = subprocess.Popen(
                [sys.executable, "-B", "-c", _RACING_CLI, str(self.home), str(own), str(other),
                 "acquire", "--create-only", "--image", PACKAGE, "--lease", str(path), "--wait", "12"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            self.addCleanup(self.finish_process, command)
            commands.append(command)
        results = []
        for command in commands:
            out, err = command.communicate(timeout=25)
            results.append((command.returncode, out, err))
        winner, conflict = sorted(results)
        self.assertEqual(winner[0], 0, results)
        self.assertEqual(conflict[0], 3, results)
        self.assertEqual(conflict[2], "")
        self.assertEqual(json.loads(conflict[1]), {
            "schema": "resource-lease-android-acquire-v1", "outcome": "receipt_exists",
        })
        receipt = _read_receipt(path)
        self.assertEqual(receipt.id, json.loads(winner[1])["id"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with AndroidLeases(self.root)._transaction() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT id FROM android_leases")], [(receipt.id,)])
        self.assertEqual(len(self.sdk.calls("emulator")), 1)

    def test_expected_id_guards_operations_and_legacy_resume_stays_available(self):
        path = self.home / "atomic.json"
        self.addCleanup(self.release_if_present, path)
        acquire = ("acquire", "--image", PACKAGE, "--lease", str(path), "--wait", "12")
        lease = json.loads(self.success(*acquire, "--create-only"))
        original = path.read_bytes(), path.stat().st_ino
        conflict = self.command(*acquire, "--create-only")
        self.assertEqual(conflict.returncode, 3)
        self.assertEqual(conflict.stderr, "")
        self.assertEqual(json.loads(conflict.stdout), {
            "schema": "resource-lease-android-acquire-v1", "outcome": "receipt_exists",
        })
        self.assertEqual((path.read_bytes(), path.stat().st_ino), original)
        self.assertEqual(json.loads(self.success(*acquire))["id"], lease["id"])
        wrong, marker = Receipt.create(PACKAGE, None).id, self.home / "ran"
        for action in ("inspect", "exec", "renew", "cancel", "release"):
            tail = ("--", sys.executable, "-c", f"open({str(marker)!r}, 'w').close()") if action == "exec" else ()
            with self.subTest(action=action):
                result = self.command(action, "--lease", str(path), "--expect-id", wrong, *tail)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("receipt identity differs", result.stderr)
                self.assertEqual(self.inspect(path)["state"], "active")
        self.assertFalse(marker.exists())
        options = ("--lease", str(path), "--expect-id", lease["id"])
        self.assertEqual(json.loads(self.success("inspect", *options))["generation"], lease["generation"])
        self.assertEqual(json.loads(self.success("renew", *options))["id"], lease["id"])
        self.success("exec", *options, "--", sys.executable, "-c", f"open({str(marker)!r}, 'w').close()")
        self.assertTrue(marker.exists())
        self.assertEqual(json.loads(self.success("release", *options))["state"], "released")

    def test_cancel_drains_hanging_avd_creation(self):
        self.sdk.configure(avdmanager="create-hang")
        receipt = self.home / "booting.json"
        self.addCleanup(self.release_if_present, receipt)
        process = self.spawn("acquire", "--image", PACKAGE, "--lease", str(receipt), "--wait", "15")
        started = self.sdk.root / "avdmanager-started"
        self.await_condition(started.exists, "AVD creation did not start")
        stopped = json.loads(self.success("cancel", "--lease", str(receipt), "--wait", "12"))
        process.communicate(timeout=12)
        self.assertEqual(stopped["state"], "cancelled")
        self.assertFalse(stopped["cleanup_pending"])
        self.assertEqual(list((self.root / "generations").iterdir()), [])
        self.assertEqual(self.sdk.calls("emulator"), [])
        with self.assertRaises(ProcessLookupError):
            os.kill(int(started.read_text()), 0)

    def test_legacy_port_marker_blocks_clean_launch_without_mutation(self):
        port = 5586
        guards = self.root.parent / "guards"
        guards.mkdir(mode=0o700)
        marker = guards / (hashlib.sha256(f"tcp-port:{port}".encode()).hexdigest() + ".lock")
        marker.touch(mode=0o600)
        original = b'{"lease":"old-operation","pool":"old-pool","schema":1}\n'
        marker.write_bytes(original)
        receipt = self.home / "new.json"
        self.addCleanup(self.release_if_present, receipt)
        lease = self.acquire(receipt)
        self.assertNotEqual(lease["endpoint"]["adb_serial"], f"emulator-{port}")
        self.assertEqual(marker.read_bytes(), original)
        self.success("release", "--lease", str(receipt))
        self.assertEqual(marker.read_bytes(), original)

    def test_visible_and_headless_launches_use_the_same_lease_lifecycle(self):
        for index, mode in enumerate(((), ("--headless",))):
            with self.subTest(mode=mode):
                receipt = self.home / f"mode-{index}.json"
                self.addCleanup(self.release_if_present, receipt)
                acquire = ("acquire", "--image", PACKAGE, "--lease", str(receipt), "--wait", "12")
                result = json.loads(self.success(*acquire, *mode))
                self.assertEqual(result["state"], "active")
                endpoint = result["endpoint"]
                port = int(endpoint["adb_serial"].removeprefix("emulator-"))
                avd = self.sdk.calls("avdmanager")[index]["args"]
                emulator = self.sdk.calls("emulator")[index]["args"]
                self.assertEqual(emulator, [
                    "-avd", avd[avd.index("-n") + 1], "-port", str(port),
                    "-adb-path", str(self.sdk.sdk_root / "platform-tools/adb"), "-memory", "2048",
                    *(["-no-window"] if mode else []), "-no-snapshot", "-no-boot-anim", "-no-metrics",
                    "-crash-report-mode", "disabled", "-packet-streamer-endpoint", f"127.0.0.1:{port + 10000}",
                ])
                retried = json.loads(self.success(*acquire, *mode))
                self.assertEqual((retried["id"], retried["endpoint"]), (result["id"], endpoint))
                other_mode = () if mode else ("--headless",)
                mismatch = self.command(*acquire, *other_mode)
                self.assertNotEqual(mismatch.returncode, 0)
                self.assertIn("different launch mode", mismatch.stderr)
                self.assertEqual(len(self.sdk.calls("emulator")), index + 1)
                serial = self.success(
                    "exec", "--lease", str(receipt), "--", sys.executable,
                    "-c", "import os; print(os.environ['ANDROID_SERIAL'])",
                )
                self.assertEqual(serial.strip(), endpoint["adb_serial"])
                released = json.loads(self.success("release", "--lease", str(receipt), "--wait", "12"))
                self.assertEqual(released["state"], "released")
                self.assertFalse(released["cleanup_pending"])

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
        waiting, waiting_process = self.start_waiter("sixth")
        self.assertEqual(len(self.sdk.calls("emulator")), 3)
        expected = _read_receipt(waiting).id
        stopped = json.loads(self.success("cancel", "--lease", str(waiting), "--expect-id", expected))
        self.assertEqual((stopped["id"], stopped["state"], stopped["cleanup_pending"]), (expected, "cancelled", False))
        out, err = waiting_process.communicate(timeout=8)
        self.assertEqual(waiting_process.returncode, 1, err)
        self.assertEqual(json.loads(out)["id"], expected)
        self.assertEqual(json.loads(out)["state"], "cancelled")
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
        store = AndroidLeases(self.home)
        store.path.touch(mode=0o600)
        with closing(sqlite3.connect(store.path)) as v1:
            v1.executescript("""
                CREATE TABLE requests (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL CHECK (state IN ('waiting', 'admitted', 'quarantined')),
                    touched REAL NOT NULL
                );
                CREATE INDEX request_state_sequence ON requests(state, sequence);
                PRAGMA user_version=1;
                INSERT INTO requests (id, state, touched) VALUES ('original', 'waiting', 1);
            """)
            original = store.path.read_bytes()
            with self.assertRaisesRegex(LeaseError, "not empty"):
                store.configure()
            self.assertEqual(store.path.read_bytes(), original)
            v1.execute("DELETE FROM requests WHERE id='original'")
            v1.commit()
            store.configure()
            self.assertEqual(v1.execute("PRAGMA user_version").fetchone(), (2,))
            # An already-open v1 writer did not check user_version again at enqueue.
            with self.assertRaisesRegex(sqlite3.OperationalError, "no such table: requests"):
                v1.execute("INSERT INTO requests (id, state, touched) VALUES ('stale', 'waiting', 2)")
            v1.rollback()
            self.assertEqual(v1.execute("SELECT count(*) FROM android_leases").fetchone(), (0,))
