"""Android Emulator backend for the standalone resource-lease service."""
from __future__ import annotations

from dataclasses import dataclass
import errno
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import stat
import time
from threading import Event, Lock
from typing import Mapping
import uuid

from resourcelease.model import LeaseError, QuarantineError
from resourcelease.backends.android_adb import OwnedAdb
from resourcelease.process import (
    CommandCancelled,
    CommandTimeout,
    ManagedProcess,
    launch_child,
    run_command,
)


DEFAULT_MEMORY_MB = 2048
DEFAULT_BOOT_TIMEOUT = 180.0
MAX_EMULATOR_PORT = 5682
COMMAND_TIMEOUT = 5.0
PORT_RELEASE_TIMEOUT = 5.0
PORT_POLL_INTERVAL = 0.1
SYSTEM_IMAGE = re.compile(
    r"system-images;android-[1-9][0-9]*(?:\.[0-9]+|-ext[1-9][0-9]*)?"
    r";[A-Za-z0-9_.+-]+;[A-Za-z0-9_.+-]+\Z"
)
DEVICE_PROFILE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,127}\Z")

_READINESS_SCRIPT = r"""
fail() { echo "$1" >&2; exit 1; }
storage=$1
token=$2
package=$(pm path android) || fail "Package Manager not ready"
case "$package" in package:*) ;; *) fail "Package Manager not ready";; esac
primary=$(readlink -f "$storage" 2>/dev/null) ||
    primary=$(cd -P "$storage" 2>/dev/null && pwd -P) ||
    fail "Primary storage unavailable"
case "$primary" in /storage/emulated/*) ;; *) fail "Unsupported primary storage";; esac
user=${primary#/storage/emulated/}
case "$user" in ''|*[!0-9]*) fail "Unsupported primary storage user";; esac
volumes=$(sm list-volumes emulated) || fail "StorageManager not ready"
[ "${#volumes}" -le 4096 ] || fail "StorageManager output exceeded its bound"
# Older Android shells require a writable temporary directory for a here-document.
check_volume() (
    set -f
    seen=0
    state=
    while [ -n "$volumes" ]; do
        case "$volumes" in
            *'
'*) line=${volumes%%'
'*}; volumes=${volumes#*'
'};;
            *) line=$volumes; volumes=;;
        esac
        set -- $line
        case "${1-}" in
            emulated|"emulated;$user")
                [ "$seen" = 0 ] || fail "Ambiguous primary storage"
                seen=1
                state=${2-};;
        esac
    done
    [ "$seen" = 1 ] && [ "$state" = mounted ] || fail "Primary storage not mounted"
)
check_volume || exit 1
target="$storage/Download"
[ -d "$target" ] || fail "Download not ready"
probe="$target/.resource-lease-ready-$token"
(set -C; : > "$probe") 2>/dev/null || fail "Storage probe creation failed"
trap 'rm -f "$probe"' 0
printf '%s' "$token" > "$probe" || fail "Storage probe write failed"
actual=$(cat "$probe") || fail "Storage probe read failed"
[ "$actual" = "$token" ] || fail "Storage probe content differs"
rm "$probe" || fail "Storage probe cleanup failed"
trap - 0
"""


