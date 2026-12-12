# resource-lease

A small CLI for jobs that need exclusive access to an Android emulator.

Acquire a fresh emulator, run commands on its private ADB connection, and
release it when done. Up to three leases can be active; later requests wait
in order. The tool runs locally without third-party Python dependencies.

## What you need

- Python 3.11 or newer on macOS or Linux. Windows is not supported.
- An Android SDK with `avdmanager`, `emulator`, `adb`, and a system image already
  installed. The tool does not download SDK components.
- A JDK compatible with your SDK command-line tools.
- Hardware acceleration and enough memory to run the leased emulators.

CI uses a fake SDK. See [verification notes](docs/testing.md) for the distinction
between those tests and an opt-in desktop check.

## Install from a checkout

```sh
git clone https://github.com/rovkinmax/resource-lease.git
cd resource-lease
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/resource-lease --help
```

The examples below assume `.venv/bin` is on your `PATH`:

```sh
source .venv/bin/activate
```

Prefer a single file? [Build a zipapp](docs/testing.md#build-and-check-the-packages)
and use `python3 resource-lease.pyz` in place of `resource-lease`.

## Lease a clean emulator

Set up the local account once with your installed SDK and JDK:

```sh
resource-lease android configure --sdk "$ANDROID_HOME" --java-home "$JAVA_HOME"
```

Pick an exact package from the list. Use a new private receipt path for
each new lease, and keep the same receipt if an acquire reply is lost:

```sh
resource-lease android list
lease="$HOME/.local/state/resource-lease/job-42.lease.json"
resource-lease android acquire \
  --image 'system-images;android-36.1;google_apis_playstore;arm64-v8a' \
  --lease "$lease"
resource-lease android exec --lease "$lease" -- adb shell getprop ro.build.version.sdk_full
resource-lease android exec --lease "$lease" -- adb shell getprop ro.product.cpu.abi
resource-lease android release --lease "$lease"
```

The emulator opens a window by default. An operator can sign in directly
in that window while the caller keeps renewing the same lease. Pass
`--headless` on `acquire` for unattended automation; use the same mode
when retrying with the same receipt.

For a caller that must own the first publication, pass `--create-only` on
`acquire`. If the receipt path is already occupied, the command exits with
status 3 and leaves the existing lease with its original owner. Keep the
returned `id` and pass `--expect-id ID` to `inspect`, `exec`, `renew`,
`cancel` or `release` so the command checks the original request.

Both commands use the same emulator and private ADB server. Exiting
`exec` does not close the lease. If work takes longer, have the caller
run `resource-lease android renew --lease "$lease"` at least every 40
seconds while the lease is in use. After 120 seconds without renewal, the
lease expires and starts cleanup. Do not detach work from `exec`.

The fourth request waits when three places are in use, including boot
and teardown. Press Ctrl+C to cancel a waiting acquisition. `inspect`
reads status without renewing; use `--device` on `acquire` for an SDK
hardware profile when needed. Manual Android Studio devices are outside
this limit. Do not delete host state to recover from uncertain cleanup.
[Clean lease reference](docs/reference.md#clean-android-launch).

## Recovery

If cleanup cannot be verified, the tool fences the lease and preserves its
physical interlocks. Do not delete state or kill a process by a recorded PID.
See the [recovery boundary](docs/reference.md#failure-and-recovery-boundary).

## Development

```sh
python3 -m unittest discover -s tests -p 'test_*.py'
```

Tests use temporary directories and fake SDK processes; they do not need an
Android installation. Pull-request CI also checks package installation and
the standalone zipapp. See [CONTRIBUTING.md](CONTRIBUTING.md) for the full local
checks and [docs/testing.md](docs/testing.md) for an opt-in real-emulator check.

## License

[MIT](LICENSE).
