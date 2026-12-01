# Standalone resource lease CLI

This tool manages local Android leases without a CI server, task tracker,
or package registry. The Android command runs a fresh AVD without a pool.
The existing `--root` interface still supports configured pools.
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
| `android acquire --image PACKAGE [--device SDK_ID] --lease FILE [--wait SECONDS]` | Atomically registers one waiting request for the receipt. A repeat with the same receipt and image/profile observes the original request. Waits up to 300 seconds by default, then requests cancellation if still pending. No substitution or download for a missing, invalid or changed package. |
| `android exec --lease FILE -- COMMAND [ARG ...]` | Runs one foreground command with the lease's `ANDROID_SERIAL`, `ADB_SERVER_SOCKET` and SDK PATH. Returns its exit status without releasing or renewing. There can be only one live command per lease. |
| `android inspect --lease FILE` | Reports status, without renewing or starting anything. |
| `android renew --lease FILE` | Extends a still-active lease to 120 seconds. Renew at least every 40 seconds while working. |
| `android cancel --lease FILE [--wait SECONDS]` | Cancels a waiting or booting request. For an active lease use `release`. |
| `android release --lease FILE [--wait SECONDS]` | Fences the endpoint and waits for cleanup, up to 120 seconds by default. A pending or unverified cleanup returns nonzero. |

The JSON status contains `id`, `generation`, `image`, `state`, `endpoint`,
`expires_in` and `cleanup_pending`. Only an active lease with a live
supervisor has an endpoint; `endpoint.adb_serial` and
`endpoint.adb_server_socket` describe the same owned device. The receipt
is never included in status. Keep it private and separate from evidence.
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

## Pool quick start

Copy `examples/android.json` to a private configuration file.
Set absolute paths to your installed SDK and Java home, an already installed
system image, and unused console/ADB ports. No SDK downloads are performed.
Each configured slot has capabilities and one image; add slots to configure
other images or parallel capacity. A slot reserves its console port, the
following ADB port, and transport ports at console+10000 (gRPC) and
console+20000 (HCI). All four use the existing shared physical-port guards.

From a checkout:

```sh
./scripts/resource-lease --root "$HOME/.local/state/resource-lease/demo" \
  init --config /absolute/path/to/pool.json
./scripts/resource-lease --root "$HOME/.local/state/resource-lease/demo" start
./scripts/resource-lease --root "$HOME/.local/state/resource-lease/demo" \
  acquire --owner worker-a --capability android-api-34 \
  --lease /absolute/private/path/worker-a.json
```

`acquire` waits in the compatible FIFO queue, renews its own waiting request,
and returns JSON only once the emulator is ready. The result includes `id`,
`state`, `generation`, `expires_in`, and `endpoint.adb_serial`.
The default wait limit is 300 seconds; `--wait` changes the client's waiting
timeout, not the resource lease. Timing out cancels that request and initiates
cleanup if boot already started. Inspect the receipt to observe cleanup.

After acquisition returns, the caller must renew:

```sh
./scripts/resource-lease --root "$HOME/.local/state/resource-lease/demo" \
  renew --owner worker-a --lease /absolute/private/path/worker-a.json
./scripts/resource-lease --root "$HOME/.local/state/resource-lease/demo" \
  release --owner worker-a --lease /absolute/private/path/worker-a.json
./scripts/resource-lease --root "$HOME/.local/state/resource-lease/demo" shutdown
```

The default lease is 120 seconds; renew at least every 40 seconds.
Neither status reads nor the service renew a client's lease. This timeout
detects a missing caller; it does not limit how long a renewing job may run.
Acquisition's wait loop
renews only while the acquiring client process is actually running.
Long work can continue indefinitely with valid renewals.

## Android acquisition readiness

An Android endpoint is published only after ADB is online, Android has booted,
Package Manager responds, and the primary emulated storage is mounted. The
adapter also writes, reads back and removes its own exclusive temporary probe.
A mounted label alone is not considered writable storage.
Older Android shells can resolve the primary directory without `readlink -f`
and inspect the mount table without creating shell temporary files.

For clean state, it waits for Android to initialize `Download` and performs
the probe there. It does not create that standard directory or sleep for a
fixed grace period. Persistent state is probed at the storage root: a deliberately
removed `Download` is not recreated and does not prevent acquisition.
Neither mode monitors `Download` after the lease has been issued.