@dataclass(frozen=True)
class _Options:
    sdk_root: Path
    java_home: Path
    system_image: str
    console_port: int
    memory_mb: int
    boot_timeout: float
    device_profile: str | None
    avdmanager: Path
    emulator: Path
    adb: Path
    netsimd: Path

    @property
    def adb_port(self) -> int:
        return self.console_port + 1

    @property
    def grpc_port(self) -> int:
        return self.console_port + 10000

    @property
    def hci_port(self) -> int:
        return self.console_port + 20000

    @property
    def ports(self) -> tuple[int, ...]:
        return self.console_port, self.adb_port, self.grpc_port, self.hci_port

    def environment(self, private_home: Path, avd_home: Path) -> dict[str, str]:
        # Keep the caller's real HOME: SDK launcher scripts and the host runtime
        # may need it. Redirect Android SDK state into the selected private home.
        environment = os.environ.copy()
        environment.update({
            "ANDROID_HOME": str(self.sdk_root),
            "ANDROID_SDK_ROOT": str(self.sdk_root),
            "JAVA_HOME": str(self.java_home),
            "ANDROID_USER_HOME": str(private_home),
            "ANDROID_EMULATOR_HOME": str(private_home),
            "ANDROID_AVD_HOME": str(avd_home),
        })
        additions = (
            self.java_home / "bin",
            self.avdmanager.parent,
            self.emulator.parent,
            self.adb.parent,
        )
        inherited = environment.get("PATH", "")
        environment["PATH"] = os.pathsep.join(
            [*(str(path) for path in additions), inherited] if inherited else
            [str(path) for path in additions]
        )
        return environment


def _executable(path: Path, label: str) -> Path:
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except (OSError, RuntimeError) as error:
        raise LeaseError(f"Android {label} is missing: {path}") from error
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
        raise LeaseError(f"Android {label} is not an executable file: {path}")
    return resolved


def _find_avdmanager(sdk_root: Path) -> Path:
    tools = sdk_root / "cmdline-tools"
    candidates = [tools / "latest" / "bin" / "avdmanager"]
    try:
        versions = [
            child for child in tools.iterdir()
            if child.is_dir() and re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", child.name)
        ]
    except OSError:
        versions = []
    versions.sort(
        key=lambda path: tuple(int(part) for part in path.name.split(".")),
        reverse=True,
    )
    candidates.extend(path / "bin" / "avdmanager" for path in versions)
    for candidate in candidates:
        try:
            return _executable(candidate, "avdmanager")
        except LeaseError:
            continue
    raise LeaseError(f"Android SDK has no installed command-line tools avdmanager: {tools}")


def clean_options(sdk_root: Path, java_home: Path, image: str, device: str | None, port: int) -> _Options:
    _executable(java_home / "bin" / "java", "Java runtime")
    return _Options(
        sdk_root, java_home, image, port, DEFAULT_MEMORY_MB, DEFAULT_BOOT_TIMEOUT, device,
        _find_avdmanager(sdk_root),
        _executable(sdk_root / "emulator" / "emulator", "emulator"),
        _executable(sdk_root / "platform-tools" / "adb", "adb"),
        _executable(sdk_root / "emulator" / "netsimd", "netsimd"),
    )


def _port_bindable(port: int) -> bool:
    """Return whether this port can be rebound on both local IP stacks."""
    # Check loopback as well as wildcard: SO_REUSEADDR can permit a wildcard
    # probe alongside a listener bound only to loopback on BSD-derived hosts.
    checks = [
        (socket.AF_INET, ("0.0.0.0", port)),
        (socket.AF_INET, ("127.0.0.1", port)),
    ]
    if socket.has_ipv6:
        checks.extend((
            (socket.AF_INET6, ("::", port)),
            (socket.AF_INET6, ("::1", port)),
        ))
    for family, address in checks:
        try:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                if family == socket.AF_INET6 and hasattr(socket, "IPV6_V6ONLY"):
                    probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(address)
                probe.listen(1)
        except OSError as error:
            if error.errno == errno.EADDRINUSE:
                return False
            if family == socket.AF_INET6 and error.errno in {
                errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, errno.EPROTONOSUPPORT,
            }:
                continue
            raise QuarantineError(f"cannot establish whether TCP port {port} is free") from error
    return True


def _assert_ports_free(options: _Options) -> None:
    for port in options.ports:
        if not _port_bindable(port):
            raise LeaseError(f"Android emulator port {port} is already in use")


