from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from resourcelease.process import CommandTimeout, launch_child, run_command


SYSTEM_IMAGE = "system-images;android-34;google_apis;arm64-v8a"
MAX_LOG_BYTES = 128 * 1024


_FAKE_TOOL = r'''from __future__ import annotations
import json
import os
from pathlib import Path
import signal
import socket
import sys
import time

root = Path(__FAKE_ROOT__)
control_path = root / "control.json"
trace_path = root / "calls.jsonl"

def control():
    return json.loads(control_path.read_text(encoding="utf-8"))

def record(tool, args):
    item = {
        "tool": tool,
        "args": args,
        "home": os.environ.get("HOME"),
        "android_user_home": os.environ.get("ANDROID_USER_HOME"),
        "android_avd_home": os.environ.get("ANDROID_AVD_HOME"),
        "tmpdir": os.environ.get("TMPDIR"),
        "android_tmp": os.environ.get("ANDROID_TMP"),
        "feature_override": os.environ.get("ANDROID_EMULATOR_FEATURES"),
        "netsim_overrides": sorted(key for key in os.environ if key.startswith("NETSIM_")),
    }
    with trace_path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(item, sort_keys=True) + "\n")

tool = os.environ.get("FAKE_ANDROID_TOOL_NAME", "")
args = sys.argv[1:]
record(tool, args)

if tool == "avdmanager":
    if args[:2] != ["create", "avd"]:
        print("unexpected avdmanager command", file=sys.stderr)
        raise SystemExit(64)
    name = args[args.index("-n") + 1]
    path = Path(args[args.index("-p") + 1])
    path.mkdir(parents=True)
    (path / "config.ini").write_text("avd.ini.encoding=UTF-8\n", encoding="utf-8")
    avd_home = Path(os.environ["ANDROID_AVD_HOME"])
    (avd_home / f"{name}.ini").write_text(f"path={path}\n", encoding="utf-8")
    mode = control().get("avdmanager", "ready")
    if mode == "create-fail":
        print("fixture avdmanager failure", file=sys.stderr)
        raise SystemExit(23)
    if mode == "create-hang":
        (root / "avdmanager-started").write_text(str(os.getpid()), encoding="ascii")
        while True:
            time.sleep(0.05)
    print(f"Created AVD {name}")
    raise SystemExit(0)

if tool in ("emulator", "netsimd"):
    if control().get(tool) == "exit":
        print(f"fixture {tool} startup failure", file=sys.stderr)
        raise SystemExit(17)
    if tool == "emulator":
        if "-port" in args:
            console_port = int(args[args.index("-port") + 1])
            adb_port = console_port + 1
            home_key = Path(os.environ["HOME"]) / ".android" / "adbkey.pub"
            emulator_key = Path(os.environ["ANDROID_EMULATOR_HOME"]) / "adbkey.pub"
            if not home_key.is_file() or home_key.read_bytes() != emulator_key.read_bytes():
                raise SystemExit("fixture ADB authentication keys differ")
        else:
            console_port, adb_port = (int(value) for value in args[args.index("-ports") + 1].split(","))
        ports = (console_port, adb_port)
    else:
        console_port = int(args[args.index("--grpc-port") + 1])
        ports = (console_port, int(args[args.index("--hci-port") + 1]))
        if control().get("netsimd") == "no-endpoint":
            ports = ()
    listeners = []
    marker_dir = root / "running"
    marker_dir.mkdir(exist_ok=True)
    marker = marker_dir / str(console_port)
    try:
        for port in ports:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.bind(("127.0.0.1", port))
            listener.listen(1)
            listeners.append(listener)
        marker.write_text(str(os.getpid()), encoding="ascii")
        if tool == "emulator" and "-port" in args:
            (Path(os.environ["ANDROID_USER_HOME"]).parent / "adb-home" / "serial").write_text(
                f"emulator-{console_port}", encoding="ascii",
            )
        (root / f"{tool}-started").write_text(str(os.getpid()), encoding="ascii")
        active = True

        def stop(_signal, _frame):
            global active
            active = False
            for listener in listeners:
                listener.close()
            if marker.exists():
                marker.unlink()
            delay = float(control().get("shutdown_delay", 0))
            if delay:
                time.sleep(delay)

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        while active:
            if control().get(tool) == "die":
                break
            if (tool == "netsimd" and control().get("netsimd") == "no-clients"
                    and (root / "trigger-netsim-timeout").exists()):
                retained = "--no-shutdown" in args
                (root / "netsim-timeout-result").write_text(
                    "retained" if retained else "expired", encoding="ascii",
                )
                if not retained:
                    break
            time.sleep(0.02)
    except OSError as error:
        print(f"fixture emulator port failure: {error}", file=sys.stderr)
        raise SystemExit(18)
    finally:
        for listener in listeners:
            try:
                listener.close()
            except OSError:
                pass
        if marker.exists():
            marker.unlink()
    raise SystemExit(0)

if tool == "adb":
    if args[:1] == ["keygen"]:
        key = Path(args[1])
        key.write_bytes(b"fake private key")
        key.with_suffix(".pub").write_bytes(b"fake public key " + str(key).encode())
        raise SystemExit(0)
    if args[:1] == ["-L"]:
        fd = int(args[1].removeprefix("acceptfd:"))
        listener = socket.socket(fileno=fd)
        while True:
            connection, _ = listener.accept()
            with connection, connection.makefile("rb") as stream:
                query = stream.read(int(stream.read(4), 16))
                serial_file = Path(os.environ["HOME"]) / "serial"
                if query == b"host:version":
                    answer = b"0029"
                elif query == b"host:devices":
                    answer = (
                        (serial_file.read_text() + "\tdevice\n").encode()
                        if serial_file.exists() else b""
                    )
                else:
                    raise SystemExit(64)
                connection.sendall(b"OKAY" + f"{len(answer):04x}".encode() + answer)
    if len(args) < 3 or args[0] != "-s":
        print("adb must target one exact serial", file=sys.stderr)
        raise SystemExit(64)
    serial = args[1]
    match = __import__("re").fullmatch(r"emulator-([0-9]+)", serial)
    if not match:
        print("invalid fake emulator serial", file=sys.stderr)
        raise SystemExit(64)
    running = (root / "running" / match.group(1)).exists()
    if args[2:] == ["get-state"]:
        if running:
            print("device")
            raise SystemExit(0)
        print("offline")
        raise SystemExit(1)
    if args[2:] == ["shell", "getprop", "sys.boot_completed"]:
        print("1" if running and control().get("boot_completed", True) else "0")
        raise SystemExit(0 if running else 1)
    if args[2:5] == ["shell", "sh", "-c"] and args[-3] == "resource-lease-ready":
        settings = control()
        (root / "readiness-started").touch()
        if settings.get("readiness") == "hang":
            while True:
                time.sleep(0.02)
        counter = root / "readiness-checks"
        checks = int(counter.read_text()) + 1 if counter.exists() else 1
        counter.write_text(str(checks))
        if not settings.get("package_manager", True):
            print("Package Manager not ready")
            raise SystemExit(1)
        if not settings.get("storage_mounted", True) or checks <= settings.get("storage_delay", 0):
            print("Primary storage not mounted")
            raise SystemExit(1)
        if not settings.get("download_ready", True):
            print("Download not ready")
            raise SystemExit(1)
        if not settings.get("storage_io", True):
            print("Storage write/read/delete probe failed")
            raise SystemExit(1)
        raise SystemExit(0)
    print("unsupported fake adb command", file=sys.stderr)
    raise SystemExit(64)

print(f"unexpected fake SDK tool: {tool}", file=sys.stderr)
raise SystemExit(64)
'''


