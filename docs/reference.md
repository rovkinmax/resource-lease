# Standalone resource lease CLI

This tool manages local Android leases without a CI server, task tracker,
or package registry. The Android command leases a fresh AVD.
Python 3.11+ and POSIX file locking are required. It does not install itself.

## Clean Android launch

`android configure --sdk PATH --java-home PATH` initializes the private
authority under the operating-system account's home. The same call can
explicitly upgrade the previous foreground-launch database only when it
has no requests or generations and the SDK/JDK paths match. It will not
automatically migrate on `acquire`. An old executable cannot operate on
the upgraded authority. Do not replace the database with an empty one to
recover or roll back.

`android list` prints exact installed package IDs, not a compatibility
promise for every image. Use these commands with a private receipt file:

| Command | Behavior |
| --- | --- |
| `android acquire --image PACKAGE [--device SDK_ID] [--headless] --lease FILE [--wait SECONDS]` | Atomically registers one waiting request for the receipt. A repeat with the same receipt, image/profile and launch mode observes the original request. Waits up to 300 seconds by default, then requests cancellation if still pending. No substitution or download for a missing, invalid or changed package. |
| `android exec --lease FILE -- COMMAND [ARG ...]` | Runs one foreground command with the lease's `ANDROID_SERIAL`, `ADB_SERVER_SOCKET` and SDK PATH. Returns its exit status without releasing or renewing. There can be only one live command per lease. |
| `android inspect --lease FILE` | Reports status, without renewing or starting anything. |
| `android renew --lease FILE` | Extends a still-active lease to 120 seconds. Renew at least every 40 seconds while working. |
| `android cancel --lease FILE [--wait SECONDS]` | Cancels a waiting or booting request. For an active lease use `release`. |
| `android release --lease FILE [--wait SECONDS]` | Fences the endpoint and waits for cleanup, up to 120 seconds by default. A pending or unverified cleanup returns nonzero. |

Pass `--create-only` to `acquire` to require exclusive publication of a
new receipt. If the destination is occupied at publication, the command
leaves it untouched, exits with status `3`, and writes one JSON object to
stdout with empty stderr:

```json
{"schema":"resource-lease-android-acquire-v1","outcome":"receipt_exists"}
```

On success the status describes the receipt created by this invocation.
Use the returned `id` with `--expect-id ID` on `inspect`, `exec`, `renew`,
`cancel`, or `release`. Each command checks that the private receipt names
that original request before observing or acting on it. A mismatch gives
an error; a caller that loses the first acquire reply must resolve ownership
before using that receipt. This is cooperative ownership within one account.

The JSON status contains `id`, `generation`, `image`, `state`, `endpoint`,
`expires_in` and `cleanup_pending`. Only an active lease with a live
supervisor has an endpoint; `endpoint.adb_serial` and
`endpoint.adb_server_socket` describe the same owned device. The receipt
is never included in status. Keep it private and separate from evidence.
By default the emulator opens a window; `--headless` suppresses it for
automation. To let an operator interact with the visible emulator, keep
renewing the same lease while waiting. No device state survives release.
Receipts created before the launch mode was introduced remain headless.
Use `--headless` to retry acquisition with one of those receipts. An older
executable cannot read a new visible receipt: settle it with this version
before switching back.

A terminal receipt cannot create a second lease. A missing receipt file is
a request for a new lease, so do not remove it while it may still own work.
`exec`
inherits caller arguments and streams and is not a sandbox; do not
daemonize or use its device endpoint outside the lease.

Device adapters launched by `exec` can revalidate the current command with
`android inspect --owned-command --lease "$RESOURCE_LEASE_ANDROID_RECEIPT"`.
The inherited `RESOURCE_LEASE_ANDROID_COMMAND` is private command proof;
do not store it in evidence or copy it to another process tree. That
inspection must fail outside the current command, after expiry or loss of
ownership, and does not renew. An adapter with separately supervised native
children writes `B` to the inherited `RESOURCE_LEASE_ANDROID_UNSAFE_FD`
before starting its native process scope, then `C` only after verifying
that the scope has stopped. At most one scope per `exec` is supported.
An incomplete or malformed sequence (including `!` for explicit
uncertainty) fences the lease and requests quarantine. Use no bytes for a
command that does not open such a scope; a nonzero result after confirmed
settlement does not by itself imply unknown cleanup.

Independent callers share one FIFO and three places. A per-lease process
owns the SDK children and physical guards, independent of individual CLI
calls. The private loopback ADB listener uses the same physical-port
interlock as the four emulator/transport ports. A listener port with an
unresolved marker is not reused, even when the socket can be bound.
Boot, use and teardown occupy a place until cleanup is verified.
Expiry, cancelled boot, and release drain owned work before teardown.
If an owner or command disappears without verifiable cleanup, the endpoint
is fenced and the reservation stays counted. This route does not adopt
PIDs, stop the default ADB server, or control manually launched devices.

## Failure and recovery boundary

Only the exact original receipt can observe or settle a lease. If a response
is lost, inspect that receipt before taking further action. A `quarantined`
result or `cleanup_pending: true` is not a successful release. Retain the
receipt, generation and physical lock files. Do not delete interlocks, assume
that an expired lease implies a stopped command, or replay a command whose
outcome is unknown.

This version rejects the old top-level `--root` commands without accessing
pool state. It does not migrate or delete old pool data. Use the original
compatible binary and its original state directory to settle old leases or
recover retained AVDs. Never retry an old pool receipt with `android acquire`.

## OSM-195 generation 24 maintenance

The standalone `scripts/recover-android-quarantine` entry handles the
original generation 24 incident on the reviewed cooperative Mac account.
The ordinary lease CLI still reports quarantine until its physical and
database recovery is verified. Keep launch and registration frozen while
the operator and independent witness qualify the maintenance window.

Extract the script from the reviewed provider source revision into
owner-only custody. Verify its approved hash and invoke it with the
approved physical Python and `-I -S -B`. The private instance manifest
binds the boot, original receipt and journal, the exact provider and
observer, authority paths, file identities, and row digests. Read-only
preflight uses the same instance and command without an action flag:

```sh
"$python" -I -S -B "$maintenance_script" \
  --manifest "$manifest" --manifest-sha256 "$approved_manifest_sha256" \
  --expect-id "$original_receipt_id"
```

Use `--apply` during the approved maintenance window. The entry holds
the original keeper and five port guards and reserves both address
families while the reviewed host observer checks original processes and
resource handles. It writes `restore.json` in the empty private archive
parent, archives the original generation on the same filesystem, and
clears the checked markers on the original inodes. A short authenticated
SQLite transaction changes the original row to `released` last. Verify
release on the original receipt, the archived directory, the five guards,
and preservation of quarantines 1 and 2. Retain both observer request
digests from the result with the maintenance evidence. The original journal still
records unknown app and system-log observations.

After any interruption, retain the freeze and compare the original
receipt, archived and original paths, marker bytes, and database row.
The reviewed `--restore-precommit` action uses the same manifest and
sealed record to restore the original directory and guard markers while
the original row is still quarantined. A committed release requires
independent readback of the complete expected terminal state. Keep the
sealed record and the original evidence private.
