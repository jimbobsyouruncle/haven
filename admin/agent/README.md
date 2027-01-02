# haven-admin-agent

The web console's only privileged path, as decided in
[ADR-0009](../../docs/haven/adr/0009-web-admin-console.md). Issue
[#347](https://github.com/jimbobsyouruncle/haven/issues/347) adds it. Nothing
here is deployed or verified on a host yet.

| File | Purpose |
| --- | --- |
| `haven_admin_agent.py` | Root service on a Unix socket. Python standard library only. |
| `haven-admin` | CLI client for the same socket. Run it with `sudo`. |
| `haven-admin-agent.service` | systemd unit template. `@HAVEN_APP_DIR@` is the trusted checkout. |
| `test_haven_admin_agent.py` | Offline tests: real socket, fake persona scripts, no root or Docker. |

## Boundary

- Socket `${HAVEN_DATA_DIR}/admin-agent/agent.sock`. The installer owns the
  directory (`root:<admin GID>`, `0750`). The agent refuses to start if the
  directory allows group write or other access. The socket is `0660` with the
  admin GID, or `0600` when no admin GID is configured.
- `SO_PEERCRED` allows only UID 0 (interface `cli`) and `HAVEN_ADMIN_UID`
  (interface `web`). Without `HAVEN_ADMIN_UID` only root may connect.
  `HAVEN_ADMIN_UID` and `HAVEN_ADMIN_GID` come from the optional root-owned
  `/etc/haven/admin-agent.env`.
- One JSON object per connection, at most 4 KiB, not counting `identity`. Duplicate, unknown or
  missing fields, unknown operations and invalid values are refused before
  anything runs. Persona and app names follow `persona_valid_name` and the
  reviewed `persona-apps/<app>/compose.yml` definitions. `internet` is a JSON
  boolean.
- Scripts run with fixed argument vectors, a cleared environment and no shell.
  The agent itself calls only the read-only `docker ps` query that `doctor.sh`
  already makes, for container state, as amended in ADR-0009.

## Who may run what

[ADR-0016](../../docs/haven/adr/0016-multi-user-login.md), #686. `RULES` in the
agent holds one rule for each operation and role. An operation without a rule
is refused on the web.

- **Root on the command line** is the one peer with UID 0, as `SO_PEERCRED`
  reports it. No field in a request can claim it. It needs no statement.
- **The console** sends `identity`, the auth service's signed statement of who
  is signed in. The agent checks it with `scripts/haven_statement.py` and
  `/etc/haven/statement/console.pub`, which it reads each time. Without a good
  one every operation is refused (`sign_in`). The statement is never recorded.

| Operations | Admin | Standard user |
| --- | --- | --- |
| `catalog` | yes | yes |
| `list`, `list_names`, `status`, `job`, `list_archives`, `matrix_profiles`, `matrix_cleanups` | all | their own only |
| `create_persona`, `restore_persona` | yes | at most 3 personas that are not archived (an admin can change it) |
| `set_apps`, `enable_persona`, `disable_persona`, `archive_persona` | all | their own |
| `set_internet` | all | their own, Internet or Off |
| `delete_persona` | all | their own, without `remove_from_backups` |
| `app_credential_reveal`, `app_credential_set`, `app_credential_reset` | the owner, or while the owner's grant lasts | their own |
| `matrix_profile_connect`, `matrix_profile_disconnect`, `matrix_profile_remove` | all | their own, once their Matrix account is linked |
| `matrix_profile_code` | the owner only | the owner only, once linked |
| `grant_access`, `end_access`, `accept_move` | the owner only | the owner only |
| Every other operation, `set_persona_limit` among them | yes | no |

- Root on the command line may run everything except `grant_access` and
  `accept_move`.
- For the console, `list` and `catalog` also say the caller's role (`viewer`),
  and `list` and `status` say for each persona whether it is theirs, when a
  running grant ends, and a move waiting for them (`access`). The owner alone
  also gets `access.opened` while a grant runs: up to 20 admins with the latest
  time each opened it, from the auth service's record. `null` means the record
  could not be read.
- For a standard user, another person's persona, archive or job answers
  `not_found`, as one that does not exist does. A taken name is refused.
- The owner is checked again under the apply lock, which a move also takes.
- A persona name whose archive belongs to another person is refused, because
  stored keys and tokens follow the name.
- `matrix_account_update` with `owner` is for the owner of Haven only: that
  account is the one their personas obey.
- A job is shown to a standard user if they started it, or if it is only about
  personas that were and still are theirs.

| Operation | Kind | Fields | Runs |
| --- | --- | --- | --- |
| `grant_access` | owner | `persona`, `hours` 1 to 24 | `persona-owner.py grant`: admins may open the persona until then. Nothing renews it |
| `end_access` | owner | `persona` | `persona-owner.py end` |
| `accept_move` | write (job) | `persona`, `confirm`, `restart` | `persona-owner.py accept-by`, for a move the root command line proposed |
| `set_persona_limit` | owner | `user` (user ID), `max_personas` 0 to 20 | `persona-owner.py limit`. From the console, refused while `haven-users.py` says nothing can be changed |

### People who can sign in (#687)

Admins and root only. `scripts/haven-users.py` alone uses the Kanidm service
token; the console never holds it. `user` is Kanidm's permanent ID. Nothing here
lets a standard user sign in.

| Operation | Kind | Fields | Runs |
| --- | --- | --- | --- |
| `users` | read | none | `haven-users.py list`, and `matrix-admin.py accounts` for the accounts that can be linked |
| `user_invite` | secret | `person`, `role` (`admin` or `user`), `matrix` | `haven-users.py invite`, and with `matrix`, `matrix-admin.py account-add` and `persona-owner.py link` for an account named as the person |
| `user_reset` | secret | `user` | `haven-users.py reset`, then the closing job |
| `user_role`, `user_enable` | users | `user`, `role` | `haven-users.py role` or `enable`; a changed role then runs the closing job |
| `user_disable` | users | `user` | `haven-users.py disable`, then the closing job |
| `user_remove` | users | `user`, `typed` (their name) | `haven-users.py remove`, then the closing job |
| `user_link_matrix` | users | `user`, `account` | `persona-owner.py link`. A change for someone who has an account only proposes it |
| `matrix_link` | read | none | The signed-in person's own proposed account. Not for the command line |
| `matrix_link_answer` | write | `accept`, `account` (the one their page showed) | A job: `persona-owner.py answer-link` with their own user ID |

- A setup link lasts one hour. It and a new Matrix password are only in the
  response: never in a job, the audit log, an argument or the environment.
- Nothing changes while Haven asks for its old password or Kanidm does not answer.
- The tool asks Kanidm again that the signed-in admin is still an enabled admin.
- The last enabled admin who can sign in is never disabled, demoted or removed.
  The owner of Haven is never disabled, demoted or removed, and only they reset
  their own sign-in.
- A person who owns a persona or an archive is not removed. A removed person's
  Matrix account stays recorded as theirs, so it is never linked to someone else.
- Removing a person with a linked Matrix account disables them, then runs as a
  job: `matrix-erase.py` erases what is theirs on the Matrix server, and the
  person is deleted from Kanidm only once the server confirms it. An unfinished
  removal stays on the Users page. Rooms no other person is in are purged; in
  the others their messages, reactions, name and picture are redacted, and a
  room name or topic they set is set again by the service account. What cannot
  be erased is listed on the confirm page. `user_remove_plan` only counts.
- Reset, disable, remove and a changed role end their Haven sessions at once,
  and the next sign-in asks Kanidm for them again.
- A reset removes their passkeys, attested passkeys, password and code before it
  gives the link, which also ends Kanidm's own sessions. It is refused where no
  admin could sign in until the link is used: `kanidm.py setup-link` on the host.
- Disabling also locks their linked Matrix account (`persona-owner.py
  lock-matrix`); enabling unlocks it only if Haven locked it. The person is
  changed even if Matrix does not confirm; the Users page shows that and it can
  be tried again.
- The closing job restarts what holds live connections: after a disable or reset
  the apps of their personas, and for an admin also the apps of personas a grant
  has open, and Open WebUI.
- Whoever resets another person's sign-in, or the password of their linked Matrix
  account, is told to that person at sign-in and on the hub until they dismiss it.
  A Matrix password is not reset if that cannot be recorded.

## Operations

| Operation | Kind | Fields | Runs |
| --- | --- | --- | --- |
| `list` | read | none | One `docker ps` for all personas, split by each container's exact Compose project label. Then each declaration: `provision-persona.sh --declaration --check`, `persona-app-check.py --routes`, backup capture log, and `last_apply`, the newest in-memory job for the persona (`null` after an agent restart). Up to four personas are checked side by side, each check with its own timeout. If `docker ps` fails, every persona's `containers` is `null` |
| `list_names` | read | none | The names `list` would answer with, for the same role and owner rules, from the declaration files alone. It starts no program. Each entry is `persona` and, on the web, `access.yours`, or `persona` and `error`. It says nothing about a persona's health, and no change relies on it (#713) |
| `status` | read | `persona` | The same for one persona, with a `docker ps` for its project only |
| `catalog` | read | none | Reviewed `persona-apps/` definitions and whether each has a browser route |
| `job` | read | `id` | In-memory job state and redacted step output |
| `create_persona` | write | `persona`, `apps`, `internet` | Apply sequence for a new declaration |
| `set_apps` | write | `persona`, `apps` | Apply sequence with the new app list |
| `set_internet` | write | `persona`, `internet` | Apply sequence with the new setting |
| `disable_persona` | write | `persona` | Apply sequence with `PERSONA_APPS=`, as the CLI guide disables a persona. Its containers stop; storage, identity, network and the internet setting stay. Refused (`conflict`) if already disabled |
| `enable_persona` | write | `persona`, `apps` | Apply sequence with the given apps for a disabled persona. Refused (`conflict`) if it is enabled |
| `app_credential_reveal` | secret | `persona`, `app` (`files` only) | Returns FileBrowser's admin password from the root-only record `<persona>_data/.secrets/files-admin-password` (root-owned `0600`, one link, in a root-owned `0700` directory, no symlink on the way). No re-entry window (`FRESH_OPS` is empty, owner decision on #492). The value is only in the response; the audit log has an `accepted` line and an `ok` line without it. `not_found` when no record exists |
| `app_credential_reset` | secret | `persona`, `app` (`files` only) | Under the apply lock: finds the persona's one running `files` container, stages a new CSPRNG record, runs `docker exec -i CONTAINER /home/filebrowser/filebrowser user set admin --admin --password` with the password on stdin (never in argv or environment), then renames the staged record into place and runs `provision-persona.sh --declaration` to refresh the persona-owned config. No re-entry window (#492). Works for a persona with no record yet. A rejected change leaves the old record |
| `app_credential_set` | secret | `persona`, `app` (`files` only), `password` | As `app_credential_reset`, but sets the owner's typed password (24 to 64 of `A-Za-z0-9_-`, else `invalid_field` without echoing it) and returns only `{"config": bool}`. The password is validated, passed on stdin, written to the record, and left out of the audit `args` |
| `archive_persona` | write | `persona`, `confirm` | `persona-archive.sh <persona>` only (ADR-0009 "Archiving a persona"). `confirm` is the name the owner typed and must equal `persona` (`invalid_field` otherwise). An enabled persona is disabled first in the same job (steps `provision`, `reconcile`, `routes`, then `archive`; #518, ADR-0009 "Archiving a running persona"); if a disable step fails the archive step never runs. The script repeats every check, removes the persona's stopped containers, route, network and firewall rules, and moves its data and declaration into `${HAVEN_DATA_DIR}/persona-archive/<persona>-<UTC time>/`. It deletes no persona data |
| bulk `disable_persona`, `archive_persona` | write | `personas` (and `confirms` for archive) in place of `persona` (and `confirm`) | ADR-0009 "Bulk disable and archive" (#478). 1 to 20 names, each valid, non-reserved and once (`invalid_field`); `confirms` must equal `personas` entry for entry or the whole request is refused. Giving both forms is `bad_request`. Every persona is checked under the apply lock before anything is staged or run: one `not_found` (or, for disable, `conflict`) refuses the batch. An enabled persona in an archive batch gets its disable steps first (#518). Then **one job** with steps named `<persona>/<step>` runs each persona's single-persona argv in order. A failed step ends only that persona's group (its later steps are `skipped`) and the job goes on; `results` holds one state per persona. Audit: one line per persona when accepted and one when the job ends. A request with `personas` needs no re-entry window (owner decision, #492); the single form keeps its check until #492 |
| `list_archives` | read | none | `persona-restore.sh --list` only. Each output line is matched against a strict pattern (name, persona, UTC time, bytes, `yes` or `no`) and anything else is dropped. Returns `{"archives": [{archive, persona, archived, size, encrypted}]}`. `failed` if the script fails, without its output |
| `restore_persona` | write | `archive`, or `archives` (#506) | `persona-restore.sh ARCHIVE_NAME` only (ADR-0009 "Restoring an archive"). `archive` must be `<persona>-<UTC timestamp>` with a valid, non-reserved persona (`invalid_field` otherwise), a real directory in `${HAVEN_DATA_DIR}/persona-archive/` (`not_found`), and the persona must have no declaration (`conflict`). Not in `FRESH_OPS`: by the owner's decision restore needs no password re-entry. The persona returns disabled. Deletes nothing. `archives` (ADR-0009 "Bulk rehydrate and delete of archives"): 1 to 20 distinct valid names, every archive checked under the lock first (`not_found`; `conflict` for a name in use or two archives of one persona refuses the batch), then one job with steps `<archive>/restore`, a failed group not stopping the others, `results` per archive and one audit line per archive |
| `delete_persona` | write | exactly one of `persona`+`confirm`, `archive`+`confirm_archive`, `personas`+`confirms`, `archives`+`confirm_archives` (#506: 1 to 20 distinct archive names, each typed once in the same order, one job with steps `<archive>/delete`, a failed group not stopping the others); plus the optional boolean `remove_from_backups` with any of them (#508; a non-boolean is `invalid_field`, and it is `bad_request` on any other operation) | `persona-delete.sh` only (ADR-0009 "Deleting a persona or an archive", #410): `--persona NAME` or `--archive NAME`. There is no mode: every delete is a secure delete (#505), and a request with `mode` or `secure` is `bad_request` (unknown field). Typed names must equal the names entry for entry (`invalid_field`); a mixed or incomplete form is `bad_request`; an unknown persona or archive is `not_found`. An enabled persona is disabled first in the same job (provision, reconcile, routes); if one of those fails the delete step never runs. Bulk: 1 to 20 names, every precondition checked under the lock first, then one group per persona and a failed group does not stop the others. The script crypto-erases an encrypted archive, otherwise overwrites every regular file once (`shred -n 1 -z -u`), removes the tree and runs `fstrim`, and fails if a container or its log is left. The script deletes no backup. With `remove_from_backups: true` (#508), after the persona-change lock is released, the agent asks for removal from backups for the personas whose delete **succeeded** (an archive's persona, once each): it checks `<persona>_data` is absent (else `skipped`, `persona_present`), checks `haven-backup-forget.service` is loaded and idle, audits `backup=requested`, writes `forget-request` in `/var/lib/haven-backup` (`root:haven-backup`, `0640`, one name per line, created `O_EXCL|O_NOFOLLOW` and renamed into place; a request already waiting is `busy`), removes the old `forget-result` and runs only `systemctl --system start haven-backup-forget.service` (cleared environment, no shell, one start for the whole batch). It reads `forget-result` through a descriptor with `O_NOFOLLOW`, as a regular file of at most 4 KiB, and believes it only if the header, the exact set of persona lines, the status and the exit code agree and the time is recent; anything else is `failed`, `result_unreadable`. The job gets a separate `backup` list (`persona`, `state` of `removed`, `blocked` for Object Lock, `busy`, `failed`, `skipped`, plus a fixed reason code) and its own state and each persona's delete result never depend on it. The agent never reads the restic password, the R2 keys or the repository URL. Not in `FRESH_OPS` (#492). Audit: one line per name when accepted and one when the job ends |
| `doctor` | read (job) | none | `doctor.sh --no-cloud` as a job, one at a time on its own lock (`busy` if one runs). `--no-cloud` skips the R2 checks, so the agent never needs backup credentials. The job's `result` groups doctor's lines by pass, warn and fail (redacted, bounded). Audit lines record the exit status only, never doctor output |
| `deploy_status` | read | none | `journalctl --output-fields=UNIT,JOB_RESULT,JOB_TYPE` for `haven-deploy@*.service`: the newest start job's commit, time and result. No log lines |
| `backup_status` | read | none | The `event=backup_*` lines `doctor.sh` reads from `BACKUP_LOG`: latest result, last success, age and failures since, with doctor's 36 h / 7 day thresholds. No log text |
| `backup_run` | write | none (any field is `bad_request`) | ADR-0009 "Starting a backup and reading the deploy log" (#429). Runs only `systemctl --system start --no-block haven-backup-capture.service` with `PATH` and `LC_ALL` as its whole environment. Checks first, with `systemctl --system show --property=LoadState,ActiveState`, that both system backup units are installed (else `unavailable`; per-user backup mode is not started) and neither is running (else `busy`). Takes its own backup lock and the persona-change lock without waiting (`busy`), held only for the check and the queued start. Reads and passes no backup credential: the upload unit gets them through `LoadCredential=`. One audit line (`accepted`) is written before the start; `failed` if systemd refuses |
| `deploy_log` | read | `sha` (40 lowercase hex) | The redacted tail of `$HAVEN_LOG_DIR/deploy/<sha>.log`. Opened `O_NOFOLLOW` component by component; directories must be root-owned and not group- or world-writable, the file a single-link regular file with the same rules (`unsafe`, or `not_found`). Last 64 KiB, partial first line dropped, masked, at most 200 lines and 64 KiB; returns `{sha, lines, truncated}`. The audit line holds the SHA and result, never log text |
| `reapply_routes` | write | optional `persona` | `persona-routes.sh [persona]` |
| `secrets_list` | read | none | ADR-0014 (#571): runs `haven-secrets.py list --json` and rebuilds every row from fixed fields (names, provider, where used, state, last and next rotation, last result), plus **Keys to renew** (`expired`, `renew_now` at 7 days, `renew_soon` at 30, `ok`, `no_date`, and a `stale` flag for a provider date not refreshed for 3 days; a failed or overdue automatic rotation is `renew_now`) and the personas whose Hermes (`unmanaged`) or Canvas (`unmanaged_canvas`) has no managed key. Never a value; a malformed answer is `failed` |
| `secret_set` | secrets | `secret` (`openrouter-management`), `value` | The pasted OpenRouter management key (`sk-or-...`, else `invalid_field` without echoing it) goes to `set-management openrouter` on a pipe: never argv, environment, a file or a job. `{"stored": true}` or `failed`. `value` is left out of the audit `args`. Audited `accepted` before the tool runs |
| `secret_rotate` | write (job) | `persona`, `mode` (`rotate`/`create`), `take_over`, `target` (`hermes`, the default, or `canvas`, #600) | One `rotate` or `create` step of the tool with the apply lock handed down (`HAVEN_APPLY_LOCK_FD`). `conflict` unless the persona has that app, the management key is stored, and a managed key exists (rotate) or not (create). `create` with `take_over` is Manage this key |
| `secret_policy_set` | secrets | `persona`, one or more of `interval_days` 7-365, `hour` 0-23, `limit` 1-500, `auto`; optional `target` | Runs the tool's `policy`. `busy` while a persona change holds the lock |
| `key_reminder_set` | secrets | `name`, then `use` and `date` or nothing | Tracked key name, use and `YYYY-MM-DD` date; name alone removes it. Key-shaped text is `invalid_field` |
| `key_reminder_done` | secrets | `name` | The tool's `reminder-done`: a repeating reminder moves to its next date (#622). `failed` for any other reminder |
| `cloudflare_rotate` | write (job) | `key` (`dns` or `r2`) | One `rotate-dns` or `rotate-r2` step of the tool, with no argument and the apply lock handed down (#622). `conflict` when Haven does not manage the key yet or a rotation of it waits. No take-over |
| `secrets_test` | write (job) | none | `test-keys` (#651), one at a time on its own lock (`busy`), so it can run beside a persona change or a rotation. Output is dropped. 600 s limit. `secrets_list` also returns `keys`: every expected key rebuilt from fixed fields with a `stale` flag (older than 3 days), or `null` if the tool's list is missing or anything in it is not as expected. A rejected key leads Keys to renew |
| `secrets_check` | read | none | The tool's `check`, rebuilt field by field: counts, and findings of a fixed code, a variable name and persona names (#625). An odd finding fails the whole answer |
| `rotate_all_keys` | write (job) | `rotate_phrase` (`rotate everything`) | One group per active key Haven makes itself, in the order personas, DNS, R2 (#625). Goes on after a failure; a key that cannot start is a `skipped` result. Starts a backup if the R2 step worked (`backup_started`) |
| `matrix_profiles` | read | optional `persona` | ADR-0009 "Matrix server operations" (#632). `persona-matrix.py list PERSONA` for each declared persona with Hermes, four at a time, 60 s each and 150 s in all; rows are rebuilt from fixed fields. A persona that cannot be read gets a state word (`locked`, `busy`, `timeout`, `record_unreadable`, `unavailable`). Each row's `model` is `ok`, `none` or `unknown`: the persona's own report, never a value |
| `matrix_cleanups` | read | none | `matrix-cleanup.py list` (needs no server), 15 s: `{state, open:[{name, what, reason}], truncated}`. The delete, archive and restore jobs also put the scripts' Matrix lines on their step as fixed fields (`matrix`) |
| `matrix_status`, `matrix_accounts`, `matrix_devices` | read | devices: `account` | #646. `matrix-admin.py status`, `accounts` or `account-devices`, rebuilt from fixed fields, or `{state}`. Names people chose are bounded and lose control and direction characters |
| `matrix_account_create`, `matrix_password_reset` | secret | `account`, optional `password` (16 to 128 printable); create: `display_name` | `account-add` or `password-reset`; a typed password goes on stdin, a generated one is only in the response. Audit lines hold the account name |
| `matrix_account_update`, `matrix_device_remove`, `matrix_account_remove` | write (job) | `account`; update: one of `display_name`, `enabled`, `owner`; devices: `device` or `all`; remove: `confirm` | Persona, service, removed and unknown accounts are refused, and the owner's for disable and remove. An outcome that may have happened is `unfinished`, never succeeded |
| `matrix_restart` | write (job) | none | Only when Matrix is on and its directory unlocked, healthy or not (owner decision of 2026-12-29): `matrix-server.sh start`, then waits for healthy, else `unfinished` |
| `matrix_groups` | read | none | #646. `matrix-admin.py groups`: every room, rebuilt, at most 200 rooms and 100 members each |
| `matrix_group_create`, `matrix_group_members`, `matrix_group_delete` | write (job) | create: `name`, `admin`, `members`; members: `group` + `add` or `remove`; delete: `group`, `confirm` | Agent, service and unknown accounts are refused, members change only in groups made here, and agents' chats are never touched. A deletion the server has not confirmed is `unfinished`. Audit lines leave out the group's name |
| `matrix_profile_connect`, `matrix_profile_disconnect`, `matrix_profile_remove` | write (job) | `persona`, `profile`, `restart` (boolean); connect: `account`; remove: `confirm_account` | `persona-matrix.py add`, `disconnect` or `remove --confirm` with the apply lock handed down and a 2 h limit (a first `add` builds an image). Tool output is dropped; its error code picks a fixed message. A removal that is not `done` is `unfinished`, never succeeded. Running one again is safe. A connect's message also says, from a fixed table, what happened to the profile's model key (`model`: shared, own, none, skipped, unknown) |
| `matrix_profile_code` | secret | `persona`, `profile`, optional `pair_again` (boolean) | `persona-matrix.py code --json-code`. A new code unpairs: without `pair_again` the agent first runs `list` and refuses (`already_paired`) a profile that says it is paired. The code is only in the response; the audit log never holds it |
| `encryption_status` | read | none | Fixed words only (#490): whether `python3-cryptography` imports, the two boot units are enabled, the data filesystem is ext4 with the `encrypt` feature (`findmnt`, then `dumpe2fs -h` on the device it names), `persona-keys.py device` says `programmed`, and the marker state (`present`, `absent`, `invalid`); and for each declared persona `persona-keys.py status` as `encrypted`, `unencrypted`, `locked`, `inconsistent` or `none` plus whether `<persona>_data.plaintext` exists. No key material, tool output or path is returned |
| `enable_persona_encryption` | write | `phrase` (exactly `encrypt new personas`) | Refused (`conflict`) unless every readiness item passes and the marker is absent. Creates the empty root-owned `0644` marker with `install -m 0644 -o UID /dev/null MARKER`. No operation removes it |
| `encrypt_persona` | write | `persona`, `confirm` | `persona-encrypt.sh PERSONA` only, for an `unencrypted` persona while the marker is a plain root-owned file (`conflict` otherwise). The apply lock is handed down as `HAVEN_APPLY_LOCK_FD`, which the script verifies. Long timeout (6 h) |
| `remove_persona_plaintext` | write | `persona`, `confirm` | Needs an `encrypted` persona with a `<persona>_data.plaintext` and a passing `provision-persona.sh PERSONA --check` (`conflict` / `not_found`), then runs only `persona-encrypt.sh PERSONA --remove-plaintext`, which repeats every check and deletes exactly that directory as a secure delete (`shred`, remove, `fstrim`). On flash that is not a crypto-erase and not a guarantee |

Any request may also carry `client`, the browser address Caddy forwarded. It
must be an IP address and is recorded only in the audit log.

Disabling or re-enabling one app is `set_apps` with the new list (ADR-0009).
The only operation that deletes persona data is `remove_persona_plaintext`, which deletes a verified
plaintext copy of an already encrypted persona. None of the three encryption writes needs the re-entry
window (owner decision on #492), none turns encryption off, and none runs `tune2fs` or touches the OTP key.
Archiving moves data; backups still hold it
until retention expires, and removing it from backups is the `remove_from_backups` option of `delete_persona` or an owner CLI step in
[`persona-apps/GUIDE.md`](../../persona-apps/GUIDE.md#8-archive-or-restore-a-persona).
Persona lifecycle (#571): with the OpenRouter management key stored, `create_persona` (Hermes, Internet), `archive_persona`,
`restore_persona` and `delete_persona` add a final `key_create`, `key_disable`, `key_enable` or `key_delete` step. A persona with
Canvas has the same steps for its own key, named `canvas_key_*` (#600); `set_apps` and `enable_persona` also disable that key when
Canvas is removed and enable it when Canvas is back. These steps are soft:
a provider failure is shown on the job and never fails the persona operation.
The agent itself never runs Docker writes, Compose, Caddy or firewall commands. Restarting an app and app logs need the
narrow persona launcher subcommands ADR-0009 names. `doctor`, `deploy_status` and
`backup_status` are the issue #353 reads.

### Apply sequence

A write returns a job id at once and runs in the background:

1. Under the apply lock, check the current declaration (root-owned regular
   file, no group or other write, one link, reviewed format, matching name)
   and stage the new one beside it as `.<persona>.*.stage`. New declarations
   are `0600`. Existing ones keep their mode.
2. `provision-persona.sh --declaration` and `persona-hermes.sh reconcile`,
   both reading the staged file. If either fails, the staged file is removed
   and the live declaration is unchanged.
3. Replace the live `<persona>.env` atomically.
4. `persona-routes.sh <persona>`, which reads the live directory. If it fails,
   the job reports that the declaration was replaced and the next apply or
   deployment reconciles it. There is no automatic rollback (ADR-0006).

Each step's output is masked for secret-shaped values, bounded to 64 KiB and
200 lines, and kept in memory only.

### Lock

Writes take an exclusive `flock` on `/run/haven-persona-apply.lock` without
waiting and return `busy` if it is held. Reads take no lock. The deploy-time
`persona-reconcile.sh` takes the same lock and waits for it.

### Audit

One JSON line per request in `${HAVEN_DATA_DIR}/admin-audit/audit.log`
(directory `0700`, file `0600`): time, interface, peer UID, client address,
operation, validated arguments, result, and the user ID and role (`null` and
`cli` for root). `"grant": true` marks each use of a grant. A write adds a second line with the
job result. Request bodies, script output and doctor output are never logged.
If the line cannot be written, the request is refused and nothing runs.

## CLI

```bash
sudo admin/agent/haven-admin list
sudo admin/agent/haven-admin status assistant
sudo admin/agent/haven-admin catalog
sudo admin/agent/haven-admin set-internet research off
sudo admin/agent/haven-admin create research --apps hermes,files --internet on
sudo admin/agent/haven-admin disable research
sudo admin/agent/haven-admin enable research hermes,files
sudo admin/agent/haven-admin archive research --confirm research
sudo admin/agent/haven-admin archives
sudo admin/agent/haven-admin restore research-20261219T120000Z
sudo admin/agent/haven-admin end-access research
sudo admin/agent/haven-admin limit USER_ID 5
```

Write commands wait for the job and print its result. `--no-wait` returns the
job id at once.

## Tests

```bash
python3 admin/agent/test_haven_admin_agent.py
```