These checks share the existing `boot_timeout` with transport and emulator
startup. A failure or cancellation follows normal owned-child cleanup; it
does not publish an endpoint or extend the boot deadline. Probe failures appear
in the bounded ADB diagnostic log. If Android reported that it had booted, a
timeout reports that readiness checks did not pass, with the last ADB result
when available. An interrupted or failed probe can leave its
uniquely named temporary file in preserved persistent state; the adapter never
deletes a pre-existing file to make readiness pass.

Use exact-serial ADB commands while holding the lease. Complete device work
before release. Losing the lease means stop using the endpoint immediately.
The tool does not run, stop, or inspect Gradle, IDE, or arbitrary caller jobs.

## Android launch defaults

The selected SDK must include executable `emulator`, `netsimd`, `adb` and
`avdmanager` tools. Each lease owns an emulator and one same-SDK netsimd direct
child. An explicit packet-streamer endpoint connects them without shared
daemon discovery. Even an image with no active netsim-backed capabilities
gets its own transport process; the adapter does not duplicate SDK feature
resolution.

SDK/image defaults select Bluetooth, UWB, NFC, Wi-Fi, graphics, cameras and
other hardware. The adapter no longer forces radio features or audio off.
It removes ambient `ANDROID_EMULATOR_FEATURES` and `NETSIM_*` overrides from
these two child environments so unrelated shell experiments cannot redirect
the default profile. Ordinary proxy/DNS environment remains inherited.
It does not change the image or existing AVD hardware configuration.

The default remains headless, with cold boot, no snapshot load/save, and no
boot animation. Metrics and external crash reporting are disabled for
noninteractive operation. Explicit memory configuration remains a requested
resource budget, not a hard limit: the SDK can increase undersized requests.
The normal audio backend may require host permissions; this tool does not
grant permissions or dismiss prompts.

The transport has explicit per-slot gRPC/HCI ports and instance, bounded
stderr logs, no CLI/web control UI or synthetic test beacons. The adapter's
transport startup and emulator readiness share the configured boot deadline.
SDK automatic shutdown is disabled: a lack of connected netsim devices must
not shorten a renewing lease. Either child exiting makes the resource unhealthy.
Ongoing boot health checks keep an empty stdin pipe open until the command exits
or its bounded stop/reap attempt finishes. This avoids premature stdin EOF on
older Android shells. Only these checks opt in; acquisition and `get-state`
retain their existing stdin behavior. Health still requires exit status zero
and boot output equal to `1` after stripping whitespace; status 255 is not success.
Every teardown attempts to stop both owned children before checking all four
ports. A child that ignores termination is killed through its owned live
handle; uncertain teardown quarantines the slot rather than granting another owner.

Android preferences stay in the private Android home. Transport temporary
state is generation-local, including in persistent mode. Real HOME remains
unchanged. Release removes only marked disposable state after child teardown;
persistent AVD data is preserved.

