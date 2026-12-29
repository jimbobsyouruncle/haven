# ADR-0011 — Per-persona encryption at rest and crypto-erase

**Status:** The mechanism and key custody are owner decisions recorded on
[issue #389](https://github.com/jimbobsyouruncle/haven/issues/389) on
2026-12-18: **fscrypt**, keys managed entirely by Haven, automatic unlock at
boot, and per-persona keys **wrapped with the Raspberry Pi 5 OTP device key**.
Backup and restore follow the issue's scope 5, also decided on 2026-12-18. The
rest of this ADR is the design for those decisions. On 2026-12-18 the owner
also approved the boot start of persona apps, the fail-closed host switch and
the residual risks (see [owner decisions](#owner-decisions-2026-12-18)). On
2026-12-21 the owner made encryption mandatory for every new persona (#504, see
[Provisioning](#provisioning)). **Implemented and deployed on Jarvis; the owner host
steps were done on 2026-12-21.** See [Implementation status](#implementation-status-2026-12-22-556)
for the evidence and for what is unproven. *History: until 2026-12-22 this line
read "Nothing here is implemented, deployed or runtime-verified."*
**Related:** [HAVEN-SEC-015](../DECISIONS.md),
[ADR-0008](0008-persona-runtime-isolation.md),
[ADR-0009](0009-web-admin-console.md),
[#388](https://github.com/jimbobsyouruncle/haven/issues/388) (persona delete),
HAVEN-DATA-007 (crypto-erasure target in the [architecture](../ARCHITECTURE.md)).

## Context

Each persona keeps its state in `$HAVEN_DATA_DIR/<persona>_data`, a `root:root`
`0700` directory with one `<uid>:<gid>` `0700` child per app (`persona`,
`projects`, `files`, …), created by `scripts/provision-persona.sh`. Persona
apps bind-mount those children (`persona-apps/*/compose.yml`). The files are
plaintext on the Pi's SD card or SSD.

#388 adds persona deletion with a "secure delete" mode of `shred` plus
`fstrim`. On flash that is not a guarantee: wear levelling writes the overwrite
to different cells and leaves the old ones until the controller reuses them.
The reliable way to make deleted data unreadable on flash is crypto-erase:
encrypt each persona with its own key and destroy the key on delete.

Jarvis is a Raspberry Pi 5. Its Cortex-A76 cores have the ARMv8 crypto
extensions, so AES costs little CPU there.

## Options compared

| | fscrypt (chosen) | gocryptfs per persona | LUKS loop file per persona |
| --- | --- | --- | --- |
| Layer | ext4 native, per directory | FUSE overlay on any filesystem | Block device in a file |
| Needs | `encrypt` feature on the data ext4 | FUSE in the host, one mount per persona | `dm-crypt`, loop device, a filesystem per persona |
| Pi 5 cost | Kernel AES with ARMv8 CE, no context switches | FUSE round trips on every I/O, highest CPU | Kernel AES, plus a second filesystem and journal |
| Size | Grows with the data | Grows with the data | Fixed size, must be grown by hand |
| Moving parts | Keys in the filesystem keyring, no mounts | A daemon per persona that must outlive every container | Loop device, `cryptsetup open`, mount per persona |
| Bind mounts | Unchanged: same paths, plaintext while the key is present | Containers must bind the FUSE mount, not the backing dir | Containers must bind the mounted filesystem |
| Hides | File contents and names | Contents, names, optionally sizes | Everything inside the volume |
| Crypto-erase | Remove key from kernel and destroy the stored key | Destroy the config/master key | Destroy the LUKS header and key |

fscrypt fits Haven's model best: one key per directory maps to one key per
persona, no new mounts or daemons, and the existing provisioner checks
(`require_unmounted`, `0:0:700`) still hold. Its main weakness, visible
metadata, is listed under [limits](#what-this-does-not-protect).

## Decision

### Filesystem and tools

- The filesystem that holds `$HAVEN_DATA_DIR` must be ext4 with the `encrypt`
  feature. Enabling it (`tune2fs -O encrypt`) is a one-time owner host step,
  confirmed in the [pre-implementation gate](#pre-implementation-gate).
- Policies are fscrypt **v2** with AES-256-XTS for contents and AES-256-CTS for
  names, padding 32. v1 policies are not used.
- Haven manages raw keys itself. `scripts/persona-keys.py` calls the kernel's
  fscrypt ioctls directly: `FS_IOC_ADD_ENCRYPTION_KEY`,
  `FS_IOC_REMOVE_ENCRYPTION_KEY_ALL_USERS`, `FS_IOC_GET_ENCRYPTION_KEY_STATUS`,
  `FS_IOC_SET_ENCRYPTION_POLICY` and `FS_IOC_GET_ENCRYPTION_POLICY_EX`. No
  fscrypt userspace tool is installed or used. Haven does not use the
  `fscrypt` tool's PAM, login protectors or `/.fscrypt` metadata directory.
  *Amended 2026-12-18 (owner decision on PR #403):* the design first named
  `fscryptctl` as a Debian package, but neither Debian nor Ubuntu packages it.

### Keys and key store

- Each persona gets one random 64-byte fscrypt master key, generated from the
  kernel CSPRNG when its directory is first encrypted.
- **Device key.** The key-encryption key is derived with HKDF-SHA256 from the
  Pi 5's 256-bit OTP private key, read with `rpi-otp-private-key`, with the
  fixed info string `haven persona key wrap v1`. Programming the OTP key is a
  **one-time, irreversible hardware write**. It is an owner host step, never run
  by a script, the deploy path or the admin agent. An all-zero or unreadable OTP
  key means "not programmed", and every encryption operation refuses to run.
- **Wrapping.** Each persona key is stored only in wrapped form: AES-256-GCM
  under the derived key with a fresh 96-bit nonce. The associated data binds
  the format version, the persona name and the fscrypt key identifier, so a
  wrapped file cannot be swapped onto another persona. The implementation uses
  the Debian `python3-cryptography` package, not hand-written crypto.
- **Store.** `/etc/haven/persona-keys/`, `root:root` `0700`, one
  `<persona>.key` file per persona, `root:root` `0600`, written with the same
  stage, `sync` and rename pattern as the reservation ledger. It lies outside
  `$HAVEN_DATA_DIR`, every persona and container mount, and the backup set
  (`backup/backup.sh` never reads this key store. It does read two other things
  under `/etc/haven`: the persona declarations, `personas/*.env`, and the stack
  settings file; nothing in `persona-keys/` is read, listed or staged). No
  container, including `haven-admin`, mounts it.
- **Handling.** Unwrapped keys exist only in the memory of the root key tool.
  They pass straight to the kernel in the `FS_IOC_ADD_ENCRYPTION_KEY` argument
  buffer, which is zeroed after the call, and never appear in a file, pipe,
  argument vector, environment variable, log line or audit record. Logs
  may record the persona name and the non-secret fscrypt key identifier.
- Keys are added to the filesystem keyring (`FS_IOC_ADD_ENCRYPTION_KEY`), not a
  user or session keyring. Every process sees the plaintext while the key is
  present, so ordinary ownership and modes still separate personas exactly as
  [ADR-0008](0008-persona-runtime-isolation.md) requires today. Encryption adds
  no isolation between running personas.

### Provisioning

- **Host precondition.** *Amended 2026-12-21 (owner request on
  [#504](https://github.com/jimbobsyouruncle/haven/issues/504)): encryption is
  mandatory for every new persona.* The root-owned marker
  `/etc/haven/persona-encryption` is no longer an opt-in switch. It is a
  precondition for creating a persona, created by the owner after the host
  steps. Without it, `provision-persona.sh` refuses to create a persona whose
  `<persona>_data` does not exist yet, before it creates anything (no account,
  reservation, directory, key or network change), and the console's Create page
  and `create_persona` operation refuse too. No flag, environment variable or
  console option creates a plaintext persona. The one exception is the
  existing test-fixture relocation (`HAVEN_PERSONA_ENCRYPTION_TEST=1`), which
  exists only for tests on filesystems without ext4 encryption and is ignored
  otherwise. Existing personas, plaintext or encrypted, are unchanged:
  `--check`, reconcile and boot start still work. **Rehydrate is not create:**
  restoring a plaintext archive still brings back its data (refusing would
  strand old archives); the persona then shows as unencrypted with the
  Encrypt action. Doctor warns while the marker is missing.
- With the marker present, `provision-persona.sh` creates every **new**
  `<persona>_data` as an empty `root:root` `0700` directory, generates and wraps
  the key, writes the key file, adds the key, sets the v2 policy on the empty
  directory, reads it back with `FS_IOC_GET_ENCRYPTION_POLICY_EX`, and only then creates the
  app children. Every child inherits the policy. If any step fails, the
  directory is removed and provisioning fails. It never falls back to plaintext
  while the marker is present.
- App containers keep the same paths and mounts. Nothing in
  `persona-apps/*/compose.yml` changes.
- `--check`, `persona-hermes.sh` and `persona-reconcile.sh` refuse to start an
  encrypted persona whose key is not present (`FS_IOC_GET_ENCRYPTION_KEY_STATUS`
  is not `PRESENT`). A container on a locked directory would see encoded names and get
  `ENOKEY` on writes. Refusing is safer than starting it.

### Unlock at boot and app start

- A new oneshot unit, `haven-persona-keys.service`, runs at boot after local
  filesystems are mounted and before any persona start. For each persona with a
  key file it unwraps the key, adds it and checks `key_status`. A persona whose
  key cannot be unwrapped stays locked. The unit fails visibly and the other
  personas still unlock. There is no owner input and no retry loop.
- The acceptance criterion "apps work after a reboot with no owner action"
  needs persona apps to start at boot, which they do not do today (Compose
  `restart: "no"`, started by deploy or the operator). This ADR proposes a
  second oneshot, `haven-persona-start.service`, ordered after
  `haven-persona-keys.service` and `haven-firewall.service`. It runs the
  existing `scripts/persona-reconcile.sh`, which applies and verifies each
  persona's firewall before starting its containers. Compose restart policies
  stay `"no"`, so a Docker restart still cannot race the firewall. The owner
  approved this on 2026-12-18 (see [owner decisions](#owner-decisions-2026-12-18)).

### Migration of an existing persona

Opt-in, one persona at a time, by an owner-run command:

1. Stop the persona's apps (`persona-hermes.sh down`).
2. Provision an encrypted staging directory `<persona>_data.encrypting` beside
   it, with its own new key.
3. Copy with owners, modes and timestamps kept, without following symlinks or
   crossing mount points, then compare the trees.
4. Rename the old directory aside and the staging directory into place. Both
   are on the same filesystem, and renaming an encrypted directory into an
   unencrypted parent is allowed.
5. Run `--check` and reconcile. Leave the old plaintext directory in place
   (renamed `<persona>_data.plaintext`) and print the owner command to remove
   it. The command never deletes data; secure delete of plaintext is #388/#410.

`scripts/persona-encrypt.sh PERSONA` implements this (step 3, issue #417). It
refuses without the host marker, takes the persona apply lock, and on a failed
run removes only its own staging directory and key; a rerun resumes.

Data written in plaintext before the migration may still survive in flash
cells. Migration protects everything written afterwards. It cannot crypto-erase
the plaintext history. Doctor and the command output say so.

### Console-run steps (owner decision 2026-12-20, #490)

The migration and the host marker may also be run from the admin console
([ADR-0009](0009-web-admin-console.md#persona-encryption-from-the-console)), in
addition to the owner-run commands above: `enable_persona_encryption` creates
the marker, `encrypt_persona` runs `persona-encrypt.sh PERSONA`, and
`remove_persona_plaintext` runs `persona-encrypt.sh PERSONA --remove-plaintext`,
which deletes only the persona's `<persona>_data.plaintext` after the persona is
encrypted and `--check` passes. The console never removes the marker.
`tune2fs -O encrypt` and programming the OTP key **stay owner-only host steps,
never run by the agent**: the console shows their state and the written
instructions only. Password re-entry is not required for these operations
(#492).

### Delete (#388)

#388's delete applies only to a disabled persona, so its containers are already
stopped. For an encrypted persona, delete and secure delete both crypto-erase:

1. Remove the key for all users (`FS_IOC_REMOVE_ENCRYPTION_KEY_ALL_USERS`). If
   the kernel reports files still busy, or the status is not `ABSENT`
   afterwards, stop and report. Do not continue.
2. Delete the key file and `sync` the store.
3. Remove the ciphertext tree, then run `fstrim`.

An unencrypted persona keeps #388's `shred` plus `fstrim` fallback with its
caveat. **Archive** keeps the key: the key file moves with the archive under a
matching name, and purging the archive later uses the steps above.
`persona-archive.sh` (#402) moves it to
`persona-keys/archived/<persona>-<UTC timestamp>.key` in the key store. The
boot unlock skips that directory, so an archive stays locked after a reboot
until the owner restores it. Removing a
persona from backups stays #388's separate "Also remove from backups" option.
There is no key escrow, so there is no other key copy to remove.

### Backup and restore

- restic backs up the **unlocked plaintext view** of each persona, as the
  persona capture in `backup/backup.sh` does today. restic's repository
  encryption protects the snapshot. Snapshots contain no fscrypt key material.
- If an encrypted persona's key is not present at backup time, its capture is
  marked incomplete. The backup never copies encoded names or ciphertext.
- Restore onto any Pi provisions the persona afresh there, with a new key
  wrapped by that Pi's OTP key, then copies the snapshot's plaintext into the
  new encrypted directory with the existing persona restore steps in
  `backup/README.md`. No key escrow is needed. Crypto-erase therefore covers
  this Pi's storage, not R2 snapshots.
- This is how Haven meets [ADR-0008](0008-persona-runtime-isolation.md)'s rule
  that backups and restores preserve applicable encryption keys. The persona's
  encryption is preserved by a fresh key on the destination. The key itself is
  deliberately not carried, because a backed-up key would survive the crypto-erase
  on delete.

### Doctor

For each declared persona, doctor reports `encrypted` or `unencrypted`, and for
an encrypted one whether its key is present. A locked persona, a key file
without a policy, or a policy without a key file is a failure. A missing or
all-zero OTP key while the marker is present is a failure. Doctor stays a
diagnostic, not security assurance.

## What this protects

- **Deleted persona on stolen or discarded storage.** The kernel key is gone
  and the key file is deleted. Any key-file bytes left in flash are wrapped and
  useless without the OTP key in that Pi's board.
- **Live personas on stolen storage alone.** An SD card or SSD removed from
  Jarvis cannot be decrypted without that Pi's OTP key.

## What this does not protect

- **A running or compromised host.** Root can read the OTP key and every
  persona's plaintext while the keys are present. Each persona's own UID can
  read its own plaintext.
- **The whole device.** Someone with the Pi board and its storage can boot it,
  and every live persona unlocks. For a deleted persona, if lab-level flash
  recovery finds the old wrapped key-file bytes, the OTP key unwraps them and
  the data can be decrypted. The OTP key is write-once, so it cannot be rotated
  to close this. Without hardware key storage that can be erased, Haven cannot
  close this gap.
- **Metadata.** fscrypt hides contents and names, not file sizes (rounded),
  counts, timestamps, modes, ownership or directory shape.
- **Data outside `<persona>_data`.** Container writable layers and Docker
  container logs under `/var/lib/docker`, Caddy and Haven logs, swap on flash
  and core dumps are not encrypted. Persona apps should keep state in their
  mounted directories, and swap must be zram or off (checked in the gate).
  Hardening of these paths is tracked in
  [#398](https://github.com/jimbobsyouruncle/haven/issues/398).
- **Plaintext written before migration** (see above) and **R2 backups**, which
  keep a deleted persona until #388's backup removal or retention expiry.

## Lost keys

- A lost or corrupt key file, or a replaced or failed Pi board, makes the
  affected personas' on-disk data permanently unreadable. Recovery is a restore
  from restic onto fresh keys, which loses changes made since the last backup.
- Doctor's backup-coverage check therefore matters more once personas are
  encrypted. The persona capture must be `complete` for recovery to work.

## Pre-implementation gate

Before any code PR, the owner confirms on Jarvis with read-only commands, and
records sanitized results on #389:

1. The filesystem holding `$HAVEN_DATA_DIR` is ext4 (`findmnt -no FSTYPE`) and
   whether `encrypt` is already in its features (`dumpe2fs -h`).
2. The running kernel supports fscrypt v2 on that filesystem, including its
   block size against the Pi 5 kernel's page size.
3. `rpi-otp-private-key` is available and reports whether a key is programmed,
   without printing the key.
4. Swap is zram or disabled.

Enabling `encrypt` and programming the OTP key are separate owner host steps
that need their own approval. They are not part of this ADR or of any PR. The
implementation PRs then prove, on a scratch ext4 image in CI or a scratch Pi:
the provisioning, unlock and refusal behaviour; that persona bind mounts see
plaintext after unlock; ciphertext without the key; crypto-erase after delete;
a backup fixture with readable files and no key material; and a restore under a
different device key.

## Implementation sequence

Each step is its own PR, after this ADR merges:

1. Key tooling, provisioning behind the host marker, `--check` and start
   refusal, doctor reporting, and the boot units, with offline fixtures.
2. Backup's locked-persona refusal and the restore steps for encrypted personas.
3. Opt-in migration command.
4. Crypto-erase in #388's delete operation.

### Step 1 status

Gate results on Jarvis (owner, 2026-12-18): the data filesystem is ext4 with
`encrypt` off, the kernel supports ext4 encryption, the block size is 4096 with
a 16384 page size, the OTP key is not programmed, and swap is zram.

The first code PR adds the lane D part of step 1:

- `scripts/persona-keys.py`: `create`, `status`, `unlock` and `discard`, with
  keys wrapped as described above and reaching the kernel only through the
  fscrypt ioctls.
- `provision-persona.sh`: encrypts every new persona while the host marker
  exists, and refuses `--check`, provisioning and therefore every start when an
  encrypted persona is locked or its key file and policy disagree.
- Offline wrapping tests, ioctl numbers and struct layouts checked against the
  build host's `<linux/fscrypt.h>`, and a root fixture on a scratch ext4 image
  in CI that reads the kernel back with independent raw ioctls.
- The key store and host marker paths are fixed. The fixtures can relocate
  them with `HAVEN_PERSONA_KEYS` and `HAVEN_PERSONA_ENCRYPTION` only while
  `HAVEN_PERSONA_ENCRYPTION_TEST=1` is set, and tests prove both are ignored
  otherwise.

The lane A part of step 1 (issue #415) adds:

- `haven-persona-keys.service`, which runs `scripts/persona-unlock-boot.sh`
  (it resolves the data directory like the provisioner and refuses an unsafe
  one, then runs `persona-keys.py unlock`), and `haven-persona-start.service`,
  which runs `persona-reconcile.sh`. `install.sh` installs and enables both on
  every deploy (enable only, never start). The start unit wants the key unit
  but does not require it, so one persona with a bad key does not block the
  others, and it requires the firewall and Docker units. It also carries
  `ConditionPathExists=/etc/haven/persona-encryption`, so a host without the
  marker keeps today's behaviour (apps start on deploy only). Dropping that
  condition to start persona apps at every boot is a separate owner decision.
- `install.sh` stops with a clear message when the marker or the key store
  exists and `python3-cryptography` is not importable. Hosts without the
  marker and key store are unchanged.
- `persona-keys.py device`, which prints only `programmed` or fails, and the
  doctor reporting: per declared persona `encrypted` or `unencrypted`, a
  failure for a locked persona, a disagreeing key file and policy, a missing
  or all-zero device key, a malformed marker, or a boot unit that is not
  enabled while the marker exists. Without the marker it is information only.

Issue #489 changes that: the deploy path now installs `python3-cryptography`
(and `rpi-eeprom`, which provides `rpi-otp-private-key`, on a Pi 5 that lacks
it) with `apt-get install -y --no-install-recommends`, as root and never with
sudo. A failed install only warns while no marker or key store exists, so the
operator step for the package is gone. Install output and doctor list the host
steps that remain, in order. `tune2fs -O encrypt`, programming the OTP key and
creating the marker are still never run by a script, the deploy path or the
admin agent.

Create the host marker only after the package, both units and a clean doctor
run are in place. CI proves the behaviour on amd64 with equal block and page
sizes. The Pi's 4096-byte blocks on 16384-byte pages need a check on a scratch
Pi before the marker is created.

## Owner decisions (2026-12-18)

These points change existing behaviour or accept risk. The owner decided each
one explicitly on 2026-12-18, during the pre-PR security review for #389:

1. **Boot start of persona apps: approved.** `haven-persona-start.service`
   runs `persona-reconcile.sh` after the key and firewall units. This replaces
   "persona apps stay stopped after a host restart", which the issue's reboot
   acceptance requires.
2. **Fail-closed host switch: approved.** Once `/etc/haven/persona-encryption`
   exists, new personas are always encrypted. Provisioning fails rather than
   creating plaintext.
   *Amended 2026-12-21 (#504, owner request): the refusal also applies when the
   marker is missing. Encryption is mandatory for every new persona.*
3. **Residual risks: accepted as written** under
   [limits](#what-this-does-not-protect), including the whole-device case for
   deleted personas and the unencrypted Docker layers, logs, swap and core
   dumps. Hardening is tracked in
   [#398](https://github.com/jimbobsyouruncle/haven/issues/398) (P3). Revisit
   the risk if Jarvis gains erasable hardware key storage, or if a persona's
   data needs protection against physical theft of the whole device.

## Rollback

Until the host marker exists, nothing changes. After that, an encrypted
persona can be returned to plaintext only by the reverse of the migration copy
while it is unlocked. Removing the units or tooling without doing so leaves
encrypted personas locked after the next reboot. Rollback of the code therefore
requires first copying each encrypted persona back to plaintext, or a restore
from backup.

## Amendment 2026-12-21 — ownership under `userns-remap` (#531)

The owner chose Docker `userns-remap` ([ADR-0013](0013-rootless-container-runtime.md),
option B) and accepted one daemon-wide mapped range. The text above is kept as
written. ADR-0013 is implemented and Jarvis was cut over on 2026-12-22 (#534), so
it reads as follows there. *History: this paragraph first said "not yet; nothing
here is verified".* On a host that is still rootful it applies unchanged.

- **Layout.** `<persona>_data` stays `root:root` `0700` and the `0:0:700`
  checks, key store, archives and ledger are unchanged. The per-app children
  that this ADR describes as `<uid>:<gid>` `0700` become `<base+uid>:<base+gid>`
  `0700`, that is, owned by the mapped UID/GID, where `<base>` is the start of
  the daemon's subordinate range. The reserved persona UID/GID is the container
  ID.
- **Keys and crypto-erase are unchanged.** fscrypt policy, key custody, boot
  unlock and removal of the key are root-only host operations and do not depend
  on file owners. Re-ownership runs only while the persona is stopped and its
  key is loaded, because names are ciphertext while locked.
- **Restore.** A restore creates fresh keys as before. Restoring snapshots taken
  before the migration needs a mapping step (and the inverse after rollback),
  and the restore rehearsal (ADR-0013 R9) is required before cutover. Snapshots
  are not rewritten.
- **Accepted cost** (decision of 2026-12-21): slightly less isolation between
  personas than separate host user IDs, as recorded in ADR-0008's amendment.

## Implementation status (2026-12-22, #556)

Facts only; no decision above changes. The sections above are the design as
written; the evidence is on [#389](https://github.com/jimbobsyouruncle/haven/issues/389)
and [#504](https://github.com/jimbobsyouruncle/haven/issues/504).

| Stage | What is true |
| --- | --- |
| Implemented (source, merged) | Key tool and encrypted provisioning (PR #403), boot unlock and start units with doctor reporting (#415), backup refusal for locked personas and encrypted restore (#416), opt-in migration (#417), crypto-erase on delete (#418, #410, #505), host steps and the Encryption page of the console (#489, #490, PR #494), hardening of plaintext leaks (#398, PR #495), and mandatory encryption for new personas (#504, PR #512). The backup capture fix is #509 (PR #510). |
| Deployed | On Jarvis, with the owner host steps done on 2026-12-21: `tune2fs -O encrypt` online then reboot (route B), the Pi 5 OTP device key programmed (irreversible, done once), and the marker `/etc/haven/persona-encryption` created from the console. All existing personas were migrated to encrypted and their plaintext copies removed. |
| Verified | The owner ran the real-kernel fscrypt fixtures on Jarvis's Pi 5 kernel on 2026-12-21 (16384-byte pages, 4096-byte blocks; provisioning, unlock and lock, ciphertext without the key, migration and resume, crypto-erase, busy refusal) and they passed. A new persona created with the marker present was encrypted and unlocked at boot after a reboot (2026-12-21). Backups are complete again: the 2026-12-21 13:25 UTC run logged `persona_capture status=complete skipped=none` and `backup_success`. Under `userns-remap` (cutover 2026-12-22, #534) `doctor.sh` reported 99 passed, 0 warnings, 0 failures with "Persona assistant is encrypted and its key is present" and "Swap is zram only", and the assistant persona's Hermes started after the reboot. #504 closed 2026-12-21 after the owner's check of persona creation. |
| Unproven | The owner accepted CI evidence instead of hardware runs for: an encrypted persona captured by backup, a locked persona making the backup incomplete, and restoring a snapshot under a different OTP key (#389, 2026-12-21). A restore under a different device key has not been run on hardware. A full recovery of a host (new Pi, restored encrypted personas) has not been run. Plaintext written before a persona was migrated may survive in flash (wear levelling); only the key protects data written after. The read-only root and tmpfs for `files` and `hermes` is left to #450. |

## Amendment 2026-12-22 — encrypted backup staging (#561)

Owner request of 2026-12-22: "create a new encrypted location for the backup to
write to which can be securely crypto deleted after the backup completes unless
there is a better solution." The text above is kept as written. This amendment
changes only where the backup capture puts the plaintext view of an unlocked
persona. *Status: decided on the owner's request; implemented by #561 and not
deployed or verified until the owner's check on Jarvis.*

**Problem.** "restic backs up the unlocked plaintext view" above meant the
nightly capture copied every unlocked persona as plaintext to
`/var/lib/haven-backup/.backup-staging`, which was not encrypted, was removed
with a plain delete, and was left on disk if the upload failed. On flash that
plaintext can outlive the persona, which defeats the crypto-erase above.

**Decision.**

- **Staging is an fscrypt v2 directory with a new key for every run.** The
  policy is the one used for personas. A root step creates the empty directory,
  generates 64 random bytes, adds them to the kernel keyring, sets the policy,
  verifies it, and hands the directory to `haven-backup` (mode 0700).
- **The staging key is never stored.** It is not written to a file, wrapped,
  logged, passed in an argument or the environment, or derived from the OTP key.
  It exists only in the memory of the creating process, which zeroes its buffer,
  and then in kernel memory. A reboot therefore makes any leftover staging
  unreadable. Only the key's public identifier is recorded, in the root-owned
  `/run/haven-backup-control` (tmpfs).
- **Destruction removes only the recorded key.** A root unit removes that key for
  all users, deletes the tree through directory file descriptors (no symlink
  followed, no mount crossed, because `/var/lib/haven-backup` is writable by
  `haven-backup`), repeats the removal if files were busy, and confirms the key is
  absent. It never takes a key identifier from the directory.
- **When it runs.** After the upload succeeds, after the upload finally fails (not
  between the upload unit's own retries), and after a failed capture. It does
  nothing while a capture or upload is active, so it never acts on a newer run. The
  next capture also clears any leftover first, and refuses to start while an upload
  is active.
- **Fail closed.** The capture copies an encrypted persona only when staging
  is encrypted with the recorded key present. Otherwise that persona is skipped
  with a fixed reason code, the run is marked incomplete, and everything else is
  still backed up. An upload refuses a staging directory whose key is absent.
- **Restore.** A full restore no longer downloads persona trees into the
  unencrypted restore scratch directory. Restoring one persona uses scratch space
  inside that persona's own encrypted directory.
- **Privilege.** One new root unit, `haven-backup-cleanup.service`, holds
  `CAP_SYS_ADMIN` (key removal for all users), `CAP_DAC_OVERRIDE` and
  `CAP_DAC_READ_SEARCH` (delete a tree owned by `haven-backup`), no network and no
  credentials. The capture and upload units gain no capability or credential.

**Alternatives rejected.** tmpfs (the staged copy can exceed the Pi's spare
memory); streaming straight to restic (breaks the capture and upload privilege
split and keeps apps paused for the whole upload); a dm-crypt loop file (fixed
size and new tooling, where Haven already has the fscrypt code).

**Still true.** While the key is present, root and `haven-backup` read the
staged plaintext, as before. Staging must be on an ext4 filesystem with `encrypt`
enabled, as `/var/lib/haven` is on Jarvis; without it persona capture is skipped.
Metadata is not hidden (see above). **Plaintext from backups made before this
change may survive in flash** (wear levelling) in the old unencrypted staging
location, and only the key protects data written after it. R2 snapshots are
unchanged and keep a deleted persona until backup removal or retention expiry.

## Amendment 2026-12-29 — encrypted validation scratch (#667)

Owner request of 2026-12-29: "make all backup checks or test recoveries write
only to an encrypted location that can be crypto erased after the test
completes", extended the same day to the restic caches and to every other backup
validation routine. The text above is kept as written. *Status: decided on the
owner's request; implemented by #667 and not deployed or verified until the
owner's check on Jarvis.*

**Problem.** The weekly restore test wrote the restored databases, uploads and
`env/stack.env` (API keys) as plaintext to `.restore-test-*` and removed them
with a plain delete. The integrity check left a restic cache folder behind when
it was interrupted. Both wrote to the persistent restic cache, whose files are
encrypted with the repository password and so cannot be crypto-erased alone.

**Decision.**

- **One scratch directory**, `/var/lib/haven-backup/.validation`, under the same
  rules as staging: a new random key for every run, held only in kernel memory,
  its public identifier in its own root-owned record in
  `/run/haven-backup-control`. The key tool accepts only the two known directory
  names. Each record names its kind, so destroying one can never remove the
  other's key.
- **Everything a validation run writes goes inside it:** restored files, the
  restic cache, `TMPDIR` and `SQLITE_TMPDIR`. The only other writes are the
  result file, the lock and the log. The capture's `quick_check` puts SQLite's
  temporary files inside staging.
- **Root prepares and destroys; the routines stay unprivileged.** The restore
  test and integrity check units run the fixed helper before and after the
  routine, which keeps running as `haven-backup` with no capability. A run by
  hand (`restore.sh --test`, `backup.sh --check`) needs root, and the scratch
  directory then belongs to root alone. One validation run uses it at a time.
- **Fail closed.** Without an encrypted scratch directory with its recorded key
  present, a restore test writes nothing and fails
  (`reason=scratch_not_encrypted`). The integrity check still runs, with
  `--no-cache` and no scratch files, because skipping it would hide a damaged
  backup. There is no plaintext or persistent-cache fallback on any host or in
  user mode.
- **"Erased" means the key was confirmed absent.** A failed or unknown clean-up
  is never reported as erased. `--keep` leaves the encrypted copy until
  `--clean-scratch`, the next validation run or a reboot.
- **Persistent caches** are used only by backup, upload and backup-removal runs.
  The check and restore test units no longer get one.

**Privilege.** No new unit, capability, mount, network path or credential. The
two validation units gain a root `ExecStartPre=+` and `ExecStopPost=+` step
running one fixed script with a fixed argument, as the capture unit already does
for staging.

**Still true.** While the key is present, root and `haven-backup` read the
restored plaintext. A host whose `/var/lib/haven-backup` is not on ext4 with
`encrypt` can check its repository but cannot run a test restore. A real
recovery (`restore.sh` without `--test`) is unchanged and needs no encryption.
**Plaintext from earlier test restores may survive in flash**; this change stops
new copies and cannot erase old ones.