def _require_generation(directory: Path) -> Path:
    try:
        generation = Path(directory).resolve(strict=True)
        info = generation.stat()
    except (OSError, RuntimeError) as error:
        raise LeaseError("Android generation directory is unavailable") from error
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise LeaseError("Android generation directory must be an owned directory")
    return generation


def _create_private_home(generation: Path) -> tuple[Path, Path, str]:
    private_home = generation / "android-home"
    created = False
    created_info = None
    try:
        private_home.mkdir(mode=0o700, exist_ok=False)
        created = True
        created_info = private_home.lstat()
        marker = uuid.uuid4().hex
        descriptor = os.open(
            private_home / ".resource-lease-owner",
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
            stream.write(marker)
            stream.flush()
            os.fsync(stream.fileno())
        avd_home = private_home / "avd"
        avd_home.mkdir(mode=0o700)
        return private_home, avd_home, marker
    except OSError as error:
        if created:
            try:
                if created_info is None:
                    raise QuarantineError(
                        "cannot verify newly created private Android home; preserving it"
                    )
                current_info = private_home.lstat()
                if (not stat.S_ISDIR(current_info.st_mode)
                        or current_info.st_uid != os.getuid()
                        or (current_info.st_dev, current_info.st_ino)
                        != (created_info.st_dev, created_info.st_ino)):
                    raise QuarantineError(
                        "private Android home changed during partial creation; preserving it"
                    )
                shutil.rmtree(private_home)
            except QuarantineError:
                raise
            except OSError as cleanup_error:
                raise QuarantineError(
                    "could not clean a partial private Android home"
                ) from cleanup_error
        raise LeaseError(f"cannot create private Android home: {private_home}") from error


def _remove_private_home(generation: Path, private_home: Path, marker: str) -> None:
    if not private_home.exists() and not private_home.is_symlink():
        return
    try:
        info = private_home.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise QuarantineError("private Android home changed type or owner; preserving it")
        if private_home.parent.resolve(strict=True) != generation:
            raise QuarantineError("private Android home escaped its lease generation")
        marker_path = private_home / ".resource-lease-owner"
        marker_info = marker_path.lstat()
        if (not stat.S_ISREG(marker_info.st_mode) or marker_info.st_uid != os.getuid()
                or marker_info.st_size != 32):
            raise QuarantineError("private Android home ownership marker changed; preserving it")
        descriptor = os.open(
            marker_path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            opened_info = os.fstat(descriptor)
            if (not stat.S_ISREG(opened_info.st_mode)
                    or opened_info.st_uid != os.getuid()
                    or opened_info.st_size != 32
                    or (opened_info.st_dev, opened_info.st_ino)
                    != (marker_info.st_dev, marker_info.st_ino)):
                raise QuarantineError(
                    "private Android home ownership marker changed; preserving it"
                )
            marker_contents = os.read(descriptor, 33)
        finally:
            os.close(descriptor)
        if marker_contents != marker.encode("ascii"):
            raise QuarantineError("private Android home ownership marker changed; preserving it")
        shutil.rmtree(private_home)
        if private_home.exists() or private_home.is_symlink():
            raise QuarantineError("private Android home remains after scoped cleanup")
    except QuarantineError:
        raise
    except OSError as error:
        raise QuarantineError("could not remove the SDK-created private AVD generation") from error


def _command_error(label: str, result, timeout: float | None = None) -> LeaseError:
    output = result.output.strip()
    if len(output) > 1200:
        output = output[:1200] + "…"
    details = f": {output}" if output else ""
    if timeout is None:
        return LeaseError(
            f"{label} exited with status {result.returncode}{details}; "
            f"bounded log: {result.log_path}"
        )
    return LeaseError(
        f"{label} timed out after {timeout:g}s{details}; bounded log: {result.log_path}"
    )


class AndroidBackend:
    """Supervise an SDK-owned disposable AVD."""

    def start(
        self, options: _Options, directory: Path, cancelled: Event, *, owned_adb: OwnedAdb, headless: bool,
    ) -> AndroidResource:
        generation = _require_generation(directory)
        _assert_ports_free(options)
        private_home, avd_home, marker = _create_private_home(generation)
        avd_name = f"resource_lease_{uuid.uuid4().hex[:16]}"
        avd_path = avd_home / f"{avd_name}.avd"
        environment = options.environment(private_home, avd_home)
        avdmanager_log = generation / "android-avdmanager.log"
        emulator_log = generation / "android-emulator.log"
        adb_log = generation / "android-adb.log"
        child: ManagedProcess | None = None
        netsimd: ManagedProcess | None = None

        try:
            environment = owned_adb.emulator_environment(environment, private_home)
            temporary = private_home / "netsim-tmp"
            temporary.mkdir(mode=0o700)
            child_environment = {
                key: value for key, value in environment.items()
                if key != "ANDROID_EMULATOR_FEATURES" and not key.startswith("NETSIM_")
            }
            child_environment.update(TMPDIR=str(temporary), ANDROID_TMP=str(temporary))
            if cancelled.is_set():
                raise LeaseError("Android resource start cancelled before AVD creation")
            avd_arguments = [
                options.avdmanager, "create", "avd", "-n", avd_name,
                "-k", options.system_image, "-p", avd_path,
            ]
            if options.device_profile is not None:
                avd_arguments.extend(("--device", options.device_profile))
            created = run_command(
                avd_arguments,
                env=environment,
                timeout=60,
                log_path=avdmanager_log,
                input_data=b"no\n",
                cancelled=cancelled,
            )
            if created.returncode:
                raise _command_error("avdmanager create", created)
            if not (avd_path / "config.ini").is_file():
                raise LeaseError(
                    "avdmanager reported success without creating the fresh AVD: "
                    f"{avd_path}"
                )
            if cancelled.is_set():
                raise LeaseError("Android resource start cancelled after AVD creation")

            # A foreign process may have claimed a port while avdmanager ran.
            _assert_ports_free(options)
            deadline = time.monotonic() + options.boot_timeout
            netsimd = launch_child(
                [
                    options.netsimd, "--instance", str(options.console_port),
                    "--grpc-port", str(options.grpc_port),
                    "--hci-port", str(options.hci_port),
                    "--logtostderr", "--no-cli-ui", "--no-web-ui", "--no-test-beacons",
                    "--no-shutdown",
                ],
                env=child_environment,
                log_path=generation / "android-netsimd.log",
            )
            self._wait_transport(options, netsimd, deadline, cancelled)
            child = launch_child(
                [
                    options.emulator,
                    "-avd", avd_name,
                    "-port", str(options.console_port), "-adb-path", options.adb,
                    "-memory", str(options.memory_mb),
                    *(("-no-window",) if headless else ()),
                    "-no-snapshot",
                    "-no-boot-anim",
                    "-no-metrics",
                    "-crash-report-mode", "disabled",
                    "-packet-streamer-endpoint", f"127.0.0.1:{options.grpc_port}",
                ],
                env=child_environment,
                log_path=emulator_log,
            )
            self._wait_ready(options, child, environment, adb_log, cancelled, netsimd, deadline)
            return AndroidResource(
                self, options, generation, private_home, marker, environment,
                avd_name, child, emulator_log, adb_log, netsimd,
            )
        except BaseException as failure:
            if isinstance(failure, QuarantineError):
                try:
                    self._stop_children(child, netsimd)
                    self._wait_ports_free(options)
                except BaseException as stop_error:
                    if hasattr(failure, "add_note"):
                        failure.add_note(f"child cleanup uncertain; generation preserved: {stop_error}")
                raise
            try:
                self._stop_children(child, netsimd)
                if child is not None or netsimd is not None:
                    self._wait_ports_free(options)
                _remove_private_home(generation, private_home, marker)
            except QuarantineError as cleanup_error:
                raise cleanup_error from failure
            except BaseException as cleanup_error:
                raise QuarantineError(
                    "Android startup failed and cleanup could not be proven"
                ) from cleanup_error
            if isinstance(failure, (KeyboardInterrupt, SystemExit)):
                raise
            if isinstance(failure, LeaseError):
                raise
            raise LeaseError(f"Android resource start failed: {failure}") from failure

    @staticmethod
    def _stop_children(*children: ManagedProcess | None) -> None:
        failures = []
        for child in children:
            if child is not None:
                try:
                    child.stop(grace=10, kill_timeout=3)
                except BaseException as error:
                    failures.append(error)
        if failures:
            failure = QuarantineError("owned Android child cleanup could not be proven")
            for error in failures:
                failure.add_note(str(error))
            raise failure from failures[0]

    @staticmethod
    def _require_transport_alive(child: ManagedProcess) -> None:
        status = child.poll()
        if status is not None:
            child.wait(timeout=0)
            raise LeaseError(
                f"Android netsimd exited with status {status}; bounded log: {child.log_path}"
            )

    def _wait_transport(
        self, options: _Options, child: ManagedProcess, deadline: float, cancelled: Event,
    ) -> None:
        while True:
            if cancelled.is_set():
                raise CommandCancelled("Android transport startup cancelled")
            self._require_transport_alive(child)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LeaseError("Android netsimd endpoint startup timed out")
            try:
                with socket.create_connection(
                    ("127.0.0.1", options.grpc_port), timeout=min(0.25, remaining),
                ):
                    return
            except OSError:
                cancelled.wait(min(0.1, max(0, deadline - time.monotonic())))

    def _wait_ready(
        self,
        options: _Options,
        child: ManagedProcess,
        environment: Mapping[str, str],
        adb_log: Path,
        cancelled: Event,
        netsimd: ManagedProcess,
        deadline: float,
    ) -> None:
        serial = f"emulator-{options.console_port}"
        last_error = ""
        boot_completed = False
        probe_token = uuid.uuid4().hex
        while True:
            if cancelled.is_set():
                raise CommandCancelled("Android emulator boot cancelled")
            self._require_transport_alive(netsimd)
            status = child.poll()
            if status is not None:
                child.wait(timeout=0)
                output = child.output.strip()
                if len(output) > 1200:
                    output = output[:1200] + "…"
                detail = f": {output}" if output else ""
                raise LeaseError(
                    f"Android emulator exited before readiness with status {status}{detail}; "
                    f"bounded log: {child.log_path}"
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                suffix = f"; last ADB result: {last_error}" if last_error else ""
                timeout_message = (
                    "booted, but readiness checks did not pass" if boot_completed else "did not boot"
                )
                raise LeaseError(
                    f"Android emulator {timeout_message} within {options.boot_timeout:g}s{suffix}; "
                    f"bounded emulator/ADB logs: {child.log_path}, {adb_log}"
                )
            command_timeout = min(COMMAND_TIMEOUT, remaining)
            try:
                state = run_command(
                    [options.adb, "-s", serial, "get-state"],
                    env=environment,
                    timeout=command_timeout,
                    log_path=adb_log,
                    cancelled=cancelled,
                    append_log=True,
                )
                if state.returncode == 0 and state.output.strip() == "device":
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        continue
                    boot = run_command(
                        [options.adb, "-s", serial, "shell", "getprop", "sys.boot_completed"],
                        env=environment,
                        timeout=min(COMMAND_TIMEOUT, remaining),
                        log_path=adb_log,
                        cancelled=cancelled,
                        append_log=True,
                    )
                    if boot.returncode == 0 and boot.output.strip() == "1":
                        boot_completed = True
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            continue
                        ready = run_command(
                            [
                                options.adb, "-s", serial, "shell", "sh", "-c",
                                shlex.quote(_READINESS_SCRIPT), "resource-lease-ready",
                                "/sdcard", probe_token,
                            ],
                            env=environment,
                            timeout=min(COMMAND_TIMEOUT, remaining),
                            log_path=adb_log,
                            cancelled=cancelled,
                            append_log=True,
                        )
                        if ready.returncode == 0 and time.monotonic() < deadline:
                            if cancelled.is_set():
                                raise CommandCancelled("Android emulator boot cancelled")
                            self._require_transport_alive(netsimd)
                            if child.poll() is None:
                                return
                        last_error = ready.output.strip() or f"readiness exited {ready.returncode}"
                    else:
                        last_error = boot.output.strip() or f"boot check exited {boot.returncode}"
                else:
                    last_error = state.output.strip() or f"ADB state exited {state.returncode}"
            except CommandCancelled:
                raise
            except QuarantineError:
                raise
            except (CommandTimeout, LeaseError) as error:
                last_error = str(error)
            cancelled.wait(min(0.25, max(0, deadline - time.monotonic())))

    def _check_ready(
        self,
        options: _Options,
        environment: Mapping[str, str],
        log_path: Path,
    ) -> bool:
        serial = f"emulator-{options.console_port}"
        try:
            state = run_command(
                [options.adb, "-s", serial, "get-state"],
                env=environment,
                timeout=COMMAND_TIMEOUT,
                log_path=log_path,
                append_log=True,
            )
            if state.returncode or state.output.strip() != "device":
                return False
            boot = run_command(
                [options.adb, "-s", serial, "shell", "getprop", "sys.boot_completed"],
                env=environment,
                timeout=COMMAND_TIMEOUT,
                log_path=log_path,
                append_log=True,
                hold_stdin_open=True,
            )
            return boot.returncode == 0 and boot.output.strip() == "1"
        except QuarantineError:
            raise
        except LeaseError:
            return False

    def _wait_ports_free(self, options: _Options) -> None:
        deadline = time.monotonic() + PORT_RELEASE_TIMEOUT
        while True:
            if all(_port_bindable(port) for port in options.ports):
                return
            if time.monotonic() >= deadline:
                raise QuarantineError(
                    "Android children exited but their emulator/transport ports remain occupied"
                )
            time.sleep(PORT_POLL_INTERVAL)


class AndroidResource:
    """A ready AVD with owned emulator and transport direct-child handles."""

    def __init__(
        self,
        backend: AndroidBackend,
        options: _Options,
        generation: Path,
        private_home: Path,
        marker: str,
        environment: Mapping[str, str],
        avd_name: str,
        child: ManagedProcess,
        emulator_log: Path,
        adb_log: Path,
        netsimd: ManagedProcess,
    ):
        self._backend = backend
        self._options = options
        self._generation = generation
        self._private_home = private_home
        self._marker = marker
        self._environment = dict(environment)
        self._avd_name = avd_name
        self._child = child
        self._netsimd = netsimd
        self._emulator_log = emulator_log
        self._adb_log = adb_log
        self._health_lock = Lock()
        self._last_health_at = 0.0
        self._last_health = True
        self._stopped = False
        self._endpoint = {
            "adb_serial": f"emulator-{options.console_port}",
            "console_port": str(options.console_port),
            "adb_port": str(options.adb_port),
        }

    @property
    def endpoint(self) -> Mapping[str, str]:
        return dict(self._endpoint)

    def healthy(self) -> bool:
        if self._stopped or self._child.poll() is not None or self._netsimd.poll() is not None:
            return False
        now = time.monotonic()
        with self._health_lock:
            if now - self._last_health_at < 1.0:
                return self._last_health
            self._last_health = self._backend._check_ready(
                self._options, self._environment, self._adb_log,
            )
            self._last_health_at = time.monotonic()
            return self._last_health

    def stop(self) -> None:
        if self._stopped:
            return
        self._backend._stop_children(self._child, self._netsimd)
        self._backend._wait_ports_free(self._options)
        _remove_private_home(self._generation, self._private_home, self._marker)
        self._stopped = True
