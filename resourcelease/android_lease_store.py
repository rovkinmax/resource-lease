"""SQLite authority for independently invoked Android lease operations."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
import uuid

from .model import LeaseError
from .private_io import canonical, private_file


CAPACITY = 3
WAIT_HEARTBEAT = 15.0
MAX_WAITERS = 1024
LEASE_TTL = 120.0
REGISTRATION_WINDOW = 300.0
KEEPER_HEARTBEAT = 10.0
TERMINAL = frozenset({"released", "cancelled", "expired", "failed", "quarantined"})
_HEX = re.compile("[0-9a-f]+")
_DDL = """
CREATE TABLE android_leases (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    proof TEXT NOT NULL,
    image TEXT NOT NULL,
    device TEXT,
    fingerprint TEXT NOT NULL,
    issued REAL NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'waiting', 'booting', 'active', 'releasing',
        'released', 'cancelled', 'expired', 'failed', 'quarantined'
    )),
    waiter_until REAL NOT NULL,
    keeper_until REAL,
    expires REAL,
    endpoint TEXT,
    operation TEXT,
    command_uncertain INTEGER NOT NULL DEFAULT 0,
    outcome TEXT,
    completed REAL
)
"""


@dataclass(frozen=True)
class Receipt:
    id: str
    secret: str
    image: str
    device: str | None
    issued: float
    headless: bool = True

    @classmethod
    def create(cls, image: str, device: str | None, *, headless: bool = True) -> Receipt:
        return cls(uuid.uuid4().hex, secrets.token_hex(32), image, device, time.time(), headless)

    def document(self) -> dict:
        document = {"schema": 1, **vars(self)}
        # Preserve the original proof for existing headless receipts.
        if self.headless:
            del document["headless"]
        return document

    @classmethod
    def parse(cls, value: object) -> Receipt:
        fields = {"schema", "id", "secret", "image", "device", "issued"}
        if (not isinstance(value, dict) or set(value) - {"headless"} != fields
            or ("headless" in value and value["headless"] is not False)
            or type(value["schema"]) is not int or value["schema"] != 1
            or not isinstance(value["id"], str) or len(value["id"]) != 32
            or not _HEX.fullmatch(value["id"])
            or not isinstance(value["secret"], str) or len(value["secret"]) != 64
            or not _HEX.fullmatch(value["secret"])
            or not isinstance(value["image"], str) or not 0 < len(value["image"]) <= 160
            or (value["device"] is not None and (
                not isinstance(value["device"], str) or not 0 < len(value["device"]) <= 128))
            or type(value["issued"]) not in (int, float)
            or not 0 < value["issued"] < 1e11):
            raise LeaseError("invalid Android lease receipt")
        return cls(
            value["id"], value["secret"], value["image"], value["device"], value["issued"],
            headless=value.get("headless", True),
        )

    @property
    def proof(self) -> str:
        return hashlib.sha256(canonical(self.document()).encode()).hexdigest()


class AndroidLeases:
    def __init__(self, root: Path):
        self.root = root
        self.path = root / "admission.sqlite3"

    def configure(self) -> None:
        """Upgrade only an empty v1 authority, in place; stale v1 calls cannot insert."""
        try:
            descriptor = os.open(
                self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
            )
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        with self._transaction(configure=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 2:
                return
            if version == 1:
                if db.execute("SELECT 1 FROM requests LIMIT 1").fetchone() is not None:
                    raise LeaseError("old Android admission is not empty; settle it before upgrading")
                generations = self.root / "generations"
                if generations.is_symlink() or (generations.exists() and any(generations.iterdir())):
                    raise LeaseError("old Android generations remain; settle them before upgrading")
                db.execute("DROP TABLE requests")
            elif version != 0 or db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' LIMIT 1",
            ).fetchone() is not None:
                raise LeaseError("unsupported Android admission database")
            db.execute(_DDL)
            db.execute("CREATE INDEX android_state_sequence ON android_leases(state, sequence)")
            db.execute("PRAGMA user_version=2")

    @contextmanager
    def _transaction(self, *, write: bool = True, configure: bool = False):
        private_file(self.path)
        db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if not configure and db.execute("PRAGMA user_version").fetchone()[0] != 2:
                raise LeaseError("Android lease database is not configured for multi-call leases")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _row(db, request: str):
        return db.execute("SELECT * FROM android_leases WHERE id=?", (request,)).fetchone()

    def _authenticate(self, db, receipt: Receipt):
        row = self._row(db, receipt.id)
        if row is not None and not hmac.compare_digest(row["proof"], receipt.proof):
            raise LeaseError("Android lease receipt does not match the request")
        return row

    def _require(self, db, receipt: Receipt):
        row = self._authenticate(db, receipt)
        if row is None:
            raise LeaseError("Android lease request not found")
        return row

    @staticmethod
    def _expire_queue(db, now):
        db.execute(
            "UPDATE android_leases SET state='expired', completed=?"
            " WHERE state='waiting' AND (waiter_until<=? OR issued>?)", (now, now, now),
        )

    def lookup(self, receipt: Receipt):
        with self._transaction(write=False) as db:
            return self._authenticate(db, receipt)

    def register(self, receipt: Receipt, fingerprint: object):
        with self._transaction() as db:
            now = time.time()
            row = self._authenticate(db, receipt)
            if row is not None:
                return row
            if not now - REGISTRATION_WINDOW < receipt.issued <= now:
                raise LeaseError("Android lease receipt is outside its registration window")
            self._expire_queue(db, now)
            db.execute(
                "DELETE FROM android_leases WHERE completed<? AND issued<? AND state!='quarantined'",
                (now - 3600, now - REGISTRATION_WINDOW),
            )
            db.execute(
                "DELETE FROM android_leases WHERE sequence IN (SELECT sequence FROM android_leases"
                " WHERE completed IS NOT NULL AND issued<? AND state!='quarantined'"
                " ORDER BY sequence DESC LIMIT -1 OFFSET 2048)", (now - REGISTRATION_WINDOW,),
            )
            if db.execute(
                "SELECT count(*) FROM android_leases WHERE state='waiting'",
            ).fetchone()[0] >= MAX_WAITERS:
                raise LeaseError("Android lease queue is full")
            if db.execute("SELECT count(*) FROM android_leases").fetchone()[0] >= 4096:
                raise LeaseError("Android lease request history is full; retry later")
            db.execute(
                "INSERT INTO android_leases(id,proof,image,device,fingerprint,issued,state,waiter_until)"
                " VALUES(?,?,?,?,?,?,'waiting',?)",
                (receipt.id, receipt.proof, receipt.image, receipt.device, canonical(fingerprint),
                 receipt.issued, now + WAIT_HEARTBEAT),
            )
            return self._row(db, receipt.id)

    @staticmethod
    def _at_head(db, request: str) -> bool:
        in_use = db.execute(
            "SELECT count(*) FROM android_leases"
            " WHERE state IN ('booting','active','releasing','quarantined')",
        ).fetchone()[0]
        head = db.execute(
            "SELECT id FROM android_leases WHERE state='waiting' ORDER BY sequence LIMIT 1",
        ).fetchone()
        return in_use < CAPACITY and head is not None and head[0] == request

    def poll_acquire(self, receipt: Receipt):
        with self._transaction() as db:
            now = time.time()
            self._expire_queue(db, now)
            row = self._require(db, receipt)
            if row["state"] in ("waiting", "booting") and row["waiter_until"] > now:
                db.execute("UPDATE android_leases SET waiter_until=? WHERE id=?",
                           (now + WAIT_HEARTBEAT, receipt.id))
            return row, row["state"] == "waiting" and self._at_head(db, receipt.id)

    def claim(self, request: str):
        with self._transaction() as db:
            now = time.time()
            self._expire_queue(db, now)
            if not self._at_head(db, request):
                return None
            db.execute(
                "UPDATE android_leases SET state='booting', keeper_until=? WHERE id=?",
                (now + KEEPER_HEARTBEAT, request),
            )
            return self._row(db, request)

    @staticmethod
    def _fence(db, row, outcome: str):
        db.execute(
            "UPDATE android_leases SET state='releasing', outcome=?, endpoint=NULL WHERE id=?",
            (outcome, row["id"]),
        )

    def tick(self, request: str):
        with self._transaction() as db:
            now = time.time()
            row = self._row(db, request)
            if row["issued"] > now or (
                row["state"] == "booting" and row["waiter_until"] <= now
            ) or (
                row["state"] == "active" and row["expires"] <= now
            ):
                if row["state"] in {"booting", "active"}:
                    self._fence(db, row, "expired")
            db.execute("UPDATE android_leases SET keeper_until=? WHERE id=?",
                       (now + KEEPER_HEARTBEAT, request))
            return self._row(db, request)

    def publish(self, request: str, endpoint: dict) -> bool:
        with self._transaction() as db:
            now = time.time()
            row = self._row(db, request)
            if row["state"] != "booting":
                return False
            if row["waiter_until"] <= now:
                self._fence(db, row, "expired")
                return False
            db.execute(
                "UPDATE android_leases SET state='active', expires=?, endpoint=? WHERE id=?",
                (now + LEASE_TTL, canonical(endpoint), request),
            )
            return True

    def fail(self, request: str):
        with self._transaction() as db:
            row = self._row(db, request)
            if row["state"] in {"booting", "active"}:
                self._fence(db, row, "failed")

    def finish(self, request: str, *, verified: bool):
        with self._transaction() as db:
            now = time.time()
            row = self._row(db, request)
            assert row["state"] in {"booting", "active", "releasing"}
            state = "quarantined" if not verified or row["operation"] else row["outcome"] or "failed"
            db.execute(
                "UPDATE android_leases SET state=?, completed=?, endpoint=NULL WHERE id=?",
                (state, now, request),
            )

    def request_stop(self, receipt: Receipt, *, cancel: bool):
        with self._transaction() as db:
            now = time.time()
            self._expire_queue(db, now)
            row = self._require(db, receipt)
            if row["state"] == "waiting":
                db.execute("UPDATE android_leases SET state='cancelled', completed=? WHERE id=?",
                           (now, receipt.id))
            elif row["state"] == "booting":
                self._fence(db, row, "cancelled" if cancel else "released")
            elif row["state"] == "active":
                if row["expires"] <= now:
                    self._fence(db, row, "expired")
                elif cancel:
                    raise LeaseError("Android lease is active; use release")
                else:
                    self._fence(db, row, "released")
            return self._row(db, receipt.id)

    @staticmethod
    def valid(row, now) -> bool:
        return (row["state"] == "active" and row["issued"] <= now
                and row["expires"] > now and row["keeper_until"] > now)

    def renew(self, receipt: Receipt):
        with self._transaction() as db:
            now = time.time()
            row = self._require(db, receipt)
            if not self.valid(row, now):
                raise LeaseError("Android lease is not active")
            db.execute("UPDATE android_leases SET expires=? WHERE id=?",
                       (now + LEASE_TTL, receipt.id))
            return self._row(db, receipt.id)

    def claim_command(self, receipt: Receipt) -> tuple[str, dict]:
        with self._transaction() as db:
            now = time.time()
            row = self._require(db, receipt)
            if not self.valid(row, now):
                raise LeaseError("Android lease is not active")
            if row["operation"] is not None:
                raise LeaseError("another command already owns this Android lease")
            token = secrets.token_hex(32)
            db.execute("UPDATE android_leases SET operation=? WHERE id=?", (token, receipt.id))
            return token, json.loads(row["endpoint"])

    def command_observation(self, receipt: Receipt, token: str):
        with self._transaction(write=False) as db:
            now = time.time()
            row = self._require(db, receipt)
            if (not self.valid(row, now) or not row["operation"]
                or not token or not hmac.compare_digest(row["operation"], token)):
                raise LeaseError("no matching active Android lease command")
            return row

    def mark_command_uncertain(self, receipt: Receipt, token: str) -> None:
        with self._transaction() as db:
            row = self._require(db, receipt)
            if row["operation"] != token:
                raise LeaseError("Android lease command claim changed")
            if row["state"] == "active":
                self._fence(db, row, "failed")
            db.execute("UPDATE android_leases SET command_uncertain=1 WHERE id=?", (receipt.id,))

    def finish_command(self, receipt: Receipt, token: str):
        with self._transaction() as db:
            row = self._require(db, receipt)
            if row["operation"] != token:
                raise LeaseError("Android lease command claim changed")
            db.execute("UPDATE android_leases SET operation=NULL WHERE id=?", (receipt.id,))