@dataclass
class FakeAndroidSDK:
    root: Path
    sdk_root: Path
    java_home: Path
    control_path: Path
    trace_path: Path
    system_image: str = SYSTEM_IMAGE

    def configure(self, **values: object) -> None:
        settings = json.loads(self.control_path.read_text(encoding="utf-8"))
        settings.update(values)
        self.control_path.write_text(json.dumps(settings), encoding="utf-8")

    def calls(self, tool: str | None = None) -> list[dict[str, object]]:
        if not self.trace_path.exists():
            return []
        records = [json.loads(line) for line in self.trace_path.read_text().splitlines()]
        return [record for record in records if tool is None or record["tool"] == tool]


def make_fake_android_sdk(root: Path, *, mode: str = "ready") -> FakeAndroidSDK:
    """Build a deterministic fake installed SDK usable by direct and CLI tests."""
    root = Path(root).resolve()
    sdk_root = root / "sdk"
    java_home = root / "java"
    avdmanager = sdk_root / "cmdline-tools" / "latest" / "bin" / "avdmanager"
    emulator = sdk_root / "emulator" / "emulator"
    netsimd = sdk_root / "emulator" / "netsimd"
    adb = sdk_root / "platform-tools" / "adb"
    image = sdk_root / "system-images" / "android-34" / "google_apis" / "arm64-v8a" / "system.img"
    for path in (avdmanager, emulator, adb, java_home / "bin" / "java"):
        path.parent.mkdir(parents=True, exist_ok=True)
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"deterministic fake installed system image")
    (image.parent / "source.properties").write_text(
        "Pkg.Revision=1.0.0\n", encoding="utf-8",
    )
    control_path = root / "control.json"
    control_path.write_text(json.dumps({"mode": mode}), encoding="utf-8")
    trace_path = root / "calls.jsonl"
    driver_path = root / "fake_android_tool.py"
    driver_path.write_text(
        _FAKE_TOOL.replace("__FAKE_ROOT__", repr(str(root))),
        encoding="utf-8",
    )
    for executable in (avdmanager, emulator, adb, netsimd):
        executable.write_text(
            "#!/usr/bin/env python3\n"
            "import os, pathlib, runpy\n"
            "os.environ['FAKE_ANDROID_TOOL_NAME'] = pathlib.Path(__file__).name\n"
            f"runpy.run_path({str(driver_path)!r}, run_name='__main__')\n",
            encoding="utf-8",
        )
        executable.chmod(0o700)
    java = java_home / "bin" / "java"
    java.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    java.chmod(0o700)
    return FakeAndroidSDK(root, sdk_root, java_home, control_path, trace_path)