This launch policy changes default Wi-Fi transport and restores normal audio;
removing feature overrides does not imply every image supports every radio.
The [testing guide](testing.md#runtime-qualification) records the tested SDK,
image and actual lifecycle/storage coverage. Fake-SDK tests alone do not
establish Bluetooth/network functionality, audio playback, NFC/UWB operation
or real persistent-mode compatibility.
The earlier smoke result in `docs/testing.md` describes the previous launch
policy, not this candidate.

## Android device profiles

Android slots optionally accept `device_profile`, a stable ID from the
installed SDK, such as `tv_1080p` in `examples/android-tv.json`. The backend
passes it to `avdmanager create avd --device`. It does not infer the hardware
profile from the image or download SDK components. Without this option,
the SDK selects its default hardware profile.

An ID starts with an ASCII letter and contains at most 128 ASCII letters,
digits, underscores, dots or hyphens. An ID missing from the installed SDK
fails through normal AVD creation. An explicit ID is part of the persistent
profile: adding, changing or removing it rejects incompatible existing state
without editing or deleting that state. Omitting the option keeps the
previous manifest format and profile.

## Android state modes

Android slots accept `state_mode: "clean" | "persistent"`. Omitting
`state_mode` keeps the existing clean, disposable behavior. Clean mode rejects
`state_directory`; persistent mode requires an absolute `state_directory`
whose parent already exists and is owned by the current user. The state
directory itself must be a private, real directory, not a symlink.

Persistent mode creates one tool-owned AVD under that directory, outside
`generations/`. Its manifest records the canonical state identity, installed
image identity, memory profile, and initialization status. Reuse requires a
complete matching manifest and intact AVD metadata. A newly created AVD becomes
reusable only after a successful boot. If initialization fails, its partial
directory and manifest remain; later requests fail closed rather than adopting
or deleting them. Unknown directories, incompatible image or memory profiles,
and unexpected state-directory entries are likewise preserved and rejected.

Release and lease expiry stop both owned children but preserve persistent AVD
data. Persistent directories are not included in generation diagnostic pruning.
The physical guard includes the canonical state identity as well as all four
emulator/transport ports, so two pools cannot start the same AVD simultaneously even
when their configured ports differ. Sequential leases may use different ports.
A state directory inside any existing pool's `generations/` tree is rejected,
including parent symlinks and case aliases of the same physical directory.
Directly below a pool root, that name and its case variants are reserved even
before the first generation exists. Unrelated directories named `generations`
outside pools are not reserved. Rejection preserves existing data; it does not
relocate or repair a previously misplaced state directory.

Keep a persistent state directory dedicated to this tool and profile. Do not
point it at a developer AVD or open persistent-mode configuration with an
older binary. There is no automatic reset or recovery command for incomplete
or incompatible state.

### Explicit persistent-state maintenance

Persistent state is never reset by acquisition, release, expiry, or a failed
readiness check. Explicit maintenance is a separate service-owned operation.
Clean slots reject it; a new clean lease is already disposable.

Before enabling maintenance, update and restart every cooperating service that
uses the same persistent-state namespace. Mixed old and new callers are not
supported: older versions do not participate in the placement protocol.
This is separate from the explicit pool database migration below.

Persistent placement uses durable private sibling name reservations and a short
shared namespace lock. Reservations remain after archive, restore and retirement;
do not remove them to bypass a refusal. Existing state identities, manifests and
AVD paths are preserved. Alternate spellings of an already reserved physical
name, nested managed state, partial reservations, and names too long for a
reservation are rejected without moving existing data. The placement lock is
released before SDK commands and boot; it does not serialize whole leases.
Waiting for the placement lock is bounded to 30 seconds. Contention beyond
that limit fails the operation; inspect its original receipt and state before
retrying. It never bypasses the lock or clears an existing quarantine.

The service can reset an idle persistent slot, or reset a ready resource under
the caller's original lease receipt. An owned reset retains that lease and all
physical guards while stopping the old children and starting a replacement.
Other slots continue operating. Stop and drain device commands before requesting
a reset: the allocator does not fence arbitrary direct ADB users.

Reset withdraws the endpoint. A successful owned reset publishes a new resource
generation under the same lease ID and credential. A reused serial string does
not make an old connection valid. Re-read the lease and reinstall/authenticate
the application as needed; do not replay an interrupted command automatically.
The reset wait command renews its lease normally. If the caller disappears,
normal expiry still applies. If replacement startup fails with proven cleanup,
the lease remains `held_unavailable`, renewable and releasable, without an
endpoint. Uncertain teardown quarantines the slot instead.

Idle reset does not boot an emulator. It archives the old state and leaves
initialization to the next acquisition, so completion does not certify guest
readiness. The archive retains private application and account data. Keep it
out of diagnostics uploads. One backup is retained per physical state identity;
a second reset refuses to proceed until that exact backup is explicitly retired.
Backups are never automatically pruned.

Commands use a separate private `--operation` receipt. Retry with the same
receipt; a lost response is not permission to create another reset. Generation
fences ownership in the pool; state revision separately fences persistent-state
replacement across pools. Obtain the revision through guarded inspection:

```sh
resource-lease --root "$POOL" state inspect --slot "$SLOT" \
  --expect-generation "$GENERATION" --operation "$INSPECTION"
resource-lease --root "$POOL" reset --slot "$SLOT" \
  --expect-generation "$GENERATION" --expect-state-revision "$REVISION" \
  --operation "$RESET"
```

For a leased resource, substitute `--owner "$OWNER" --lease "$LEASE"` for
`--slot "$SLOT"` in inspection and reset. The original receipt is mandatory.
`operation inspect --operation "$RESET"` reads the original operation after a
timeout or restart; it does not restart an emulator or revive an expired lease.
Wait timeout or interruption may leave maintenance in progress.
An operation result preserves the physical-phase snapshot; it is not a live
state revision after replacement initialization or later use. Inspect state
again before submitting another revision-fenced operation.

`state restore` and `state retire` require an idle slot, expected generation
and state revision, explicit `--backup-id`, and their own operation receipt.
Restore requires the original active state path to be absent; it never overwrites
an initializing or complete replacement. Restore preserves the old lock state
too. Retirement deletes only the named verified backup and is irreversible.
Interrupted retirement cannot turn a partially deleted backup into a restorable
one. Unknown state, lineage, or crash evidence is preserved and blocks reuse;
there is no force-clear or automatic repair of incomplete AVD initialization.

After interruption of an **idle** reset, restore, or retirement, use
`operation recover --operation "$ORIGINAL_OPERATION" --wait 300` to request
reconciliation of that exact operation. It accepts no replacement target or
revision. The service verifies the original receipt, quarantined slot binding,
physical locks, typed maintenance markers, journal, and filesystem topology
before any continuation. A failed check retains quarantine and the original
binding. Partial bootstrap or superseded/ambiguous journal evidence remains
blocked; recovery is not guaranteed for every interruption.

This command cannot recover an owned-lease reset or adopt a lease crash marker.
It never starts an emulator, revives a lease, takes over a PID, or clears foreign
custody. Recovery attempts are fenced separately from the immutable original
operation receipt, so a stale worker cannot publish a later attempt's outcome.

### Database upgrade

Online maintenance uses database schema 2. Opening schema 1 does not implicitly
migrate it. Explicit `migrate` requires a normally stopped, fully settled pool
and exclusive service lock, and preserves a private pre-migration database
backup. Install a compatible executable for every caller before restarting.
Older schema-1 binaries reject the new database. After any schema-2 effects,
do not restore the old database over newer leases or try to revive old receipts.
Use a compatible version to roll forward.

## Commands and results

All commands take global `--root` before the subcommand.

- `init --config FILE`: initialize a new private pool; never overwrite state.
- `start`: start its detached service, or report an already healthy service.
- `serve`: run the same service in the foreground.
- `status`: observe service, slots and requests; no initialization or renewal.
- `acquire --owner KEY --capability NAME --lease FILE [--wait SECONDS]`.
- `inspect --owner KEY --lease FILE`: inspect one receipt without renewal.
- `renew --owner KEY --lease FILE`: renew a still-valid request or lease.
- `release --owner KEY --lease FILE [--wait SECONDS]`: fence further client
  operations, stop the owned emulator, then await cleanup.
- `cancel --owner KEY --lease FILE [--wait SECONDS]`: cancel waiting/starting
  work, or stop an active lease.
- `shutdown [--wait SECONDS]`: revoke requests, stop owned resources, and stop
  the service. This is an explicit administrative operation, not a caller lease.

Successful commands emit one JSON value on stdout and exit zero. Rejections
and failed cleanup exit nonzero with a bounded diagnostic on stderr.
`inspect`/`status` can successfully report failed or quarantined state; read
their fields. Administrative shutdown stops the service but does not clear
existing quarantines or historical crash markers.

`cleanup_pending=true` means a request is fenced but its resource is not yet
free. A wait timeout does not force release or grant the next caller a slot.
Repeated release does not affect a later owner. Old receipts are never renewed
after expiry, cancellation, service restart, or completion.

## Identity, retries and storage

`owner` is a caller label, not an OS authentication boundary.
The client persists a random secret, request UUID, service epoch and immutable
request parameters to an owner-private receipt before publishing the request.
The database stores only the secret's hash. Never print or share receipt files.
Secrets are not supplied through command arguments or emitted by ordinary status.

Retry the same acquisition with the same receipt file to recover a lost
response. Do not create a replacement receipt for an ambiguous request.
Changing its owner or capability is rejected. A receipt can first register only
within 60 seconds of creation and in its original service epoch. Recent
terminal records survive that window, so pruning cannot resurrect old work.
After terminal history is pruned, inspection reports not-found, not success
or authority to replay. A new intentional operation uses a new receipt file.

The private pool contains one SQLite authority, a service singleton lock,
bounded service logs, and disposable generation directories. Persistent AVD
state, when configured, lives separately from those generations. Slots have
`idle`, `starting`, `leased`, `stopping`, or `quarantined` states.
Only the service owns backend child handles. Clients mutate intent through
short SQLite transactions; there is no external coordinator or RPC dependency.

Default limits are 1024 stored requests, 16 slots, one live generation per slot,
and one hour of terminal request history. Pending requests and recent retry
tombstones can fill capacity; this rejects new admission but never prevents
existing release. Only a bounded number of completed generation diagnostics
are retained (at most 16, fewer for a small configured request limit).
Quarantined generations are retained. Each backend bounds its process logs.

Physical locks and crash interlocks live in the shared per-user directory
`~/.local/state/resource-lease/guards`, independently of pool roots.
`RESOURCE_LEASE_HOME` changes this shared namespace for an entire installation,
including tests; every cooperating pool must use the same value. Changing it
while resources exist defeats cross-pool exclusion and is unsupported.
Pool and slot labels do not change physical port keys. Persistent Android
state adds its canonical directory identity to the physical guard. This tool is
not compatible with other emulator managers on the same ports: reserve a
separate port range.

## Failure and recovery boundary

When renewal stops, the healthy service revokes the lease, stops only its own
emulator and transport using their live child handles, and verifies teardown. A compatible
waiting caller gets a new disposable AVD in clean mode or the retained AVD in
persistent mode. A cancellation during boot cannot publish a late endpoint.
An ordinary start failure is reported only after cleanup; uncertain cleanup
quarantines that slot.

The Android backend creates AVD state with the installed SDK. Clean mode keeps
that data in its disposable generation; persistent mode creates a private,
manifest-owned AVD outside the generation tree. It does not copy live disk
images, adopt existing AVDs, reset developer devices, kill adb-server, or
signal a PID restored from a file. Successful clean teardown removes only its
explicitly disposable AVD data. SDK helper controls are part of this adapter's
qualified launch profile.

**Service crash is different from client loss.** On service restart, previous
active custody is quarantined; a durable marker prevents another pool from
claiming the same physical ports. A free port or elapsed time does not erase
that marker. This version deliberately has no force-clear or automatic orphan
adoption command. Inspect and arrange explicit operator recovery; do not edit
the database, delete locks, change guard namespaces, or move to another pool
to bypass unresolved custody.

This is cooperative ownership for trusted same-user tooling, not an OS sandbox.
Lease credentials fence calls through this CLI; they cannot prevent an old
arbitrary process from running direct ADB against a reused serial. Callers and
future wrappers must obey lease loss. This version makes no claim that it
contains arbitrary build children or validates their results.

## Standalone packaging and verification

```sh
./scripts/build-resource-lease-package --output /absolute/new/path/resource-lease.pyz
python3 /absolute/new/path/resource-lease.pyz --help
```

The zipapp includes only the standalone core and Android backend. Run it from
outside the checkout; no orchestration tool or third-party Python packages are
required. Package construction does not install anything or start a resource.
Existing output files are not replaced.

Focused source checks:

```sh
python3 -m unittest discover -s tests -p 'test_resource_lease_*.py'
```

Fake-SDK tests prove scheduling and process failure paths, not real device
qualification. Real qualification must separately exercise boot, explicit
lease renewal, release, compatible waiting, fresh successor state, owner-loss
recovery, and final process/port cleanup. Report only the SDK/OS combinations
actually tested. A consumer's application tests remain its own responsibility.

The [testing guide](testing.md#runtime-qualification) records the qualified SDK
and host combination, with a procedure for repeating the real lifecycle check.

## Integrating a job runner

Choose a shared guard directory and non-conflicting ports. The runner needs to
renew leases, stop device work when a lease is lost, and leave unresolved
service-crash quarantine for an operator. Installing the CLI does not set up
these behaviors for a consumer.
