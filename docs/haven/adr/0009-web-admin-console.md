# ADR-0009 — Owner-only web admin console and host agent

**Status:** Approved by the owner on 2026-12-16. It records the decision in
[epic #345](https://github.com/jimbobsyouruncle/haven/issues/345). The owner
explicitly approved the socket mount. On 2026-12-19 the owner replaced the
original acceptance of cookie impersonation with an admin-only session and
password re-entry ([#414](https://github.com/jimbobsyouruncle/haven/issues/414),
built in [#425](https://github.com/jimbobsyouruncle/haven/issues/425); see
[Admin session and cookie impersonation](#admin-session-and-cookie-impersonation)).
**Implemented and deployed; the owner accepted the console on Jarvis on 2026-12-21** (epic [#345](https://github.com/jimbobsyouruncle/haven/issues/345) closed that day; see [Implementation status](#implementation-status-2026-12-22-556)). *History: until 2026-12-22 this line read "Nothing here is implemented, deployed or verified."* Amended on 2026-12-18 to add
`archive_persona` ([#402](https://github.com/jimbobsyouruncle/haven/issues/402),
[#388](https://github.com/jimbobsyouruncle/haven/issues/388)); see
[Archiving a persona](#archiving-a-persona). Amended on 2026-12-20 to add
`app_credential_reveal` and `app_credential_reset`
([#352](https://github.com/jimbobsyouruncle/haven/issues/352)); see
[App credentials](#app-credentials-reveal-and-reset). Amended on 2026-12-20 to add
`list_archives` and `restore_persona`
([#445](https://github.com/jimbobsyouruncle/haven/issues/445), on the owner's request
of 2026-12-19); see [Restoring an archive](#restoring-an-archive). Amended on 2026-12-20 to
add `encryption_status`, `enable_persona_encryption`, `encrypt_persona` and
`remove_persona_plaintext` ([#490](https://github.com/jimbobsyouruncle/haven/issues/490)); see
[Persona encryption from the console](#persona-encryption-from-the-console). Amended on
2026-12-20 so `disable_persona` and `archive_persona` accept a bounded list of personas
([#478](https://github.com/jimbobsyouruncle/haven/issues/478)); see
[Bulk disable and archive](#bulk-disable-and-archive). Amended on 2026-12-21 to add
`delete_persona` ([#410](https://github.com/jimbobsyouruncle/haven/issues/410)); see
[Deleting a persona or an archive](#deleting-a-persona-or-an-archive). Amended on 2026-12-21 so the
admin agent may request removal of named personas from backups
([#507](https://github.com/jimbobsyouruncle/haven/issues/507), on the owner's request of the same day);
see [Removing a persona from backups](#removing-a-persona-from-backups). Amended on 2026-12-21
to add `backup_run` and `deploy_log` ([#429](https://github.com/jimbobsyouruncle/haven/issues/429),
approved by the owner the same day); see
[Starting a backup and reading the deploy log](#starting-a-backup-and-reading-the-deploy-log). Amended on
2026-12-21 so `archive_persona` accepts an enabled persona and disables it first in the same job
([#518](https://github.com/jimbobsyouruncle/haven/issues/518), on the owner's request of the same day); see
[Archiving a running persona](#archiving-a-running-persona). A Secrets page, a Status page
section and five operations (seven since #622, nine since #625, ten since #651) are approved in [ADR-0014](0014-secret-manager.md) and are source in
[#571](https://github.com/jimbobsyouruncle/haven/issues/571); see [Secret manager operations](#secret-manager-operations).
They are not deployed or verified until the owner check on Jarvis. Amended on 2026-12-28 and 2026-12-29 to add the Matrix operations
(owner requests; in effect with the owner's merge; built in
#632 and #646); see [Matrix server operations](#matrix-server-operations).
**To be amended by [ADR-0016](0016-multi-user-login.md)** (2026-12-30) when its epics are built: the console serves two roles, and the agent checks who is asking.
Until then this text describes what runs.
**Related:** [ADR-0008](0008-persona-runtime-isolation.md),
[ADR-0006](0006-installation-root.md),
[epic #294](https://github.com/jimbobsyouruncle/haven/issues/294) and the
[persona app guide](../../../persona-apps/GUIDE.md).

## Context

Managing personas needs SSH and root shell commands today. The owner wants a
browser console to create and manage personas and to open each persona's apps.
Matrix may later become the main interface. ADR-0008 rules out "a daemon,
orchestration control plane, application marketplace". This ADR makes one
narrow exception for the console. Every other ADR-0008 guardrail still applies.

## Decision

### Components and trust boundary

- **`haven-admin`** is a Compose service on a pinned image. It runs as a
  dedicated, non-reused unprivileged UID/GID that belongs to no persona. It has
  a read-only root filesystem, drops every capability and sets
  `no-new-privileges`. It has no Docker socket, host secrets, persona storage,
  `/etc/haven` access or published ports. It joins one internal network that
  Caddy also joins (and, from the [status page amendment](#status-page-data-source), the status service) and has no internet egress. It serves the web UI and keeps no
  state of its own, except the last 256 used **Show code** form values in memory, so a resent form makes no new code (#632).
- **`haven-admin-agent`** is a root systemd service on the host. It listens only
  on a Unix socket and never on TCP. Its source
  (`admin/agent/haven_admin_agent.py`, named `.py` so the code index covers it,
  #372) is reviewed in this repository and installed by the existing
  deployment, like the other units. The unit name stays `haven-admin-agent.service`.
- **Socket exposure.** The installer creates `${HAVEN_DATA_DIR}/admin-agent`
  owned by `root:<admin GID>` with mode `0750`. The agent creates its socket
  there with mode `0660`. Compose bind-mounts only that directory into
  `haven-admin`. The agent reads the caller's `SO_PEERCRED` and accepts only
  UID 0 (the CLI) and the admin UID. It refuses every other caller, including
  persona UIDs. This follows the [status backup socket](../../../status/README.md#private-backups-verification-socket)
  pattern in the opposite direction.
- **Trust consequence.** Anyone who controls `haven-admin`, or holds a valid
  `haven_auth` session and a live admin session from an allowed
  network, can perform every allowlisted operation. They cannot do more than that. The allowlist, input validation and
  the agent's own checks are the boundary, not the web app.

### Operation allowlist

A request is one JSON object of at most 4 KiB with a fixed `op` name and typed
fields. Unknown operations or fields, and malformed values, are refused before
anything runs. The agent runs fixed argument vectors with a cleared
environment and never through a shell. CLI and web therefore reach the same
scripts.

| Operation | Kind | Runs |
| --- | --- | --- |
| `list`, `status` | read | Declarations in `/etc/haven/personas`, `provision-persona.sh --declaration --check` and container state for each persona's Compose project |
| `create_persona` | write | Writes a new declaration, then the apply sequence below |
| `set_apps` (also enable and disable an app) | write | Changes `PERSONA_APPS`, then the apply sequence |
| `set_internet` | write | Changes `PERSONA_INTERNET` (`true`, `false`, `lan` or `tailscale`, #567), then the apply sequence |
| `restart_app` | write | A narrow restart subcommand added to the persona launcher in its child issue |
| `disable_persona` | write | Sets `PERSONA_APPS=` as the CLI guide does. Storage, identity and network stay. Takes one `persona`, or `personas`; see [Bulk disable and archive](#bulk-disable-and-archive) |
| `enable_persona` | write | `set_apps` with an app list the owner confirms |
| `app_credential_reveal`, `app_credential_reset` | secret | FileBrowser's admin password only; see [App credentials](#app-credentials-reveal-and-reset) |
| `archive_persona` | write | `persona-archive.sh PERSONA` for a persona whose name the owner typed; an enabled persona is disabled first in the same job (#518); see [Archiving a persona](#archiving-a-persona) and [Archiving a running persona](#archiving-a-running-persona). Takes one `persona` with `confirm`, or `personas` with `confirms`; see [Bulk disable and archive](#bulk-disable-and-archive) |
| `delete_persona` | write | `persona-delete.sh` for a persona or an archive whose name the owner typed; see [Deleting a persona or an archive](#deleting-a-persona-or-an-archive). Takes one `persona`, one `archive`, `personas` or `archives`, each with its typed name and no mode: every delete is a secure delete |
| `list_archives` | read | `persona-restore.sh --list`; see [Restoring an archive](#restoring-an-archive) |
| `restore_persona` | write | `persona-restore.sh ARCHIVE_NAME` for a validated archive name; see [Restoring an archive](#restoring-an-archive). Takes one `archive`, or `archives`; see [Bulk rehydrate and delete of archives](#bulk-rehydrate-and-delete-of-archives) |
| `encryption_status` | read | Fixed-word host readiness for persona encryption and each persona's state; see [Persona encryption from the console](#persona-encryption-from-the-console) |
| `enable_persona_encryption` | write | Creates the root-owned marker `/etc/haven/persona-encryption` once every machine-checkable readiness item passes and the owner typed `encrypt new personas` |
| `encrypt_persona` | write | `persona-encrypt.sh PERSONA` for an unencrypted persona while the marker exists, with the persona name typed |
| `remove_persona_plaintext` | write | `persona-encrypt.sh PERSONA --remove-plaintext` for an encrypted persona that passes `--check`, with the persona name typed. **The first console operation that deletes persona data other than archive** |
| `reapply_routes` | write | `persona-routes.sh [PERSONA]` |
| `doctor` | read | `doctor.sh` |
| `deploy_status`, `backup_status` | read | The last deployment unit result and the backup state that `doctor.sh` already reads |
| `backup_run` | write | Starts the fixed system backup unit and nothing else; see [Starting a backup and reading the deploy log](#starting-a-backup-and-reading-the-deploy-log). Takes no field |
| `deploy_log` | read | The redacted tail of one deploy run log, chosen by a validated 40-hex commit SHA; see the same section. Takes one `sha` |
| `app_logs` | read | A bounded, redacted log subcommand added to the persona launcher in its child issue |

The apply sequence is the deploy-time one: stage the declaration, validate it,
replace the live root-owned `0600` file atomically, then run
`provision-persona.sh --declaration`, `persona-hermes.sh reconcile` and
`persona-routes.sh PERSONA`. A failed step stops the sequence and reports
failure. Following ADR-0006, there is no automatic rollback; the next apply or
deployment reconciles the declared state.

Where an operation has no script yet, its child issue adds a narrow subcommand
to the existing persona scripts, with tests. The agent never changes state
through Docker, Compose, Caddy or the firewall directly. The one exception is
the read-only container state query for `list` and `status`: a fixed
`docker ps --all` filtered to the persona's Compose project, the same query
`doctor.sh` makes (amended by the owner on 2026-12-17, issue #347). `app_logs` returns at most 200 lines
and 64 KiB for one validated persona app. It masks token-, key- and
password-shaped values. Masking is best-effort, so the output stays owner-only
and is never stored.

### Input validation

Persona names follow `persona_valid_name` in
[`scripts/lib/persona-reservations.sh`](../../../scripts/lib/persona-reservations.sh).
App names follow `APP_NAME` and the reviewed `persona-apps/<app>/` definitions
used by [`persona-app-check.py`](../../../scripts/persona-app-check.py).
Internet is the literal `true` or `false`. The agent applies these rules itself
and does not trust the web app's checks. The scripts then validate again. No
free text from a request reaches a shell, Compose file, Caddyfile or
declaration.

### Ingress

`admin.<TLS_DOMAIN>` is served inside the authenticated HTTPS wildcard site with
`trusted_only` (LAN and tailnet), `auth` (`forward_auth`), a second
`forward_auth` to `/verify-admin` that also needs the admin session cookie, and
`secure_headers`. As with persona app routes, Caddy strips `haven_auth`, the
admin cookie and `Authorization` from upstream requests. Persona routes always contain a hyphen
(`<persona>-<app>`), so they cannot collide with `admin`.

The `haven_auth` cookie is `SameSite=Lax` on the parent domain, so persona app
pages are same-site with the console. The cookie alone does not protect
against cross-site request forgery. Every state-changing request must therefore:

- be a `POST`;
- carry an `Origin` that equals `https://admin.<TLS_DOMAIN>` exactly;
- carry a valid CSRF token from the console page.

The console sends no CORS headers. As ADR-0008 requires, persona bridges must
not reach the host, Caddy or the admin network.

**Re-authentication.** `disable_persona` is reversible and needs the
confirmation step in the UI. `archive_persona` moves data without deleting it
and needs that confirmation with the typed persona name. Since the owner's decision of
2026-12-20 (#492) no console action needs a password re-entry window (see
[Password re-entry](#password-re-entry)). A later operation that deletes data
or exposes secrets (#410) relies on the admin session plus its typed name.

### Password re-entry

**Amendment of 2026-12-20 (owner decision on #492): per-action re-entry removed.**
The 5-minute password window no longer gates any console action. Signing in is
enough. The password is asked once, at sign-in to the console:
`GET /auth/admin-session` still needs a fresh `/auth/reauth` on the apex host before
it issues the admin cookie. The admin session ends after 30 minutes idle and 8 hours
in total (`HAVEN_AUTH_ADMIN_IDLE`, `HAVEN_AUTH_ADMIN_MAX_AGE`). The agent's `FRESH_OPS`
is empty, and the console and agent no longer read `X-Haven-Reauth-Until` or
`reauth_until`. The auth service no longer emits the header and Caddy no longer
copies it to the console. Caddy still strips any client-supplied copy as a
safeguard. The admin host no longer routes `/auth/reauth` (the in-page prompt of #472
is gone). Destructive operations rely on the admin session plus the typed persona
name, the exact `Origin` and the CSRF token, all unchanged.

**Accepted risk (owner, 2026-12-20).** Within a live console session (sign-in at
most 8 hours ago, active within the last 30 minutes), anyone at the owner's
unlocked browser, or anyone holding the admin cookie together with `haven_auth`,
can archive or delete a persona, and reveal or reset its
FileBrowser password, without typing the password again. Haven is reached by one
owner over the LAN and tailnet only. The admin cookie stays `__Host-`,
`HttpOnly`, `SameSite=Strict`, bound to `haven_auth`, server-side and revocable.

The rest of this section, the in-page prompt and "App credentials" are the design
of 2026-12-19 and 2026-12-20 as first built. Where they say an action needs an
open window, this amendment supersedes them.

Earlier amendment of 2026-12-19 (owner decisions on #362 and #414, built in #411 and
#425). `archive_persona` was the first operation to use it.

| Control | Setting |
| --- | --- |
| Endpoint | `GET`/`POST /auth/reauth` on the auth service, reached through the existing `/auth*` route on the apex host, and on `admin.` through the `handle` that also serves `/auth/admin-*` (#472) |
| Proof | Server-side: the session's freshness is held in the auth service's memory, keyed by a hash of the session cookie. The browser gets no new cookie |
| Window | `HAVEN_AUTH_REAUTH_WINDOW` seconds, default 300, and never past the session cookie's own expiry |
| Checks | A valid `haven_auth` session, an `Origin` of exactly the apex or `admin.` host (a missing or other origin is refused with 403), then the login rate limiter and the same bcrypt check as login |
| Failures | 401 for a wrong password, 429 when rate limited. The access log records method, path and status only, as for login |
| Header | `/verify` adds `X-Haven-Reauth-Until` (epoch seconds) while the window is open. Caddy drops any client copy, then copies the header from the auth service onto requests to `admin.` only |
| Restart | A restart of the auth service ends every window (the owner re-enters the password) |

A consumer must treat only a numeric header value later than the current time as
fresh, and must still require its own CSRF and Origin checks.

**Enforcement (#425).** Operations in the agent's `FRESH_OPS` (`archive_persona`,
`app_credential_reveal`, `app_credential_reset`) need an open window, in two places:

- The console refuses the POST (403, with the re-entry link) unless the request
  carries a numeric `X-Haven-Reauth-Until` in the future. It reads only the header
  Caddy set from the auth service's answer; Caddy drops any client copy first.
- The console passes that value to the agent as `reauth_until`. For a web caller
  the agent refuses (`reauth_required`) unless it is an integer later than now and
  no more than 900 s ahead. The root CLI is exempt, as the owner at a shell already
  holds more than the console does.

**Limit of the agent check.** The agent cannot verify the value independently. It
holds no secret shared with the auth service, and giving it one would put a host
secret path into the agent that this ADR keeps out. So it protects against a
console bug or a request that skipped the console's check, not against a
compromised `haven-admin`, which can write any number. That residual is inside
the existing trust consequence (control of `haven-admin`). Closing it needs a
value signed by the auth service and verified by the agent, a separate decision.

**In-page prompt (#472).** When the window is closed the console shows a password
form instead of a text refusal: up front on the archive confirmation and set-password
pages, and as the 403 answer to a refused action. The form posts to `/auth/reauth` on
the admin host, which Caddy sends to the auth service after the `haven_auth` gate and
before `/verify-admin`, as for `/auth/admin-*`. The console never receives, logs or
stores the password. Its own `/auth/reauth` is a 404. The auth service's checks are
unchanged (Origin, session, rate limit, bcrypt), and so are the console's Origin and
CSRF checks, the freshness check on every `FRESH_PATHS` POST and the agent's check.
With script the prompt posts with `fetch` and keeps what was typed; without it the
form posts normally and the auth service redirects back. The refused action is not
replayed: the owner repeats it once the window is open.

### App credentials: reveal and reset

**Superseded on 2027-01-01** by [ADR-0016](0016-multi-user-login.md#amendment-2027-01-01--the-file-browser-has-no-password)
([#695](https://github.com/jimbobsyouruncle/haven/issues/695)): the file browser has no password, so the three operations below are
removed. The text stays until they are, and as the record of what ran.

Amendment of 2026-12-20 (owner decisions on #352, 2026-12-19 and 2026-12-20).
The owner confirmed the transport below at the pre-PR security stop on
2026-12-20 and accepted the limit of the agent's freshness check. No signed
freshness value is a prerequisite.

Three operations expose or set a secret. They take a persona
name and the literal app `files`. Any other app is refused. Since #492 none needs a
[password re-entry window](#password-re-entry); the admin session and the console's
Origin and CSRF checks gate them.

| Operation | What it does |
| --- | --- |
| `app_credential_reveal` | Reads `<persona>_data/.secrets/files-admin-password` and returns its value in the response. Refused unless the path is a root-owned `0600` regular file with one link, in a root-owned `0700` directory, with no symlink on the way, and its content is the expected password shape |
| `app_credential_set` | The owner types the password when FileBrowser is added (the console links to the form after the apply). Same steps as reset, with the typed value in place of a generated one, and the response holds no password. The value is 24 to 64 characters of `A-Za-z0-9_-`, the shape `provision-persona.sh` accepts for the record, and it is validated by the console and again by the agent. It travels in the request to the agent only, never in the declaration, the environment, an apply job or argv, and the audit line leaves it out |
| `app_credential_reset` | Generates a new password from the system CSPRNG, applies it, then replaces the root-only record. A persona created before #428 has no record yet, and this creates it |

**Reset and set.** The agent takes the apply lock, finds the persona's one running
`files` container by Compose labels, stages the new record beside the old one,
and runs `docker exec -i CONTAINER /home/filebrowser/filebrowser user set admin
--admin --password` with the password on the container process's standard input.
The password is never in an argument or an environment variable, so it is not in
`docker inspect`, `ps` or the process list. Only on success does the agent
rename the staged record over the old one, then run `provision-persona.sh
--declaration` so the persona-owned `files-config.yaml` carries the new
password. FileBrowser re-applies the configured password at each start, so a
config left on the old value would revert it. If FileBrowser rejects the
change, the staged record is removed and nothing changes.

**Transport and lifetime.** The value is returned only in the response to the
request that asked for it: root-only file, agent, Unix socket (`SO_PEERCRED`
checked), `haven-admin`, Caddy, TLS, browser. The console shows it in the
response to a `POST` (no redirect, so it is never in a URL, a job, a cookie or a
history entry) with `Cache-Control: no-store`. No job, job output, audit line,
log line or error message holds it. The agent and the console keep it in memory
only while the request runs and keep no copy. Python cannot wipe a string, so
the memory is released rather than cleared. It is not shown again without a new
re-entry.

**Audit.** One line when the request is accepted and one with its result: time,
interface, peer UID, client address, operation, persona and app. Never the value,
and none of the output of `docker` or the scripts.

**Limits.** The agent cannot verify the re-entry value (see above), so control
of `haven-admin` can ask for the password without the owner's password. That
control already grants every allowlisted operation; these two add the ability to
read, or to change, one app password per persona. The record is also readable
by the persona's own FileBrowser config (`0400`, persona UID) as #428 decided.
Reset changes only FileBrowser's `admin` user. It does not reveal or change any
other credential, and it does not read the FileBrowser database.

### Archiving a persona

Amendment of 2026-12-18 (owner decisions on #388, recorded in #402).

`archive_persona` takes a disabled persona out of service without deleting its
data. The request carries the persona name and the name the owner typed to
confirm it. The agent refuses the request unless both are equal and the
persona's declaration has an empty `PERSONA_APPS`. It then runs only
`persona-archive.sh PERSONA`, which repeats every check itself:

- It refuses an enabled persona, any running or paused container in the
  persona's Compose project, an invalid or reserved name, Canvas, a symlink or
  mount point in place of the data directory, a declaration that is not a
  root-controlled regular file, and an archive directory that already exists.
- It removes the project's stopped containers, the persona's route file
  (through `persona-routes.sh`), its network and the firewall rules
  `persona-firewall.py` installed for it.
- It moves `${HAVEN_DATA_DIR}/<persona>_data` and the declaration into a new
  root-owned `0700` directory,
  `${HAVEN_DATA_DIR}/persona-archive/<persona>-<UTC timestamp>/`. The data
  directory moves with one `rename` on the same filesystem; the move never
  falls back to copying. An encrypted persona's key file moves to
  `persona-keys/archived/<persona>-<UTC timestamp>.key` in the key store, as
  [ADR-0011](0011-persona-encryption-at-rest.md#delete-388) requires.
- It removes the `haven-<persona>` user and group only when they match what
  provisioning created and no process runs as them. Otherwise it leaves them
  and says so. The UID/GID reservation is always kept, so the IDs are never
  reused and a restore gets the same owner.
- It deletes no persona data. A rerun after a partial failure resumes the same
  archive and reports each step.

Restoring an archive is `scripts/persona-restore.sh`, documented in the
[persona guide](../../../persona-apps/GUIDE.md). It reverses the archive with
renames only and brings the persona back disabled. The console reaches it
through the operations in [Restoring an archive](#restoring-an-archive).

Deleting data is added by [Deleting a persona or an archive](#deleting-a-persona-or-an-archive).
Removing a persona from backups is added by
[Removing a persona from backups](#removing-a-persona-from-backups); the agent still never holds the
restic password or R2 credentials. Until that request is made and succeeds, backups still hold an
archived persona's data until retention expires.

### Starting a backup and reading the deploy log

Amendment of 2026-12-21 (owner approval on #429, split from #353). It lets the console
trigger two more things through the root agent, so it widens what a signed-in console
holder on an allowed network can do. Per-action password re-entry was dropped
(#492): the console's confirmation page is the intent check, and the usual Origin and
CSRF checks apply.

- `backup_run` is a write with **no field**. The agent runs exactly
  `systemctl --system start --no-block haven-backup-capture.service`, a fixed argument
  vector with a cleared environment (`PATH` and `LC_ALL` only) and no shell. No unit
  name, option or path comes from the request. That unit is the capture half of the
  system-mode backup (`backup/system/`): it runs as the unprivileged `haven-backup`
  account with no network and no credentials, and on success systemd starts the upload
  unit (`OnSuccess=`), which receives the R2 and repository credentials
  through `LoadCredential=`. Besides the backup units, only the secret manager's own
  `rotate-r2` reads and replaces the R2 pair ([ADR-0014](0014-secret-manager.md#r2-backup-token), #573). The agent can start
  that tool as a job (#622) but gets only its fixed result text. **The agent never reads, receives or passes a backup
  credential.** It does not start the per-user backup unit: in per-user mode, or when
  either system unit is not installed, it returns `unavailable` and starts nothing.
- **One run at a time.** Before starting, the agent asks systemd for the load and
  active state of both system units. It refuses with `busy` while either is
  `active`, `activating`, `reloading` or `deactivating`, which also covers the
  nightly run, and fails closed (`unavailable`/`busy`) on any answer it cannot parse.
  It also takes, without waiting, its own backup lock and the persona-change lock that
  `persona-reconcile.sh` shares, and returns `busy` if either is held, so a manual
  start cannot interleave with a persona change or a second request. Both locks are
  held only while the units are checked and the start is queued, not for the whole
  backup; a persona change that begins during a long backup overlaps it exactly as it
  does the nightly run.
- **Audit.** One line per request, written before the unit is started (fail closed):
  operation `backup_run`, no arguments, result `accepted`, or the refusal code. The
  run's own result is not in the audit log; it is in the backup log and journal and is
  shown by `backup_status`. A start that systemd then rejects is reported to the caller
  as `failed`.
- `deploy_log` is a read with one field, `sha`, which must match `[0-9a-f]{40}`. It
  reads `deploy/<sha>.log` under the deploy log directory (`$HAVEN_LOG_DIR/deploy`,
  resolved by the shared resolver), the run log the deploy unit writes. Every path
  component is opened `O_NOFOLLOW`; the log root and `deploy` directory must be owned
  by root and not group- or world-writable; the file must be a regular file with one
  link, owned by root and not group- or world-writable. Anything else is `unsafe`, a
  missing file is `not_found`, and no path appears in an answer. The agent reads at most
  the last 64 KiB, drops a partial first line, masks secret-shaped values with the
  `app_logs` rules plus credentials inside URLs and private-key headers, and returns at
  most 200 lines and 64 KiB. Masking is best-effort, so the output stays owner-only and
  is never stored; the audit line records the `sha` and the result, never log text.
  The console passes the commit it reads from `deploy_status` and masks and escapes
  every line again before showing it.
- **Not added:** no other unit, log or file can be started or read; no stop, restart,
  restore or prune of backups (removal from backups is only what [Removing a persona from backups](#removing-a-persona-from-backups) allows); no credential read; no new network egress or
  Docker access for the agent or the console. Starting a backup uploads what the
  nightly timer would upload to the repository the host already uses.
- **Residual risk (accepted by the owner on #429).** Anyone who controls
  `haven-admin`, or holds a valid `haven_auth` session and a live admin session from
  an allowed network, can start a backup (at most one at a time, a load and an upload of
  the usual size) and read the redacted tail of deploy logs. Backup capture may briefly
  pause some services while it copies data, as the nightly run does.

### Restoring an archive

Amendment of 2026-12-20 (owner request on #445, 2026-12-19; built in #445).

- `list_archives` is a read with no fields. It runs only
  `persona-restore.sh --list`, which reads the archive directory and prints one
  line per archive: name, persona, archived time, size and whether a key was
  archived. The agent parses those lines strictly and returns nothing else. No
  file contents, paths or secrets are read or returned.
- `restore_persona` is a write with one field, `archive`, which must match
  `<persona>-<UTC timestamp>` (`^[a-z][a-z0-9-]{0,25}-\d{8}T\d{6}Z$`) with a
  valid, non-reserved persona name. The agent refuses a name with any other
  character, an archive that is not a directory under
  `${HAVEN_DATA_DIR}/persona-archive/` (`not_found`) and a persona that
  already has a declaration (`conflict`). It then runs only
  `persona-restore.sh ARCHIVE_NAME` as a job under the apply lock. The script
  repeats its own checks, renames data back (never copies), runs
  `provision-persona.sh` and `--check`, and brings the persona back disabled.
  The owner re-enables it from the console.
- Restoring deletes nothing, so the owner decided that it needs the console's
  confirmation page and the usual Origin and CSRF checks, but **no password
  re-entry**. `restore_persona` is therefore not in `FRESH_OPS`. The residual
  risk is that a compromised console container could bring an archived
  persona back (disabled, with no app running) without the owner's password.
  It cannot read or change the data, and an archive is only moved.
- Deleting an archive is added by [Deleting a persona or an archive](#deleting-a-persona-or-an-archive).

### Deleting a persona or an archive

Amendment of 2026-12-21 (#410; owner decisions of 2026-12-18, 2026-12-19 and 2026-12-20 on #410,
#388, #418 and #492). This adds one operation, `delete_persona`, and one root script,
`scripts/persona-delete.sh`. The script belongs to lane D. By the owner's decision of 2026-12-20 it
ships in the lane E pull request of #410 as a one-off exception to the cross-lane allowance.

- **Amendment of 2026-12-21 (#505, owner request "All deletes should be a secure delete").**
  `delete_persona` has **one mode: secure**. The plain delete is removed everywhere: the script,
  the agent schema, the console and the guide. The `secure` field is dropped from the schema, so a
  request that carries `secure` (either value) or `mode` is refused as an unknown field
  (`bad_request`) before anything runs. The `--secure` flag is dropped from the script too, not kept as a
  no-op: the agent, script and console deploy together, and a flag that does nothing would hide a stale
  caller. `persona-delete.sh` takes exactly `--persona NAME` or `--archive NAME`, and its result line
  always says `mode=secure`. The same rule covers `persona-encrypt.sh PERSONA --remove-plaintext`
  (see [Persona encryption from the console](#persona-encryption-from-the-console)). Archiving
  (moving data into `persona-archive/`) is not a delete and is unchanged. The text below is the
  amended design.
- **Schema.** Exactly one of three forms, with no mode and no `secure` field:
  `persona` with `confirm` (the persona's name as the owner typed it); `archive` with
  `confirm_archive` (the archive name `<persona>-<UTC timestamp>` as typed); or `personas` with
  `confirms` (1 to 20 names, each once, one typed name per persona, as in
  [Bulk disable and archive](#bulk-disable-and-archive)). The typed value must equal the name
  entry for entry, or the whole request is refused and nothing runs. Names pass the existing
  validators: the persona rule (reserved names and `canvas` refused) and the archive-name rule
  (`^[a-z][a-z0-9-]{0,25}-\d{8}T\d{6}Z$`). A name with path characters, an unknown field or a
  mixed form is refused as `bad_request` or `invalid_field` before anything runs.
  Each form also accepts the optional boolean `remove_from_backups` ([#508](https://github.com/jimbobsyouruncle/haven/issues/508);
  see [Removing a persona from backups](#removing-a-persona-from-backups)); it is not one of the three forms' required fields.
- **Persona form.** The persona must have a declaration (`not_found` otherwise). An enabled
  persona is disabled first, in the same job, by the existing disable steps (provision,
  reconcile, routes). If any of them fails, the delete step never runs and nothing is deleted.
  The last step is `persona-delete.sh --persona PERSONA`, which runs
  `persona-archive.sh PERSONA` as its first action. If the archive step fails, nothing is deleted.
  The script then deletes only the archive that this run made. No archive step is offered
  between the owner's click and the delete.
- **Archive form.** The archive must be a real directory under
  `${HAVEN_DATA_DIR}/persona-archive/` (`not_found` otherwise). The step is
  `persona-delete.sh --archive ARCHIVE_NAME`. A persona with the same name may exist
  or not; the archive is not touched by it.
- **Bulk form.** The personas form is the persona form for each persona, run as one job in the
  order given. Every precondition is checked first under the lock, so one unknown persona or one
  mistyped name refuses the whole batch. After that a failed persona ends only its own step
  group; the job carries on with the others and reports each result. The argv of every step is
  the one the single form runs.
- **No arbitrary input.** Each step is a fixed argument vector run without a shell with a cleared
  environment: the script path, `--persona` or `--archive`, and the validated name.
  No path, option or command comes from the request.
- **What the script checks, all before it touches anything.** Root only. Strict name patterns.
  The target is a direct child of `${HAVEN_DATA_DIR}/persona-archive/`, a real directory (not a
  symlink) owned `root:root` with mode `0700`, whose `realpath` equals that path, on the same
  filesystem as `${HAVEN_DATA_DIR}`, with no `.archiving` marker. `${HAVEN_DATA_DIR}` and its
  ancestors are checked as in `persona-archive.sh`. Nothing in the tree may be a block or
  character device, a regular file with a hard link outside the archive, a mount point or on
  another device. Any failure refuses with nothing deleted. Symlinks, sockets and FIFOs are normal
  in persona data (Python virtual environments, `node_modules/.bin`, app sockets), so they are
  allowed: every delete step only unlinks them and never follows one (amended for #502, after
  the first owner check found the stricter rule refused a real persona).
- **Every delete is a secure delete.** An encrypted archive (a key file or an fscrypt policy) is
  crypto-erased as [ADR-0011](0011-persona-encryption-at-rest.md#delete-388) requires, by
  `persona-keys.py erase-archive` (key removed for all users and confirmed absent, key file
  deleted, ciphertext tree removed, `fstrim`), and the small leftover files (the summary and the
  declaration copy) are removed. If the crypto-erase fails, nothing else is deleted. An
  unencrypted archive has every regular file overwritten once (`shred -n 1 -z -u`, files only,
  never following a symlink or crossing a mount point), the tree removed, the filesystem
  synced and `fstrim` run on the data filesystem. A failed `fstrim` fails the job, saying the
  data is already deleted. No path runs a plain `rm` of persona data without the overwrite or the
  crypto-erase first. On flash storage the overwrite is **not a guarantee** (wear
  levelling): only crypto-erase is. Every delete page says what will happen for that persona
  or archive (crypto-erase when encrypted; overwrite, remove and trim when not) and says
  plainly that on flash only crypto-erase is a guarantee. The console and the persona guide say so.
- **Container logs.** The script records the persona's container IDs before the archive step.
  Afterwards it fails if any container of the Compose project `haven-persona-<persona>` remains
  or any `<docker root>/containers/<id>` directory is left. Docker's `local` log driver removes
  the log with the container, so this proves it. The script deletes no log itself.
- **Backups and credentials.** The agent and script delete no backup and read no restic or R2
  credential. The console, the job page and the guide state that backups still hold the data
  until retention expires unless the owner also requests removal from backups
  ([Removing a persona from backups](#removing-a-persona-from-backups)). Crypto-erase
  covers this host's storage, not R2 snapshots (ADR-0011).
- **Confirmation and re-authentication.** The console shows a confirmation page for each delete
  with the typed name, no mode choice, what the delete will do for that persona or archive, the
  backup caveat and the flash caveat. By the owner's decision of 2026-12-20 ([#492](https://github.com/jimbobsyouruncle/haven/issues/492))
  there is **no password re-entry**: the admin session, the exact `Origin`, the CSRF token and the
  typed name are the checks. `delete_persona` is not in `FRESH_OPS`. The accepted risk is the one
  recorded under [Password re-entry](#password-re-entry), and this amendment adds no exposure beyond it.
- **Audit.** One line per persona or archive when the request is accepted and one when the job
  ends, with the operation, the name, the typed name and the result. No
  secret, key material or file content is in any line. The script prints one result line:
  archive name, `mode=secure` and whether the erase was `crypto` or `shred`.
- **Enforcement stays outside the console.** The console and the agent hold no Docker socket
  access to the data directory and no new privilege. The root script is the only code that
  deletes, and it is reachable only through the allowlisted operation.

### Removing a persona from backups

Amendment of 2026-12-21 (#507; owner request of 2026-12-21: "all deletes should include an option
checkbox to delete from backup as well"). This reverses the 2026-12-18 decision on #410 that backup
removal stays an owner-run CLI step with no checkbox. It implements the checkbox the owner chose on
2026-12-18 (`restic rewrite` and `prune`). The console half is #508; this amendment and its backup-lane
half (#507) come first.

- **The agent still never reads backup credentials.** The agent may *request* removal of named
  personas from backups. It writes a request file and starts one root-owned systemd unit,
  `haven-backup-forget.service`. The unit loads the restic password and the R2 keys itself with
  `LoadCredential=`, as the nightly upload unit does, and runs `backup/backup.sh --forget-personas`.
  The agent, the console and every container hold no restic password, R2 key or repository URL, and
  the unit's output and the result file contain none.
- **Request.** `${HAVEN_WORK_DIR}/forget-request` (`/var/lib/haven-backup/forget-request` in system
  mode) is a root-owned regular file with no group or other write bit, holding one persona name per
  line (1 to 20 names, each once, each passing the persona-name rule, `canvas` and reserved names
  refused). The script refuses a symlink, a file not owned by root, a writable-by-others file or any
  other line, and deletes the file when it has read it. The capture unit runs as the backup account and
  cannot create a root-owned file, so it cannot trigger a removal. Names never pass through a shell
  string, an option or a unit-instance name.
- **What it removes.** For the named personas only, `restic rewrite --forget` with one `--exclude` per
  persona for the captured tree (`/**/files/personas/<persona>`), limited to this host's `haven` and
  `hybrid-ai` snapshots, then `restic prune`. Snapshots hold no archive directory (the archive is not
  captured), so no archive path is excluded. Snapshots keep the persona's name and UID/GID in
  `env/persona-identities`, which holds no data; the console says so. The script refuses a persona whose
  `${HAVEN_DATA_DIR}/<persona>_data` still exists, as a second check after the agent's own (live
  personas are never removed from backups).
- **Concurrency.** The unit never runs alongside the nightly backup. It refuses (result `busy`) while
  the capture, upload or check unit is active, and restic's own exclusive repository lock is the second
  guard: if a backup holds the repository, restic refuses and the result is `busy`. A second removal
  holds a private lock and is refused the same way. A refusal changes nothing and can be retried.
- **Object Lock and denied deletes.** If the bucket uses R2 Object Lock or the token cannot delete, the
  rewrite or prune fails. The script then exits with a distinct code (4) and the result `blocked by Object
  Lock`: the data stays in R2 until its lock expires and the owner runs the persona guide's steps from the
  trusted retention machine. A failed or blocked removal never undoes the delete on the Pi. The script
  fails closed: any unexpected state, unreadable credential or unknown failure is a failed result, never
  a success.
- **Result file.** `${HAVEN_WORK_DIR}/forget-result` records the time, the exit code and, per persona,
  `removed`, `blocked_object_lock`, `busy` or `failed` with a fixed reason code. It holds no credential,
  URL, path or restic output, and the agent parses it strictly. Doctor shows the last result.
- **Accepted risk and trust consequence.** Anyone who can make the agent write the request file and start
  the unit can destroy a named persona's history in R2 on a token that can delete. That token already
  exists for nightly retention, and the Object Lock hardening in the backup README removes this power
  from the Pi as before. The confirmation, session, Origin, CSRF and typed-name checks that guard
  `delete_persona` guard the request (defined in #508). The unit grants the backup account no new
  capability.
- **Console request (#508; owner request of 2026-12-21).** `delete_persona` takes one more optional field,
  `remove_from_backups`, a JSON boolean (absent means `false`; any other type is refused as `invalid_field`).
  It is allowed with each of the four forms (`persona`, `archive`, `personas`, `archives`) and changes nothing
  else about them: the typed names, the Origin and CSRF checks, the fixed delete argv and the audit of the
  delete are the same, and `scripts/persona-delete.sh` is unchanged. Every delete form in the console has an
  **unchecked** "Also remove from backups" checkbox.
  - **When it runs.** Only after the persona-change lock is released and only for a persona whose Pi delete
    **succeeded** in this job. One request covers the whole batch: the personas (an archive's persona, once each)
    are written to the request file and `haven-backup-forget.service` is started **once**. A persona whose delete
    failed is `skipped` with reason `delete_failed` and is never requested.
  - **How the request is written.** The agent opens `${HAVEN_WORK_DIR}` (`/var/lib/haven-backup`) with
    `O_NOFOLLOW|O_DIRECTORY`, refuses a directory that is not a directory or is writable by others, and refuses
    to write while a request file already exists or the unit is active (`busy`). It creates a temporary file
    with `O_EXCL|O_NOFOLLOW`, sets it to `root:haven-backup`, `0640`, writes the names one per line, syncs,
    and renames it to `forget-request` inside that directory (a rename replaces a planted symlink, it never
    follows one). It first checks that `${HAVEN_DATA_DIR}/<persona>_data` is absent for each persona (a persona that
    is present is `skipped`, reason `persona_present`) and removes the old result file. The start is the fixed argv
    `systemctl --system start haven-backup-forget.service`, no shell, cleared environment, no field from the request.
    The agent never reads the R2 keys, the repository URL or the restic password: the unit loads them itself.
  - **Reading the result.** The agent reads only `forget-result`, opened with `O_NOFOLLOW`, a regular file of at
    most 4 KiB, ASCII, and parses it strictly: one header line `time=<UTC> exit=<n>` then exactly one
    `persona=<name> status=<removed|blocked_object_lock|busy|failed> reason=<code>` line for each requested
    persona (or the single `request=refused` line), nothing else. The exit code and the statuses must agree
    (`0` removed, `4` blocked, `75` busy, `1` or `2` failed) and the time must be recent. A missing, stale, oversized
    or malformed file is `failed` with reason `result_unreadable`. Nothing from it except those fixed words and
    the bounded reason code reaches the job record.
  - **A backup problem never fails the delete.** The job's state and each persona's delete result depend only on
    the Pi delete. The backup outcome is a separate per-persona record on the job: `removed`, `blocked` (Object
    Lock or a token that cannot delete; the console links the persona guide's steps), `busy`, `failed` or
    `skipped`. The job stays `running` until the backup phase ends, because the console shows it.
  - **Audit.** Besides the lines `delete_persona` already writes, each persona that is requested gets one line
    before the request file is written and one with its backup outcome, with the same `job` id. A request is not
    written if its line cannot be written.
  - **Residual risk.** A console holder who passes the existing delete checks and ticks the box can destroy a
    deleted persona's history in R2, as the accepted-risk bullet above records. The box adds no new reach: it
    cannot name a path, a snapshot or a persona that is still present on the Pi.

### Bulk disable and archive

Amendment of 2026-12-20 (#478, on the owner's request of the same day). This changes the
allowlist's schema for two existing operations. It adds no operation and no script.

- **Schema.** `disable_persona` takes either `persona` or `personas`. `archive_persona` takes
  either `persona` with `confirm`, or `personas` with `confirms`. Giving both forms, or a
  field of the other form, is refused as `bad_request`.
- **Bounds.** `personas` and `confirms` are lists of 1 to 20 names. Each name passes the
  single-persona rule (`valid_persona`; `confirms` entries the `confirm` rule), so a reserved
  name or one with path characters is refused. A duplicate is refused. `confirms` must equal
  `personas` entry for entry, or the whole request is refused: no persona is touched.
- **One job.** The persona-change lock allows one job at a time, so a batch is one job with
  one step group per persona, run in the order given. The agent checks every persona's
  precondition under the lock before it stages or runs anything: an unknown persona, an
  enabled persona for archive, or a disabled one for disable refuses the whole batch. After
  that, a failed step ends only its own persona's group. The job goes on with the next
  persona, marks that persona's later steps `skipped`, and reports a result for each persona.
  The argv of every step is the one the single-persona form runs.
- **Audit.** One line per persona when the request is accepted and one when the job ends,
  with that persona's own result.
- **Password re-entry.** A request with `personas` needs no re-entry window. The owner decided
  on 2026-12-20 ([#492](https://github.com/jimbobsyouruncle/haven/issues/492)) that the typed
  names are the intent check, and #478 records that rule for bulk archive. Until #492 lands,
  the single form keeps its check, so a batch of one passes where the single form needs the
  window. That gap closes when #492 empties `FRESH_OPS`. It is the owner's recorded decision,
  not a new exposure beyond it.
- **Console.** The Personas table posts a plain `GET` form to `/bulk`, which lists each
  selected persona after re-checking it against `list`, and asks for one typed name per
  persona on archive. Delete is added by #410; see
  [Deleting a persona or an archive](#deleting-a-persona-or-an-archive).

### Archiving a running persona

Amendment of 2026-12-21 (#518, owner request of the same day: "choosing archive on a running persona
should disable and archive it, similar to delete disabling and deleting it"). This changes the
preconditions of one existing operation. It adds no operation, no script, no field, no socket and no
egress, and `persona-archive.sh` is unchanged: it still refuses an enabled persona, because the agent
disables the persona before it runs.

- **Single and list forms.** `archive_persona` with `persona` and with `personas` accept an enabled
  persona. The agent no longer refuses it as `conflict`. The plan for an enabled persona is the
  disable steps `disable_persona` runs (`provision`, `reconcile`, `routes`), then the one archive step,
  all in one job under the persona-change lock, as `delete_persona` does ([#410](https://github.com/jimbobsyouruncle/haven/issues/410)).
- **Failed disable.** If any disable step of a persona fails, that persona's archive step never runs
  (`skipped`) and the persona is left as the failed step left it, never half-archived. In a batch the
  failure ends only that persona's group. The others go on, and the job reports a result for each persona.
- **Preconditions and audit.** The batch checks every persona under the lock before it stages or runs
  anything, as before. An unknown persona still refuses the whole batch. Audit lines are unchanged: one per
  persona when accepted and one when the job ends.
- **Intent check.** The typed name stays the intent check, entry for entry, with CSRF and Origin as
  before. Nothing else is loosened: every check of [Archiving a persona](#archiving-a-persona) and of
  `persona-archive.sh` stays, and the archive still deletes no data. There is no `remove_from_backups`
  option on archive.
- **Console.** The Archive button appears on an enabled persona's Danger zone and in the Personas bulk bar
  for running personas. The confirmation says its apps stop first and nothing is deleted. The "disable it
  first" exclusion for archive is removed. Nothing else is excluded.

### Bulk rehydrate and delete of archives

Amendment of 2026-12-21 (#506, owner request of the same day: "a multi select to delete archives or
rehydrate archives on the archive page"). This changes the allowlist's schema for two existing operations
and follows [Bulk disable and archive](#bulk-disable-and-archive). It adds no operation and no script, and
`persona-restore.sh` and `persona-delete.sh` are unchanged.

- **Schema.** `restore_persona` takes exactly one of `archive` or `archives`. The archive form of
  `delete_persona` gains a bulk form: `archives` with `confirm_archives`, beside the existing `archive`
  with `confirm_archive`. Giving two forms, a field of another form or an incomplete form is refused as
  `bad_request`. There is still no mode and no `secure` field (#505).
- **Bounds.** `archives` and `confirm_archives` are lists of 1 to 20 archive names. Each name passes the
  archive-name rule (`^[a-z][a-z0-9-]{0,25}-\d{8}T\d{6}Z$`, persona not reserved), so a name with path
  characters is refused. A duplicate is refused. `confirm_archives` must equal `archives` entry for entry,
  or the whole request is refused and nothing runs.
- **One job.** A batch is one job under the persona-change lock, with one step group per archive in the
  order given and steps named `<archive>/<step>`. The agent checks every archive's precondition under the
  lock before it runs anything, with the same checks as the single form: an unknown archive (`not_found`)
  or, for restore, a persona that already has a declaration (`conflict`) refuses the whole batch. For
  restore, two archives of the same persona in one batch are also a `conflict`, because the second would
  find the name in use. After that, a failed step ends only its own archive's group: the job goes on, marks
  that archive's later steps `skipped` and reports a result for each archive. The argv of every step is the
  one the single form runs (`persona-restore.sh ARCHIVE_NAME` or `persona-delete.sh --archive ARCHIVE_NAME`).
- **Audit.** One line per archive when the request is accepted and one when the job ends, with that
  archive's own result and, for delete, its typed name.
- **Confirmation and re-authentication.** Unchanged in kind. Restore deletes nothing, so its batch has one
  confirm button, the usual session, Origin and CSRF checks and no typed name. Delete has one typed field per
  archive (the archive name), checked by the console and again by the agent: one mistyped field refuses the
  whole batch before anything runs. No password re-entry (#492); `restore_persona` and `delete_persona`
  stay out of `FRESH_OPS`. The batch adds no exposure beyond the single forms: each archive still needs
  its own typed name, so one request cannot delete anything the owner did not name.
- **Console.** The Archived personas page posts a plain `GET` form to a confirmation page. Rehydrate lists
  each archive whose persona name is in use, or whose persona has two selected archives, with the reason,
  and leaves it out. Delete shows the secure-delete wording for each archive and has no mode choice. A
  single-row Rehydrate and Delete permanently stay.

### Persona encryption from the console

Amendment of 2026-12-20 (owner request on #490; decision on #492; built in #490).
It builds on [ADR-0011](0011-persona-encryption-at-rest.md).

- `encryption_status` is a read with no fields. It returns fixed words only:
  whether `python3-cryptography` imports, whether the two boot units are
  enabled, whether the data filesystem is ext4 with the `encrypt` feature,
  whether the device key is programmed, whether the marker exists, and for each
  declared persona `encrypted`, `unencrypted`, `locked`, `inconsistent` or
  `none` (no data directory) and whether a `<persona>_data.plaintext` leftover
  exists. It never returns key material, tool output or paths beyond the
  persona name. The read-only tools it runs (`findmnt`, `dumpe2fs -h`,
  `systemctl is-enabled`, `persona-keys.py status` and `device`) are fixed
  argument vectors.
- `enable_persona_encryption` (no fields beyond the typed phrase) creates the
  root-owned `0644` marker with no content. It is refused unless every
  machine-checkable readiness item passes. The console lists the two owner
  checks the host cannot verify (scratch Pi 5 test, backup checks on real
  hardware, #389) and needs the typed phrase `encrypt new personas`. There is
  **no operation to remove the marker**: removing it while encrypted personas
  exist would leave them locked after a reboot.
- `encrypt_persona` (`persona`, typed `confirm`) runs only
  `persona-encrypt.sh PERSONA`, for a persona whose state is `unencrypted`
  while the marker exists. The persona's apps stop during the copy.
- `remove_persona_plaintext` (`persona`, typed `confirm`) runs only
  `persona-encrypt.sh PERSONA --remove-plaintext`, for a persona whose state is
  `encrypted` with its key present and whose `provision-persona.sh --check`
  passes. The script deletes exactly the schema-validated
  `<persona>_data.plaintext` as a secure delete (#505): it refuses a symlink, mount point, device
  file or file hard-linked from outside, and repeats the state and `--check` conditions, then
  overwrites every regular file once (`shred -n 1 -z -u`), removes the tree, syncs and runs
  `fstrim`. This is not a crypto-erase and on flash not a guarantee: data written before the
  migration may survive in flash cells, and the confirmation page says so. It is the first
  console operation that deletes persona data other than archive, so it needs the
  typed name, as #410 will.
- All four are audited with their validated arguments and result only, run
  under the apply lock one at a time, and need the console's Origin and CSRF
  checks. By the owner's decision of 2026-12-20 (#492) none of them needs
  password re-entry: they are not in `FRESH_OPS`. The residual risk is that a
  compromised console container could enable encryption for new personas,
  encrypt a persona (stopping its apps during the copy) or delete a persona's
  plaintext leftover without the owner's password. It cannot read or change
  encrypted data, and the leftover is a copy of data that the encrypted
  directory already holds and `--check` has verified.
- `tune2fs -O encrypt` and the OTP key stay owner-only host steps. The agent has
  no operation, argument or script for either (ADR-0011).

### Admin session and cookie impersonation

Amendment of 2026-12-19 (owner decision on #414, built in #425). It replaces the
risk the owner accepted on 2026-12-16, that anyone with a stolen `haven_auth`
cookie on an allowed network could act as the owner. `haven_auth` is
`Domain=<TLS_DOMAIN>`, `SameSite=Lax` and lives a day, so every subdomain
receives it.

| Control | Setting |
| --- | --- |
| Admin cookie | `__Host-haven_admin`: no `Domain` (host-only, enforced by the prefix), `Path=/`, `Secure`, `HttpOnly`, `SameSite=Strict`. Only `admin.<TLS_DOMAIN>` receives it |
| Limits | `HAVEN_AUTH_ADMIN_MAX_AGE` 8 h absolute and `HAVEN_AUTH_ADMIN_IDLE` 30 min idle, defaults, both settable. Never past the `haven_auth` session it is bound to |
| Issue | `GET /auth/admin-session`, answered only for `Host: admin.<TLS_DOMAIN>`, needs a valid `haven_auth` and an open password re-entry window, so the password is asked at sign-in (and again after the session ends). A stolen `haven_auth` cannot mint the cookie without the password. No other host receives a `Set-Cookie` from it |
| Gate | The admin Caddy route calls `/verify-admin`: `haven_auth` and a live admin session, or it redirects to issue one. Caddy strips the admin cookie before the console |
| Value | A random id with an HMAC under a key derived from `HAVEN_AUTH_COOKIE_SECRET` with its own label, so `haven_auth` signatures are never valid for it. Constant-time comparison |
| State | In the auth service's memory, bound to the hash of the issuing `haven_auth` value. Logout (`POST /auth/admin-logout`, exact admin `Origin`), a new Haven login, either limit or a restart ends it, and an ended value cannot be replayed |
| Destructive and credential actions | Need no further password (owner decision of 2026-12-20, #492). They rely on this session and the typed persona name; see [Password re-entry](#password-re-entry) for the accepted risk |

What this does not stop: an attacker who holds `haven_auth` and the owner's
password, or who controls `haven-admin`, `haven-auth` or the owner's browser.
Anyone able to read the admin cookie from the owner's browser (it is `HttpOnly`,
so not from page script) can use it until a limit ends it, from an allowed
network only. The `trusted_only` allowlist and the CSRF and Origin checks above
are unchanged.

**Passkeys are deferred.** WebAuthn would replace the password proof and bind
the session to a device. The owner parked it in
[#426](https://github.com/jimbobsyouruncle/haven/issues/426). It is not part of
epic #345.

### Status page data source

Amendment of 2026-12-20 (#440, owner rescope: a Status page replaces the
Dashboard). The console's Status page shows what `status.<TLS_DOMAIN>` shows. The
console reads it from the status service over the network instead of through the
agent.

- **Network.** The `status` service joins `admin-net` in the admin overlay. The
  console's only network peers become Caddy and the status service. The
  console reads `GET http://status:8088/status/full` (the JSON the status
  service has already redacted) and posts `POST /status/diagnostic`, nothing
  else. No other route, method or service is added, there is still no Docker
  socket in the console, and `admin-net` stays `internal`, so there is still no
  route off the host.
- **Console side.** One `GET` per page load with a 3 second timeout and a 1 MiB
  cap, over a plain `http.client` connection (no redirects, no proxy
  settings). The reply is untrusted: every value is type-checked, length-capped,
  passed through the console's existing masking and HTML-escaped. A timeout,
  refusal, bad status code, oversize or malformed reply shows a "Status
  unavailable" section with a fixed reason and never the service's own text.
- **Diagnostic download.** A console `POST /diagnostic` needs the exact
  `Origin` and the CSRF token, like every other console `POST`. The console then
  posts to the status service and returns the file with `Cache-Control:
  no-store` and a filename it chooses. The bundle holds the same content the
  status page shows (services, checks, jobs, recent errors and log tails) and is
  masked again by the console. It needs no password re-entry because it changes
  nothing and exposes nothing the page does not.
- **What this adds to the trust boundary.** The status service is reachable from
  the console, and the console's port is now reachable from the status service,
  as it already is from Caddy. Docker network membership gives no per-port
  control, so without more the status service could send requests that skip
  Caddy's login, admin-session and re-entry checks, because it could forge the
  headers Caddy sets. The Origin and CSRF checks do not stop a caller that
  controls both sides.
- **Source pin (owner decision on #440, 2026-12-20).** `admin-net` has a fixed
  IPv4 subnet (`172.28.250.0/28`, IPv6 off) and Caddy a fixed address on it
  (`.2`). The console is given that address (`HAVEN_ADMIN_PROXY_ADDR`) and
  answers a request only when its TCP peer is exactly that address. Any other
  peer, including the status container, gets a fixed `403 Forbidden` with no
  detail before the request is parsed further, and only the method, path and
  status are logged, as before. The one exception is the container's own
  healthcheck, `GET /healthz` from loopback. A missing or invalid address stops
  the console at start, and a server built without one refuses every peer. The
  status container runs with `cap_drop: ALL` and no `cap_add`, so it has neither
  `NET_RAW` nor `NET_ADMIN` and cannot forge Caddy's address. The Compose test
  asserts the subnet, Caddy's address, the capability drop and the admin-net
  members.
- **Residual risk.** The status container already holds the Docker socket, which
  is host-equivalent, so compromising it already compromises the host. The pin
  removes the direct route to the console; it does not make the status service
  less privileged. Anything that can run as root on the host, or reach the
  Docker API, can still reach the console as Caddy. The owner accepted this risk
  on #440.
- **Rollback.** Remove the overlay's `status` network entry. The console's Status
  page then shows "Status unavailable". `status.<TLS_DOMAIN>` is unchanged by
  this amendment.

### Concurrency and audit

One write operation runs at a time. The agent and `persona-reconcile.sh` share
one exclusive host lock. The agent tries it without waiting and returns `busy`
if it is held. The deploy-time reconcile waits for it. Read operations take no
lock.

The agent appends one JSON line per request to a root-owned `0600` log under
`${HAVEN_DATA_DIR}`. Each line records the time, the interface (`cli`, `web`,
later `matrix`), the caller's peer UID, the client address forwarded by Caddy,
the operation, the validated arguments and the result. It never records
secrets, request bodies beyond validated fields, log output or doctor output.
Restic backup must cover the log; the child issue that adds it verifies this.

### Matrix

The agent API is the only entry point for any later interface. A future Matrix
bot must use this socket and allowlist, with its own peer identity added by an
amendment. That bot needs its own ADR and security review. This ADR does not
authorize it.

### Out of scope

The console must not do any of the following:

- delete persona data, storage or backups, except the plaintext leftover of an
  encrypted persona (`remove_persona_plaintext`) and what `delete_persona` removes: a persona's
  own archive, never a backup;
- remove a persona identity other than through `archive_persona`;
- run arbitrary images, commands, mounts, ports or unreviewed apps;
- create human accounts, RBAC or OIDC for Haven itself. Accounts on the Matrix server are allowed (see
  [Matrix server operations](#matrix-server-operations)); they give no access to Haven;
- read or edit host secrets, `.env` files or credentials;
- change firewall rules other than through `PERSONA_INTERNET` and
  `archive_persona`;
- change Haven core services or deployments, except restarting the Matrix server.

A universal frontend is still out. The console links to the existing
`<persona>-<app>.<TLS_DOMAIN>` routes. It does not proxy apps.


### Secret manager operations

Five operations from [ADR-0014](0014-secret-manager.md) ([#571](https://github.com/jimbobsyouruncle/haven/issues/571)), and two from
[#622](https://github.com/jimbobsyouruncle/haven/issues/622): `key_reminder_done` and `cloudflare_rotate`. [#625](https://github.com/jimbobsyouruncle/haven/issues/625) adds `secrets_check` (a read) and `rotate_all_keys`; see [ADR-0014](0014-secret-manager.md#key-health-check-and-emergency-rotation).
[#651](https://github.com/jimbobsyouruncle/haven/issues/651) adds `secrets_test`.
They use the admin session and the console's exact `Origin` and CSRF checks, and need no re-entry window.
A pasted secret value is the one input that must reach the root-only tool: it travels in the form body to
the console, in the agent request, and on a pipe to `scripts/haven-secrets.py`. It is never in a URL, a
job, an argument, the environment, an audit line, a log or a response. The console process holds a pasted value in
memory while it forwards it, so a compromised console could capture a key at paste time (accepted by the owner, #571;
the CLI hidden prompt avoids it). The console cannot read a stored
value back.

| Operation | Kind | Fields | What it does |
| --- | --- | --- | --- |
| `secrets_list` | read | none | Runs `haven-secrets.py list --json` and rebuilds each row from fixed fields: names, provider, where used, state, last and next rotation, last result, and the Keys to renew section. It also names the Hermes personas whose key Haven does not manage yet. The status service and the public status API get none of it |
| `secret_set` | secrets | `secret` (`openrouter-management`), `value` (`sk-or-...`) | Passes the value to `set-management openrouter` on standard input. The provider must accept it before it is stored. Returns `{"stored": true}` and nothing else. The audit `args` leave `value` out |
| `secret_rotate` | write (job) | `persona`, `mode` (`rotate` or `create`), `take_over`, optional `target` (`canvas`, #600; also on `secret_policy_set`) | One step, `haven-secrets.py rotate\|create PERSONA [--app canvas] [--take-over]`, with the agent's apply lock handed down. `create` with `take_over` is **Manage this key** for a hand-entered key. Refused unless the persona has Hermes and the management key is stored |
| `secret_policy_set` | secrets | `persona`, any of `interval_days` (7 to 365), `hour` (0 to 23), `limit` (1 to 500), `auto` | Runs `policy`. Whole numbers and a boolean only; out-of-range values are refused. A new limit applies at the next rotation |
| `key_reminder_set` | secrets | `name`, and `use` with `date` (`YYYY-MM-DD`), or `name` alone to remove | Stores a tracked key's name, use and renew-by date, never a value. Text shaped like a key is refused by the console, the agent and the tool |
| `key_reminder_done` | secrets | `name` | Runs `reminder-done NAME`, which sets a repeating reminder's next date. Any other reminder is refused |
| `cloudflare_rotate` | write (job) | `key` (`dns` or `r2`) | One step, `haven-secrets.py rotate-dns` or `rotate-r2` with no argument, with the agent's apply lock handed down. Refused for a key Haven does not manage yet or whose rotation waits. No permission, zone, bucket or take-over field exists ([ADR-0014](0014-secret-manager.md#cloudflare-keys-in-the-console)) |
| `secrets_test` | write (job) | none | `haven-secrets.py test-keys`: asks each key's own provider, read-only, whether it works. One at a time on its own lock, not the persona apply lock. The tool's output is dropped; `secrets_list` reads the results, rebuilt from fixed fields, names and links |

**Persona lifecycle.** When the management key is stored, creating a persona with Hermes and the Internet
adds a final `key_create` step, archive adds `key_disable`, restore adds `key_enable`, and a delete adds
`key_delete` (for an archive, only when it is the last archive of a persona with no declaration). A key step
that fails is shown on the job and never fails the persona operation.

### Matrix server operations

*Amendment of 2026-12-28, with the `matrix_profile` operations added on 2026-12-29; each in effect with the owner's merge. The `matrix_profile*` and `matrix_cleanups` operations are built
([#632](https://github.com/jimbobsyouruncle/haven/issues/632): the profile ones are merged and deployed). The server, account, device
and group operations and `matrix_restart` are built ([#646](https://github.com/jimbobsyouruncle/haven/issues/646)). `matrix_phone` was removed with
them: the page takes the same from `matrix_accounts`. On 2026-12-29 the owner approved restarting a server that does not answer.* [ADR-0015](0015-matrix-chat.md#managing-the-server-from-the-console)
says what the Matrix section offers, what it leaves out, and the risk the owner accepts.

Every operation runs one root tool with a fixed argument vector. That tool alone holds the Matrix admin token and
calls the server. Account names are checked by the console, the agent and the tool. The usual `Origin` and CSRF checks apply, with no re-entry window.

| Operation | Kind | Fields | Rule |
| --- | --- | --- | --- |
| `matrix_status`, `matrix_accounts`, `matrix_groups` | read | none | Rebuilt from fixed fields. No token, password or message. Names people chose are untrusted text: bounded and escaped |
| `matrix_devices` | read | `account` | Name and last use of each device; no network address |
| `matrix_account_create` | secret | `account`, `display_name`, optional `password` | Refused if the name exists, was removed, or belongs to a persona or the service account |
| `matrix_password_reset` | secret | `account`, optional `password` | Signs out every device |
| `matrix_account_update` | write | `account`, and `display_name`, `enabled` or `owner` | The owner's account cannot be disabled |
| `matrix_device_remove` | write | `account`, `device` or all | Signs that device out |
| `matrix_account_remove` | write | `account`, `confirm` | Typed name. Permanent. Refused for the owner's account |
| `matrix_group_create` | write | `name`, `admin`, `members` | At most 20 members |
| `matrix_group_members` | write | `group`, `add` or `remove` | Only groups made by Haven |
| `matrix_group_delete` | write | `group`, `confirm` | Typed name. Permanent. Shown as done only when the server confirms it |
| `matrix_profiles` | read | optional `persona` | Each persona's Hermes profiles with their account and state. Profile names are checked and bounded. A persona that cannot be read gets a fixed state word and hides no other |
| `matrix_cleanups` | read | none | Unfinished cleanups, locks and unlocks from `matrix-cleanup.py list`: account name, what is open and a fixed reason word |
| `matrix_profile_connect` | write | `persona`, `profile`, `account`, `restart` | Encrypted personas with Hermes only. Adds the account, or connects it again. `restart` accepts that Hermes restarts |
| `matrix_profile_code` | secret | `persona`, `profile`, optional `pair_again` | Makes a new one-time code and returns it once. Any earlier pin stops working, so a profile that reports itself paired is refused without `pair_again` (a safeguard against a mistaken press, not a security control) |
| `matrix_profile_disconnect` | write | `persona`, `profile`, `restart` | Signs out and locks the account. Keeps the chat |
| `matrix_profile_remove` | write | `persona`, `profile`, `confirm_account`, `restart` | Typed account name. Purges the account's room, files and keys. Shown as unfinished until the server confirms it |
| `matrix_restart` | write | none | Runs `matrix-server.sh start`. Allowed for a server that is unhealthy, stopped or not answering (owner decision of 2026-12-29). The agent first refuses unless Matrix is on and `status` shows its directory `encrypted`: the script itself would unlock a locked one |

- Only the `matrix_profile_*` operations change a persona's account or room, and nothing here changes the service account.
- A password or one-time code is returned only in the response to the request that set it, as for [App credentials](#app-credentials-reveal-and-reset).
  It is never in an argument, the environment, a job, a log or an audit line. Audit lines hold account names and room IDs, not display or group names.
- If Matrix is off, locked or not answering, the page says which, and every change is refused, except a restart of a server that does not answer.
- One Matrix change runs at a time. An interrupted group change is finished or undone by the next run, so the service
  account never stays in a group.

## Consequences and verification

*The list below is the 2026-12-16 plan, kept as written. See [Implementation status](#implementation-status-2026-12-22-556) for what has been shown.*

The CLI path stays as it is. Removing the console and the agent unit leaves
declarations in the same format and Haven working without them. Each child
issue proves its own part before merge, with offline tests at least:

- the agent refuses unknown operations, extra fields, invalid names and callers
  other than UID 0 and the admin UID;
- state changes are refused without the exact `Origin` or a valid CSRF token;
- a held lock returns `busy`;
- audit lines contain no secret-shaped values;
- `archive_persona` refuses a mistyped confirmation and a name with path characters, and runs only
  `persona-archive.sh PERSONA` after, for an enabled persona, the disable steps (#518); it runs no archive step
  when the disable of that persona fails;
- `delete_persona` refuses a mistyped name, a name with path characters, a reserved name, an unknown
  persona or archive, a mixed or oversized form and a batch with one mistyped name; runs only
  `persona-delete.sh` with a fixed argument vector; runs no delete step when the disable step of an
  enabled persona fails; and `persona-delete.sh` refuses a device file, a hard link to a file outside
  the archive, a mount point and an archive that is still being written, deletes symlinks, sockets and
  FIFOs without following them or touching their targets, overwrites files before unlinking them
  for an unencrypted archive (every delete is secure), refuses the removed `--secure` flag and any `mode`
  or `secure` request field, and checks that no container log is left;
- `restore_persona` refuses a name with path characters, an unknown archive and
  a persona name already in use, and runs only `persona-restore.sh ARCHIVE_NAME`;
- `backup_run` refuses any field, a held persona-change or backup lock, a running capture or upload unit
  and a host without the system units, starts only the fixed capture unit, and writes one audit line
  before it starts; `deploy_log` refuses an invalid SHA, a symlink, a non-regular, hard-linked,
  non-root-owned or group- or world-writable file or directory, never returns more than 200 lines and
  64 KiB, masks secret-shaped values, and never puts log text in the audit log;
- each persona encryption operation refuses unknown fields, invalid or reserved
  names, a wrong typed name and a wrong state, and runs only its fixed argument
  vector.

Runtime verification after deployment must show the following:
`haven-admin` runs without the Docker socket, secrets or capabilities; a
persona container cannot reach the admin route or the socket; an
unauthenticated or off-network request is refused. Doctor provides diagnostics,
not security assurance.

## Implementation status (2026-12-22, #556)

Facts only; no decision above changes.

| Stage | What is true |
| --- | --- |
| Implemented (source, merged) | Every child of epic #345 is closed (the epic closed 2026-12-21): the agent (#347, PR #373), console (#348, PR #380), create and edit (#349), lifecycle (#350), archive (#388, #402), delete and secure delete (#410, #505), removal from backups (#507, #508), backup start and deploy log (#429), encryption page (#490), mandatory encryption (#504, PR #512), admin-only session (#414, #425), no per-action re-entry (#492), bulk actions (#478, #506), status page in the console (#440). `status.<TLS_DOMAIN>` is now only a small health API ([#479](https://github.com/jimbobsyouruncle/haven/issues/479), PR #496); the full status JSON is reached only by the console on the internal network. |
| Deployed | Console and agent are deployed on Jarvis by the normal owner-merge deploy (#378, #384). |
| Verified | Owner acceptance on Jarvis, 2026-12-21, on #345: create, switch and open apps; change apps, toggle internet, restart and disable; doctor and backup status from the console (console run 100 passed, 0 warnings, 0 failures); audit log checked (mode 600 root, every operation logged, no secrets in arguments); delete verified (#410, fix #502 and PR #503). `doctor.sh` on 2026-12-22: 99 passed, 0 warnings, 0 failures, with the admin console reported running and healthy and signed-out `admin.<TLS_DOMAIN>` sent to the Haven login. #479 owner checks (2026-12-21): the status and hub URLs land on the console pages; `/status/api` shows names and states only. |
| Unproven | The runtime verification list below (the console runs without the Docker socket, secrets or capabilities; a persona container cannot reach the admin route or socket; an off-network request is refused) is not recorded as a separate on-host check. Doctor is diagnostics, not security assurance. #479: `/status/full` signed out answers 302 to the login (the login gate runs before the 404), and signed in it is a 404; the owner accepted this. Passkeys are parked ([#426](https://github.com/jimbobsyouruncle/haven/issues/426), now under [#514](https://github.com/jimbobsyouruncle/haven/issues/514)); the single-password login risk stays accepted. The owner-check item "any task that still needed SSH is listed" on #345 was left unticked. |
