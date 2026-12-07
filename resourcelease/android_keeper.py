"""Per-lease owner of live Android SDK children."""
from __future__ import annotations

from dataclasses import asdict
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Event, Thread
import time

from .android_lease_store import AndroidLeases
from .backends.android_clean import clean_android
from .backends.android_images import installed_image
from .model import LeaseError, QuarantineError
from .private_io import canonical, private_directory, private_file


POLL = 0.2
COMMAND_DRAIN = 8.0
_BOOTSTRAP = (
    "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
    "from resourcelease.android_keeper import serve; "
    "raise SystemExit(serve(Path(sys.argv[2]),Path(sys.argv[3]),"
    "Path(sys.argv[4]),Path(sys.argv[5]),sys.argv[6],headless=sys.argv[7]=='headless'))"
)


def launch(root: Path, guards: Path, sdk: Path, java: Path, request: str, *, headless: bool):
    # This also works when __file__ is a member of the installed zipapp.
    source = Path(__file__).absolute().parents[1]
    return subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", _BOOTSTRAP, str(source),
         str(root), str(guards), str(sdk), str(java), request, "headless" if headless else "visible"],
        cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )


def owner_alive(root: Path, request: str) -> bool:
    """A busy private lock identifies a live owner without looking up a PID."""
    path = root / "generations" / request / ".keeper"
    try:
        private_file(path)
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        else:
            return False
    finally:
        os.close(descriptor)


def _monitor(store: AndroidLeases, request: str, cancelled: Event, done: Event):
    try:
        while not done.wait(POLL):
            if store.tick(request)["state"] == "releasing":
                cancelled.set()
    except Exception:
        # An unavailable authority cannot authorize boot or continued use.
        cancelled.set()


def _drain(store: AndroidLeases, request: str) -> None:
    # Fence before observing the operation claim; no new exec can enter.
    store.fail(request)
    deadline = time.monotonic() + COMMAND_DRAIN
    while (row := store.tick(request))["operation"] is not None:
        if row["command_uncertain"] or time.monotonic() >= deadline:
            raise QuarantineError("lease command cleanup could not be verified")
        time.sleep(POLL)


def serve(root: Path, guards: Path, sdk: Path, java: Path, request: str, *, headless: bool) -> int:
    from .android_cli import _cancelled

    store = AndroidLeases(root)
    row = store.claim(request)
    if row is None:
        return 0
    done = Event()
    monitor = None
    generation = None
    lock = None
    verified = True
    try:
        with _cancelled() as cancelled:
            try:
                path = private_directory(root / "generations") / request
                path.mkdir(mode=0o700)
                generation = path
                lock = os.open(
                    generation / ".keeper", os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_RDWR, 0o600,
                )
                fcntl.flock(lock, fcntl.LOCK_EX)
                monitor = Thread(target=_monitor, args=(store, request, cancelled, done), daemon=True)
                monitor.start()
                image = installed_image(sdk, row["image"])
                if canonical(asdict(image)) != row["fingerprint"]:
                    raise LeaseError("selected Android system image changed while waiting")
                with clean_android(
                    sdk_root=sdk, java_home=java, guards=private_directory(guards),
                    image=image, device=row["device"], generation=generation, request=request,
                    cancelled=cancelled, headless=headless,
                ) as (resource, adb):
                    try:
                        if not cancelled.is_set() and store.publish(request, {
                            **resource.endpoint, "adb_server_socket": f"tcp:127.0.0.1:{adb.port}",
                        }):
                            while not cancelled.wait(POLL):
                                if adb.child.poll() is not None or not resource.healthy():
                                    break
                    finally:
                        try:
                            _drain(store, request)
                        except Exception as error:
                            # Keep the physical marker; SDK teardown alone need
                            # not prove the external command is settled.
                            raise QuarantineError("Android lease command settlement unknown") from error
            except QuarantineError:
                verified = False
            except (LeaseError, OSError):
                # A failed exclusive generation create might mean someone
                # else's data exists. Do not remove it or release its place.
                if generation is None and (root / "generations" / request).exists():
                    verified = False
                store.fail(request)
            except BaseException:
                verified = False
                raise
            finally:
                done.set()
                if monitor is not None:
                    monitor.join()
                try:
                    if verified and generation is not None:
                        try:
                            shutil.rmtree(generation)
                        except OSError:
                            verified = False
                finally:
                    try:
                        store.finish(request, verified=verified)
                    finally:
                        if lock is not None:
                            os.close(lock)
    except BaseException:
        return 1
    return 0 if verified else 1


def snapshot(root: Path, store: AndroidLeases, row) -> dict:
    now = time.time()
    state = row["state"]
    endpoint = None
    if state == "active":
        if not owner_alive(root, row["id"]) or row["keeper_until"] <= now:
            state = "owner_unavailable"
        elif store.valid(row, now):
            endpoint = json.loads(row["endpoint"])
        else:
            state = "releasing"
    elif state in ("booting", "releasing") and row["keeper_until"] <= now:
        state = "owner_unavailable"
    elif state == "waiting" and row["waiter_until"] <= now:
        state = "expired"
    return {
        "id": row["id"], "generation": row["sequence"], "image": row["image"],
        "state": state, "endpoint": endpoint,
        "expires_in": max(0, row["expires"] - now) if endpoint else None,
        "cleanup_pending": state in {
            "booting", "releasing", "owner_unavailable", "quarantined",
        },
    }
