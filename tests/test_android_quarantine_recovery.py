from contextlib import closing, contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import socket
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from resourcelease import android_cli, android_lease_store
from resourcelease.android_lease_store import AndroidLeases, Receipt
from resourcelease.guard import Guard, locked_file


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/recover-android-quarantine"
PORTS = (5592, 5593, 15592, 25592, 56624)


def wire(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def private(path, data):
    path.write_bytes(data)
    path.chmod(0o600)
    return {"path": str(path), "sha256": digest(data)}


def identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino]


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.scope = runpy.run_path(str(SCRIPT))["recover"].__globals__
        self.recover = self.scope["recover"]
        self.denial = self.scope["RecoveryError"]
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        base = self.home / ".local/state/resource-lease"
        self.root = base / "android-host"
        self.guards = base / "guards"
        self.archive_parent = self.home / "archive"
        for directory in (self.root / "generations", self.guards, self.archive_parent):
            directory.mkdir(mode=0o700, parents=True)
        self.root.chmod(0o700)
        self.archive = self.archive_parent / "generation"
        self.store = AndroidLeases(self.root)
        self.store.configure()
        self.receipt = Receipt.create("fixture-image", None)
        identities = [Receipt.create("fixture-image", None), Receipt.create("fixture-image", None)]
        for sequence, receipt in zip((1, 2, 24), [*identities, self.receipt], strict=True):
            self.store.register(receipt, {"fixture": True})
            with self.store._transaction() as db:
                db.execute(
                    "UPDATE android_leases SET sequence=?, state='quarantined',"
                    " outcome='released', operation=?, completed=? WHERE id=?",
                    (sequence, "b" * 64, time.time(), receipt.id),
                )
        self.protected_paths = []
        self.protected_guards = {}
        for offset, receipt in enumerate(identities):
            path = self.root / "generations" / receipt.id
            path.mkdir(mode=0o700)
            private(path / ".keeper", b"")
            self.protected_paths.append(path)
            key = f"tcp-port:{56700 + offset}"
            guard = Guard(self.guards, (key,), "android-clean-v1", receipt.id)
            guard.__enter__()
            guard.__exit__(None, None, None)
            guard_path = self.guards / (digest(key.encode()) + ".lock")
            self.protected_guards[guard_path] = (identity(guard_path), guard.marker)
        self.generation = self.root / "generations" / self.receipt.id
        self.generation.mkdir(mode=0o700)
        self.keeper = self.generation / ".keeper"
        private(self.keeper, b"")
        (self.generation / "adb-home").mkdir(mode=0o700)
        (self.generation / "adb-home/.android").mkdir(mode=0o700)
        private(self.generation / "adb-server.log", b"fixture\n")
        guard = Guard(self.guards, tuple(f"tcp-port:{port}" for port in PORTS),
                      "android-clean-v1", self.receipt.id)
        guard.__enter__()
        guard.__exit__(None, None, None)
        self.marker = guard.marker
        self.markers = {
            str(port): self.guards / (digest(f"tcp-port:{port}".encode()) + ".lock")
            for port in PORTS
        }
        self.row = dict(self.store.lookup(self.receipt))
        self.protected_rows = [dict(self.store.lookup(receipt)) for receipt in identities]
        python = Path(sys.executable).resolve(strict=True)
        self.manifest = self.home / "manifest.json"
        self.spec = {
            "schema": "resource-lease-android-gen24-recovery-v1",
            "boot_uuid": "4C16EDE9-5358-47AD-B9E3-52FDF5725111",
            "authority_root": str(self.root), "guards_root": str(self.guards),
            "archive_parent": str(self.archive_parent), "request_id": self.receipt.id,
            "receipt": private(self.home / "receipt.json", wire(self.receipt.document())),
            "provider": private(self.home / "provider.pyz", b"fixture\n"),
            "python": {"path": str(python), "sha256": digest(python.read_bytes())},
            "observer": private(self.home / "probe.py", b"fixture\n"),
            "host_config": private(self.root / "host.json",
                                   wire({"sdk": "/fixture-sdk", "java_home": "/fixture-java"})),
            "journal": private(self.home / "journal.json", wire({"smoke-system": "unknown"})),
            "identities": {
                "db": identity(self.store.path), "generation": identity(self.generation),
                "keeper": identity(self.keeper),
                "guards": {port: identity(path) for port, path in self.markers.items()},
            },
            "row_sha256": digest(wire(self.row)), "protected_rows_sha256": digest(
                wire(self.protected_rows)),
        }
        self.proof = {"operator_birth_us": 1, "observed_utc": "fixture", "request_sha256": "a" * 64}
        self.enterContext(patch.dict(self.scope, {
            "PROVIDER_SHA256": self.spec["provider"]["sha256"],
            "pinned_modules": lambda _: (android_cli, android_lease_store),
            "reserve_ports": self.fake_ports,
            "observe": lambda *args: self.proof,
        }))
        if sys.platform != "darwin":
            self.enterContext(patch.dict(self.scope, {"exclusive_move": self.simulated_move}))

    @staticmethod
    @contextmanager
    def fake_ports():
        yield {str(port): [port * 2, port * 2 + 1] for port in PORTS}

    @staticmethod
    def simulated_move(before, after):
        if os.path.lexists(after):
            raise FileExistsError(after)
        before.rename(after)

    def run_recovery(self, mode="check"):
        args = private(self.manifest, wire(self.spec))
        return self.recover(self.manifest, args["sha256"], self.receipt.id, mode)

    def assert_quarantined(self):
        self.assertEqual(dict(self.store.lookup(self.receipt)), self.row)
        self.assertFalse(self.archive.exists())
        self.assertEqual(identity(self.generation), self.spec["identities"]["generation"])
        self.assertTrue(all(path.read_bytes() == self.marker for path in self.markers.values()))

    def test_read_only_preflight_and_authenticated_apply(self):
        database = self.store.path.read_bytes()
        self.assertEqual(self.run_recovery()["state"], "quarantined")
        self.assertEqual(database, self.store.path.read_bytes())
        self.assertEqual(list(self.archive_parent.iterdir()), [])
        result = self.run_recovery("apply")
        self.assertEqual((result["generation"], result["state"], result["cleanup_pending"]),
                         (24, "released", False))
        self.assertEqual(result["capacity_in_use"], 2)
        self.assertEqual(result["observer_request_sha256"], self.proof["request_sha256"])
        self.assertEqual(result["witness_request_sha256"], self.proof["request_sha256"])
        self.assertEqual(identity(self.archive), self.spec["identities"]["generation"])
        self.assertFalse(self.generation.exists())
        for port, path in self.markers.items():
            self.assertEqual(identity(path), self.spec["identities"]["guards"][port])
            self.assertEqual(path.read_bytes(), b"")
        self.assertTrue(all(path.is_dir() for path in self.protected_paths))
        for path, expected in self.protected_guards.items():
            self.assertEqual((identity(path), path.read_bytes()), expected)
        self.assertEqual(self.store.lookup(self.receipt)["operation"], None)
        with redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(android_cli.main([
                "inspect", "--lease", self.spec["receipt"]["path"], "--expect-id", self.receipt.id,
            ], home=self.home), 0)
        self.assertFalse(json.loads(stdout.getvalue())["cleanup_pending"])
        with self.assertRaises(self.denial):
            self.run_recovery("apply")
        with self.assertRaises(self.denial):
            self.run_recovery("restore-precommit")

    def test_wrong_authority_and_physical_custody_fail_before_writes(self):
        def wrong_proof(*args):
            raise self.denial("observer")

        with (patch.dict(self.scope, {"observe": wrong_proof}),
              self.assertRaisesRegex(self.denial, "observer")):
            self.run_recovery("apply")
        with locked_file(self.keeper), self.assertRaisesRegex(self.denial, "lock"):
            self.run_recovery("apply")
        sample = self.markers["5592"]
        sample.write_bytes(b"foreign")
        with self.assertRaisesRegex(self.denial, "marker"):
            self.run_recovery("apply")
        sample.write_bytes(self.marker)
        self.archive.mkdir(mode=0o700)
        with self.assertRaisesRegex(self.denial, "archive"):
            self.run_recovery("apply")
        self.archive.rmdir()
        self.assert_quarantined()
        self.assertEqual(list(self.archive_parent.iterdir()), [])

    def test_claim_change_after_observer_refuses_cas_and_keeps_archive(self):
        def drift(*_args):
            with self.store._transaction() as db:
                db.execute("UPDATE android_leases SET operation=? WHERE sequence=24", ("c" * 64,))
            return {"operator_birth_us": 1, "observed_utc": "fixture"}

        with (patch.dict(self.scope, {"observe": drift}),
              self.assertRaisesRegex(self.denial, "row")):
            self.run_recovery("apply")
        self.assertEqual(self.store.lookup(self.receipt)["state"], "quarantined")
        self.assertFalse(self.archive.exists())
        self.assertEqual(list(self.archive_parent.iterdir()), [])

    def test_claim_drift_after_physical_step_cannot_commit_release(self):
        clear = self.scope["clear_marker"]
        last = identity(self.markers["56624"])

        def clear_with_drift(fd):
            clear(fd)
            current = os.fstat(fd)
            if [current.st_dev, current.st_ino] == last:
                with self.store._transaction() as db:
                    db.execute("UPDATE android_leases SET operation=? WHERE sequence=24", ("d" * 64,))

        with (patch.dict(self.scope, {"clear_marker": clear_with_drift}),
              self.assertRaisesRegex(self.denial, "quarantined row")):
            self.run_recovery("apply")
        self.assertEqual(self.store.lookup(self.receipt)["state"], "quarantined")
        self.assertEqual(identity(self.archive), self.spec["identities"]["generation"])
        self.assertTrue((self.archive_parent / "restore.json").is_file())

    def test_restore_every_precommit_prefix(self):
        advance = self.scope["clear_marker"]
        for stop_after in range(len(PORTS) + 1):
            with self.subTest(cleared=stop_after):
                seen = 0

                def interrupted(fd):
                    nonlocal seen
                    if seen == stop_after:
                        raise OSError("fixture interruption")
                    seen += 1
                    advance(fd)

                with patch.dict(self.scope, {"clear_marker": interrupted}):
                    if stop_after < len(PORTS):
                        with self.assertRaises(OSError):
                            self.run_recovery("apply")
                    else:
                        with (patch.dict(self.scope, {
                            "commit_release": lambda *args: (_ for _ in ()).throw(OSError("fixture")),
                        }), self.assertRaises(OSError)):
                            self.run_recovery("apply")
                self.assertTrue(self.archive.is_dir())
                self.assertEqual(self.run_recovery("restore-precommit")["state"], "quarantined")
                self.assert_quarantined()
                self.assertTrue((self.archive_parent / "restore.json").is_file())
                # A new reviewed attempt uses a new private archive parent.
                self.archive_parent = self.home / f"archive-{stop_after}"
                self.archive_parent.mkdir(mode=0o700)
                self.archive = self.archive_parent / "generation"
                self.spec["archive_parent"] = str(self.archive_parent)

    def test_closed_schema_and_receipt_failure(self):
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("CREATE TRIGGER fixture AFTER UPDATE ON android_leases BEGIN SELECT 1; END")
        with self.assertRaisesRegex(self.denial, "schema"):
            self.run_recovery("apply")
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("DROP TRIGGER fixture")
        wrong = {**self.receipt.document(), "secret": "c" * 64}
        self.spec["receipt"] = private(self.home / "receipt.json", wire(wrong))
        with self.assertRaisesRegex(self.denial, "receipt"):
            self.run_recovery("apply")
        self.assert_quarantined()

    def test_interruption_before_move_can_restore_original_checkpoint(self):
        def interrupted(*_args):
            raise OSError("fixture before move")

        with patch.dict(self.scope, {"exclusive_move": interrupted}), self.assertRaises(OSError):
            self.run_recovery("apply")
        self.assert_quarantined()
        self.assertEqual(self.run_recovery("restore-precommit")["state"], "quarantined")
        self.assert_quarantined()

    def test_interruption_after_commit_keeps_released_state_and_backup(self):
        phases = []

        def observer(_spec, _path, _checksum, mode, files, _ports):
            phases.append(mode)
            if mode == "verify-released":
                self.assertIn(self.archive, files)
                self.assertNotIn(self.generation, files)
                self.assertTrue(all(path.stat().st_size == 0 for path in self.markers.values()))
                raise self.denial("observer interrupted")
            return self.proof

        with (patch.dict(self.scope, {"observe": observer}),
              self.assertRaisesRegex(self.denial, "observer interrupted")):
            self.run_recovery("apply")
        self.assertEqual(phases, ["apply", "verify-released"])
        self.assertEqual(self.store.lookup(self.receipt)["state"], "released")
        self.assertTrue((self.archive_parent / "restore.json").is_file())
        with self.assertRaises(self.denial):
            self.run_recovery("restore-precommit")

    def test_readback_cannot_attest_a_different_operator_birth(self):
        def observer(_spec, _path, _checksum, mode, _files, _ports):
            return {**self.proof, "operator_birth_us": 2 if mode == "verify-released" else 1}

        with (patch.dict(self.scope, {"observe": observer}),
              self.assertRaisesRegex(self.denial, "operator birth")):
            self.run_recovery("apply")
        self.assertEqual(self.store.lookup(self.receipt)["state"], "released")
        self.assertTrue(self.archive.is_dir())

    def test_restore_refuses_a_foreign_path_and_preserves_original_inode(self):
        def interrupted(_fd):
            raise OSError("fixture after move")

        with patch.dict(self.scope, {"clear_marker": interrupted}), self.assertRaises(OSError):
            self.run_recovery("apply")
        self.generation.mkdir(mode=0o700)
        with self.assertRaisesRegex(self.denial, "generation destination"):
            self.run_recovery("restore-precommit")
        self.assertEqual(identity(self.archive), self.spec["identities"]["generation"])
        self.assertTrue(self.generation.is_dir())

    def test_replaced_guard_inode_and_changed_protected_row_fail_before_writes(self):
        sample = self.markers["5592"]
        sample.rename(sample.with_suffix(".saved"))
        private(sample, self.marker)
        with self.assertRaisesRegex(self.denial, "file identity"):
            self.run_recovery("apply")
        self.assertEqual(self.store.lookup(self.receipt)["state"], "quarantined")
        with self.store._transaction() as db:
            db.execute("UPDATE android_leases SET completed=completed+1 WHERE sequence=1")
        with self.assertRaisesRegex(self.denial, "protected rows"):
            self.run_recovery("apply")
        self.assertEqual(list(self.archive_parent.iterdir()), [])

    def test_observer_reply_rejects_stale_broken_and_mismatched_proof(self):
        observe = runpy.run_path(str(SCRIPT))["observe"]
        denial = observe.__globals__["RecoveryError"]
        spec = self.spec

        def respond(_argv, payload, _descriptors):
            return wire({
                "schema": "osm-195-mac-observer-result-v1", "status": "verified",
                "request_sha256": digest(payload), "boot_uuid": spec["boot_uuid"],
                "operator_birth_us": 1, "observed_utc": datetime.now(timezone.utc).isoformat(),
                **override,
            })

        override = {}
        with patch.dict(observe.__globals__, {"observer_reply": respond}):
            self.assertEqual(observe(spec, self.manifest, "a", "apply", {}, {})["status"], "verified")
            for bad in (
                {"request_sha256": "c" * 64},
                {"status": "blocked"},
                {"boot_uuid": "0" * 32},
                {"observed_utc": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()},
            ):
                with self.subTest(bad=bad), self.assertRaisesRegex(denial, "observer binding"):
                    override = bad
                    observe(spec, self.manifest, "a", "apply", {}, {})

    def test_observer_subprocess_has_bounded_output_and_inherits_exact_fd(self):
        reply = self.scope["observer_reply"]
        argv = [sys.executable, "-I", "-S", "-B", "-c"]
        with tempfile.TemporaryFile() as owned:
            owned.write(b"held")
            owned.seek(0)
            actual = reply(
                [*argv, "import os,sys; print(os.read(int(sys.argv[1]), 4).decode());"
                 "print(sys.stdin.read())", str(owned.fileno())], b"request", (owned.fileno(),),
            )
            self.assertEqual(actual, b"held\nrequest\n")
        with self.assertRaisesRegex(self.denial, "observer output length"):
            reply([*argv, 'print("x" * 100_000)'], b"", ())