class ProcessHelperTests(unittest.TestCase):
    def test_real_python_child_output_and_log_are_bounded(self):
        with tempfile.TemporaryDirectory() as temporary:
            log = Path(temporary) / "python.log"
            result = run_command(
                [sys.executable, "-c", "print('x' * 1000000)"],
                env=os.environ.copy(),
                timeout=5,
                log_path=log,
            )
            self.assertEqual(result.returncode, 0)
            self.assertLessEqual(len(result.output.encode()), 32 * 1024)
            self.assertLessEqual(log.stat().st_size, MAX_LOG_BYTES)

    def test_real_python_command_timeout_reaps_its_direct_child(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pid_file = root / "pid"
            log = root / "timeout.log"
            code = (
                "import os,time; "
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); "
                "time.sleep(30)"
            )
            with self.assertRaises(CommandTimeout):
                run_command(
                    [sys.executable, "-c", code],
                    env=os.environ.copy(),
                    timeout=0.2,
                    log_path=log,
                )
            pid = int(pid_file.read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_real_python_live_direct_child_stops_without_pid_recovery(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pid_file = root / "pid"
            code = (
                "import os,time; "
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); "
                "time.sleep(30)"
            )
            child = launch_child(
                [sys.executable, "-c", code],
                env=os.environ.copy(),
                log_path=root / "child.log",
            )
            deadline = time.monotonic() + 3
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(pid_file.exists())
            pid = int(pid_file.read_text())
            child.stop(grace=1, kill_timeout=1)
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