class PortTests(unittest.TestCase):
    def test_held_dual_stack_reservation_conflicts_with_the_original_address_scope(self):
        funcs = runpy.run_path(str(SCRIPT))
        for family, addresses in (
            (socket.AF_INET, ("127.0.0.1", "0.0.0.0")),
            (socket.AF_INET6, ("::1", "::")),
        ):
            for address in addresses:
                with self.subTest(address=address), socket.socket(family, socket.SOCK_STREAM) as busy:
                    if family == socket.AF_INET6:
                        busy.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    busy.bind((address, 0))
                    port = busy.getsockname()[1]
                    busy.listen()
                    with self.assertRaises(OSError), funcs["reserve_port"](port):
                        self.fail("an occupied endpoint was reserved")
                    busy.close()
                    with funcs["reserve_port"](port) as reserved:
                        self.assertEqual(len(reserved), 2)
                        with socket.socket(family, socket.SOCK_STREAM) as competing:
                            with self.assertRaises(OSError):
                                competing.bind((address, port))

    @unittest.skipUnless(sys.platform == "darwin", "Darwin exclusive rename")
    def test_move_syscall_cannot_replace_even_an_empty_destination(self):
        functions = runpy.run_path(str(SCRIPT))
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "original"
            target = Path(temporary) / "archive"
            source.mkdir()
            target.mkdir()
            before = (identity(source), identity(target))
            with self.assertRaises(FileExistsError):
                functions["exclusive_move"](source, target)
            self.assertEqual((identity(source), identity(target)), before)


if __name__ == "__main__":
    unittest.main()
