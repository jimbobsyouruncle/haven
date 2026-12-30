# ADR-0014 — Secret manager in the admin console

**Status:** Approved by the owner's merge of the pull request that carries part 1 of the
[delivery](#delivery) ([#570](https://github.com/jimbobsyouruncle/haven/issues/570)); it was proposed on
2026-12-22. The direction is the owner's decision of 2026-12-22: rotate credentials in the existing env
files, restart the affected container when needed, and build the secret manager into the admin console
instead of adding a vault product or a key broker. The same day the owner chose OpenRouter **and**
Cloudflare as the providers Haven manages, with their management keys on the Pi, and asked for a Status
page section on manual keys nearing expiry. **Implementation:** parts 1 (store, tool, OpenRouter provider, launcher restart,
rotation with rollback) and 2 (the agent operations, Secrets page, persona lifecycle hooks, Keys to renew)
are merged ([#570](https://github.com/jimbobsyouruncle/haven/issues/570),
[#571](https://github.com/jimbobsyouruncle/haven/issues/571), both closed). Of part 3, the timer and the doctor
checks are source ([#572](https://github.com/jimbobsyouruncle/haven/issues/572)) and not verified on the host
until its owner check. The pasted RunPod key (`set-runpod` and its console form) is source and not verified on
the host. Pasted GitHub tokens (`set-github` and its console form) are source and not verified on the host;
of part 4
(Cloudflare), the owner's checks on the host passed on 2026-12-27
([#573](https://github.com/jimbobsyouruncle/haven/issues/573)): the first DNS token rotation, a renewal of the management
token, the first R2 token rotation with a complete backup, and a restore test after it. The console's Cloudflare section
([#622](https://github.com/jimbobsyouruncle/haven/issues/622)) is source and not verified on the host. *History: until the owner's merge this line read
"Proposed, 2026-12-22 ... Nothing is implemented, deployed or verified."*
**Amended 2026-12-26** (owner decision, [#572](https://github.com/jimbobsyouruncle/haven/issues/572)): a persona's
keys also go to its named Hermes profiles; see [Where values are written](#where-values-are-written).
**Amended 2026-12-26** (owner request, [#600](https://github.com/jimbobsyouruncle/haven/issues/600); in effect
with the owner's merge): Haven also manages the OpenRouter key of a persona's Agent Canvas; see
[Agent Canvas keys](#agent-canvas-keys). It is source and not verified on the host until its owner check.
**Amended 2026-12-26** ([#573](https://github.com/jimbobsyouruncle/haven/issues/573); in effect with the owner's
merge): the DNS template also has Zone Read on the same zone; see [DNS token](#dns-token).
**Amended 2026-12-27** (owner decision, [#622](https://github.com/jimbobsyouruncle/haven/issues/622); in effect with the
owner's merge): the console shows the Cloudflare keys and can start a rotation of the DNS and R2 keys; see
[Cloudflare keys in the console](#cloudflare-keys-in-the-console).
**Amended 2026-12-27** (owner request; in effect with the owner's merge): a rotated OpenRouter key stays in the workspace
of the key it replaces; see [OpenRouter workspaces](#openrouter-workspaces). It is source and not verified on the host.
**Amends:** [ADR-0002](0002-persona-credentials.md), which left automatic rotation and credential
migration unapproved, and [ADR-0009](0009-web-admin-console.md), whose operation allowlist grows.
**Related:** [ADR-0008](0008-persona-runtime-isolation.md), [ADR-0011](0011-persona-encryption-at-rest.md),
[#375](https://github.com/jimbobsyouruncle/haven/issues/375) (earlier write-up, parked in
[#450](https://github.com/jimbobsyouruncle/haven/issues/450)),
[#562](https://github.com/jimbobsyouruncle/haven/issues/562).

## Context

Provider keys are pasted by hand into each persona's Hermes and into the stack env file. Nobody
rotates them, and a new persona cannot reach a model until the owner makes a key for it. The owner
wants one management key per provider that creates and rotates the others, and a new persona that
gets its own key automatically.

## Options considered

| Option | Result |
| --- | --- |
| **Console secret manager writing env files (chosen)** | Reuses the console, the host agent and the hardware-bound key wrapping. Apps are unchanged. A rotation restarts the app |
| Broker that adds the key to each model call | Keeps the key away from the agent, but adds a service every model call depends on and a firewall opening. The owner rejected it as too complicated |
| OpenBao or HashiCorp Vault | Another server to run and unlock. Provider rotation, env files and restarts would still be Haven code |
| Infisical | Rotates OpenRouter and Cloudflare keys itself, but its documented minimum memory does not fit beside Ollama on the Pi |
| Delinea Secret Server, CyberArk Conjur | Delinea needs Windows Server and SQL Server. Conjur has no comparable built-in rotation |
| LastPass as the runtime source | Its command-line tool needs a full account login and has no scoped machine credential. It stays the owner's own safe for the management keys |

## Decision

### Components

- **Store.** `/etc/haven/secrets/`, `root:root` `0700`, one `0600` file per secret. Values are
  encrypted with AES-256-GCM under a key derived from the Pi's OTP device key, as in ADR-0011 but
  with its own HKDF info string. The associated data binds the format version and secret name. The
  store is outside every container mount, every persona directory and the backup set.
- **Tool.** One root-run script, `scripts/haven-secrets.py`, owns the store, the provider calls and
  the env file writes. The admin agent runs it with fixed arguments and passes a typed value on
  standard input only. A daily systemd timer runs the same tool for due rotations.
- **Console.** A Secrets page lists each secret's name, provider, where it is used, last rotation,
  next rotation and last result, grouped into sections by kind of secret (#595): Model keys (Hermes) first, then
  Tracked keys, and Other for a key no section owns. A section is one entry in `SECTIONS` in the console, so the next
  kind of secret adds an entry, not a page. The owner can paste a value, rotate now and set the schedule.
  **There is no reveal**: a stored value is never sent back to the console.

### RunPod key

The owner makes the key at RunPod and pastes it. The tool tests it with the same read-only pod query
`doctor.sh` uses, writes `RUNPOD_API_KEY` in the stack env file, recreates only Open WebUI and puts the old
value back if it does not stay up. Open WebUI's RunPod function takes the environment value only as a
default, so saved function settings win. Haven does not read those settings; the console therefore says to
clear the saved key instead of reporting plain success. The owner deletes the old key at RunPod.

### GitHub fine-grained tokens

Owner request of 2026-12-22. GitHub lets a person create a fine-grained token only in its web page, so
Haven makes the manual step short instead of automatic:

1. The console offers a link to GitHub's token page with the name, expiry and permissions filled in, from
   two presets: **read only**, or **code** (contents, issues and pull requests, read and write). GitHub's
   link cannot choose repositories, so the console lists the ones to select. No preset includes
   administration, workflows or secrets.
2. The owner pastes the token. The tool accepts only the `github_pat_` form, never a classic token, and
   checks that it signs in and can reach the repositories named for it.
3. It writes `GH_TOKEN` to that persona's env file and to every named Hermes profile's, restarts the app and undoes both if the app does not
   come back, as in [Rotation](#rotation).
4. It then revokes the old token through GitHub's credential revocation API. A hand-entered token that
   Haven never held is left for the owner to delete, and the console says so.

Reach is checked by reading each named repository. A public repository answers any token, so for public
repositories the check does not prove the selection; the console says so. A deleted persona's token is
revoked with it. A superseded token is not revoked while another persona still holds it.

Each persona has its own token. The expiry date comes from the `GitHub-Authentication-Token-Expiration`
response header, so the token appears under **Keys to renew** without the owner typing a date. GitHub does
not report a token's permissions back, so the console shows the chosen preset as "requested", not as
verified. To renew, the owner creates a new token rather than regenerating the old one, so the old one
works until the switch.

A GitHub App would issue one-hour tokens with no manual renewal, as ADR-0002 prefers. It stays deferred:
it needs a private key on the Pi and a refresh job for every persona that uses GitHub.

### Status page: keys nearing expiry

The console's Status page gets a **Keys to renew** section for every key that Haven does not rotate:
management keys, pasted keys and tracked keys. It is sorted by date, soonest first, and shows the name,
where the key is used, days left and a link to the provider page where a new one is made.

| State | When |
| --- | --- |
| Expired | The date has passed |
| Renew now | 7 days or fewer |
| Renew soon | 30 days or fewer |
| OK | More than 30 days |
| No date set | Neither the provider nor the owner gave a date. Shown as a warning, never as OK |

The date comes from the provider where its API reports one, and otherwise from the owner. A key that
never expires can carry a "replace by" date. A reminder can also be a check that comes back, for example that the
owner's copy of the repository password still matches the Pi: `reminder-set NAME USE DATE --every DAYS`, then
`reminder-done NAME` after each check. Doctor warns from 7 days before it is due. The daily timer refreshes the dates, so opening the page
makes no provider call, and a date older than 3 days is marked stale. An automated key appears here
only when its rotation failed or is overdue. Doctor reports the same states: a warning for renew soon
and no date, a failure for renew now and expired. For the two listed keys used only elsewhere (the pod's
Tailscale key and `PR_UPDATE_TOKEN`), doctor only warns, also once expired: they cannot break this host,
and a doctor failure stops every deploy (#677, owner decision, 2026-12-30). The console still shows them
as expired.

**OpenRouter lookup (#592).** The tool asks `GET /key` for each held key's own `expires_at`, right after the
management key is stored and, as a bounded exception to "opening the page makes no provider call", when the
Secrets page loads and a date is over a day old (an hour after a failed lookup). A null date shows "never
expires". A failed or unreadable answer keeps the last date and shows "date lookup failed". The lookup uses the
existing request code and host only, and the key stays in the Authorization header.

The section uses `secrets_list` through the agent. The status service gets no key data, and the public
status API shows none.

### Kinds of secret

| Kind | Examples | Rotation |
| --- | --- | --- |
| Management key | OpenRouter management key, Cloudflare account token with API Tokens edit | Pasted by the owner. Never written outside the store. Haven moves the Cloudflare token's expiry date forward |
| Managed key | One OpenRouter key per persona, the Cloudflare DNS token, the R2 backup token | Created, limited, rotated and deleted by Haven |
| Pasted key | RunPod key and GitHub fine-grained tokens, which have no documented creation API | Haven reminds the owner, tests the pasted value and installs it |
| Tracked key | A Tailscale key, or the GitHub Actions secret `PR_UPDATE_TOKEN`, which Haven does not hold | Name and expiry date only, never the value. Haven only reminds the owner |

### Cloudflare keys

Haven creates Cloudflare tokens only from two fixed templates in the tool. No request can add a
permission, zone or bucket. The owner sets the zone and the bucket once, on the host.

| Token | Grants | Written to | Before the old token is deleted |
| --- | --- | --- | --- |
| DNS | DNS edit and Zone Read on the one Haven zone | The root-owned file `HAVEN_TLS_TOKEN_FILE` names, and its mapped copy under `userns-remap` | Cloudflare reports the new token active, Caddy has loaded it, and a test DNS record was created and removed |
| R2 backup | Object read and write, which includes delete, on the one backup bucket; refused unless the current token has it | `r2.env` in the backup credential directory; the repository URL and other lines are unchanged | A full backup finished as complete with the new token |

R2's access key ID is the token's ID and its secret is the SHA-256 of the token's value. See
[R2 backup token](#r2-backup-token).

#### DNS token

- **Zone Read.** Caddy's Cloudflare plugin looks the zone up by name before it writes a record, so a token with
  only DNS edit cannot renew a certificate. The template has both, on the one zone.
- **Target.** `cloudflare-target` records the account and zone IDs. It exists only on the host's command line: the
  admin agent has no operation for it. The tool refuses a zone that does not hold `TLS_DOMAIN`, and a token whose
  answer from Cloudflare is not exactly the template.
- **Test before writing.** With the new token the tool finds the zone by name and creates and removes the TXT record
  `_haven-token-check.<TLS_DOMAIN>`. Until that passes, no file changes.
- **Files.** Caddy has the token file bind-mounted, and a file replaced by rename would not reach it. The tool
  therefore rewrites the file and its mapped copy in place, checks that the container sees the same content, and
  reloads Caddy without a restart. Caddy can print a token it rejects, so its output is never shown.
- **Failure.** The old token is put back and loaded again before the new one is deleted. While it is not certain
  which token Caddy holds, both stay valid and the hourly timer settles it.
- **Management token renewal** (requested by the owner on 2026-12-27). Once a day the timer reads the management
  token's expiry date from Cloudflare. With fewer than 60 days left it moves the date to 120 days ahead, using the
  token itself. The value, name, permissions and conditions stay the same, and the tool checks that afterwards. A
  token without an expiry date is left alone, and a later date is never brought forward. If a renewal fails, doctor
  warns and the tool tries again daily; the last resort is a new token with `set-management cloudflare`.
  `renew-management cloudflare` renews at once. Delete the token at Cloudflare to stop all of this.
- **Console.** Storing the management token, the first rotation and the schedule are commands on the host. See
  [Cloudflare keys in the console](#cloudflare-keys-in-the-console).

First use, on the host as root, with `T=/opt/haven/scripts/haven-secrets.py`:

1. At Cloudflare, make an **account** API token with only **Account API Tokens: Edit** and an expiry date.
2. `python3 -IB $T cloudflare-target ACCOUNT_ID ZONE_ID` (both are on the zone's overview page).
3. `python3 -IB $T set-management cloudflare`, and paste the token at the hidden prompt.
4. `python3 -IB $T rotate-dns --take-over`. Then run `scripts/tls-check.sh` and delete the hand-made token at Cloudflare.

`rotate-dns` rotates again, `policy-dns` sets the schedule (90 days by default) and `recover` settles an interrupted run.

#### R2 backup token

- **Who reads it.** `r2.env` is read and changed only by `rotate-r2`, run by the owner, hourly by its own unit,
  `haven-r2-rotation.service`, or as a console job (#622). The admin agent process itself never reads it. This changes ADR-0009's rule that only the backup units
  load the backup credentials. System-mode backups only.
- **Template.** The bucket and jurisdiction come from `RESTIC_REPOSITORY` in `r2.env`, the account must be the one
  `cloudflare-target` recorded, and a later run refuses another bucket. R2 has no permission to write without
  deleting, so the tool refuses when the token in use cannot delete, for example after the backup guide's hardening.
- **No overlap.** There is no lock that every backup job shares. The tool holds the persona lock, which stops the
  console from starting a backup, and refuses while a backup, check, removal or restore-test unit runs. A job the
  timer starts in the same moment is safe too: systemd copies the pair when a unit starts, both values change in one
  rename, and both tokens are valid then.
- **Proof.** The new token must list the bucket before `r2.env` changes. It is kept only after an upload that started
  later ends as complete; then the old token is deleted, also a hand-made one. A failed upload puts the old pair
  back. After an incomplete one, or none, both tokens stay valid, and doctor says that a rotation is waiting.
- **Limits.** A backup or restic command started by hand is not seen, so do not run one during a rotation. After a
  restart of the Pi systemd has forgotten the last upload, so the next night's backup decides.

First use: run `python3 -IB $T rotate-r2 --take-over`. A backup copy outside this Cloudflare account is advised first; on
2026-12-27 the owner decided to go without one, so R2 holds the only copy off the Pi.
`policy-r2` sets the schedule (90 days by default).

#### Cloudflare keys in the console

The Secrets page has a **Cloudflare keys** section with the DNS key, the R2 backup key and the management token: state,
last and next rotation, last result, and whether a rotation waits. A failed or overdue rotation, or a failed renewal of the
management token, leads **Keys to renew** on the Status page. A repeating reminder gets a **Checked** button (`reminder-done`).

**Rotate now** (owner decision, 2026-12-27) starts `rotate-dns` or `rotate-r2` as a job, after a box is ticked.

- **What changes.** The console could not start a Cloudflare rotation before; that needed root on the host.
- **Accepted risk.** Whoever controls the console can trigger rotations. They cannot read a key or change its permissions,
  zone or bucket.
- **Limits.** The request is one word, `dns` or `r2`. There is no take-over, so a value changed outside Haven stops the
  rotation. A first rotation is refused. The tool's own rules stay: a new key is tested before use, and an R2 rotation is
  refused while a backup job runs or another one waits.
- **Still only on the host:** the management token, the account and zone, the first rotation and the schedule.

#### Key health check and emergency rotation

Both are on the Secrets page ([#625](https://github.com/jimbobsyouruncle/haven/issues/625)).

**Check now** runs the tool's `check`. It reads the default and named Hermes env files of every declared persona, the stack
env file and the store, and compares values in memory. It reports the same key in two personas, one of Haven's own keys inside
a persona, a managed key that was changed, and what it could not read. It prints names, never a value, and changes nothing.
`health`, so `doctor.sh`, reports the same. Keys saved inside an app, such as in Canvas or a Hermes database, are not read,
except the Canvas key Haven itself manages.

**Rotate everything** is for an incident. After a typed phrase, one job rotates each key in use that Haven makes itself: persona
Hermes and Canvas keys, then DNS, then R2. Each uses the normal rotation, with its test and rollback. A failure does not stop
the others, and every key that was not rotated is listed. A backup then starts, since the old R2 token works until a complete
backup used the new one.

- **What changes.** One console action can now replace every managed key. Before, each needed its own.
- **Accepted risk (owner, 2026-12-27).** Whoever controls the console can restart every Hermes and start a backup at once. They still cannot read a key or
  widen its access. Each key could already be rotated there one by one.
- **Not covered, and listed on the page:** both management keys, RunPod, GitHub tokens, keys typed into an app, sign-in, SSH and
  Tailscale. A stolen management key can make new keys, so it is replaced first. A value changed outside Haven stops that
  key's rotation. The restic repository password is never changed.

Out of scope: the restic repository password (losing it loses every backup), the auth cookie secret,
deploy and SSH keys, GitHub Actions secrets, and the shared Hermes that #562 retires.

### Where values are written

Destinations are a fixed table in the tool: a persona app's env file with a named variable, a
named variable in the stack env file, or one of the two Cloudflare files above. A request can never supply a path or a variable name.

A persona's env file is in a directory the persona can write, so root must not trust it. The tool
opens each path component without following symlinks, requires a regular file with one link and the
persona's owner, changes only the managed variable, keeps every other line, and replaces the file
atomically with the same owner and mode `0600`. If the managed value was changed outside Haven, for
example in the Hermes WebUI, the tool stops for that secret and the console asks whether to take over.

**Named Hermes profiles** (owner decision, 2026-12-26). A named profile has its own env file,
`persona/profiles/<profile>/.env`, and its jobs use that one. The first version wrote only the default
profile, so the imported `ciso` profile kept its old key while the rotation reported success. Now:

- The OpenRouter key also replaces `OPENROUTER_API_KEY` in each named profile that sets one. A profile
  without the variable is left alone, because it may use another provider on purpose.
- Connecting a profile to Matrix is the one exception (owner decision, 2026-12-29). A named profile with neither an
  OpenRouter key nor a model provider of its own gets the default profile's current key, since Hermes does not
  fall back to it and every chat would fail. A key is never replaced, another provider is left alone and nothing
  is copied between personas. Haven copies nothing while a change of that key is unfinished, or when it cannot
  tell. From then on the profile sets the variable, so rotation updates it like any other. Rotation itself still
  adds no key to a profile (`every_profile` stays false).
- A pasted `GH_TOKEN` goes to every named profile, so every profile's agent and jobs can read and use it.
- A profile value that Haven did not write counts as changed outside Haven, so it is replaced only when
  the owner takes over. Haven does not delete that key at the provider.
- All of the persona's profiles share one key and its monthly limit.
- Each file gets the same checks as the default one. A linked profile stops the rotation before a key is
  made. A failure or interruption puts every file back, or finishes every file, before a key is deleted.

### Agent Canvas keys

A persona with the `canvas` app gets an OpenRouter key for Canvas ([#600](https://github.com/jimbobsyouruncle/haven/issues/600)),
separate from its Hermes key. Its record is `openrouter-canvas-<persona>`, with its own limit, schedule and
history. Rotating one key never changes or restarts the other app.

**Where it goes.** Canvas has no env file for this. It keeps provider keys encrypted in its own settings, so the
tool uses Canvas's own API (`/api/llm/provider-connections`) and keeps the key in one connection named
**Haven OpenRouter**. The owner links an LLM profile to it once. Haven changes only that connection's key, and the
copy of it in Canvas's active settings when they are linked to that connection. It never changes a model, another
connection, or a profile with a key the owner typed.

**How the tool reaches it.** It runs one fixed program with `docker exec` in the persona's own Canvas container,
as the persona's user. The provider key goes in on standard input. The program reads Canvas's server key inside
the container and never prints it, so that key does not reach the host tool, the store, an argument or a log. No
port, firewall rule, mount or network destination is added. Canvas's answer comes from the persona, so every
field of it is checked.

**Order.** The [rotation](#rotation) steps apply, with these differences:

- Canvas never gives a stored key back, so an old value cannot be put back after the write. The write is one
  request that either happened or did not, and the connection's update time says which. Until that is known, both
  keys stay valid at OpenRouter and the hourly timer settles it. The old key is deleted only after that.
- No app is restarted. New conversations use the new key.
- **A conversation that already exists keeps its old key**, also after Canvas restarts, and stops working when that
  key is deleted. Picking its model again in that conversation gives it the new key. The console says so next to
  **Rotate now**. Haven does not rotate while a conversation is running.
- If Canvas is stopped or busy, nothing changes. The timer tries again each hour of the quiet hours, and the key
  shows as overdue after two days.
- A connection that was edited or deleted in Canvas since Haven's last write counts as changed outside Haven.
  Canvas's times have whole seconds, so an edit in the same second as Haven's write is not noticed.

**Lifecycle.** As in the [table below](#persona-lifecycle), and: removing the Canvas app disables the key and adding
it back enables it. Adding Canvas to a persona that has no key offers one on the Secrets page. If the provider no
longer has a key that is enabled again, the timer makes a new one as soon as Canvas runs.

### Rotation

These steps are for a persona's OpenRouter key. Cloudflare tokens follow the same order, with the
checks in the table above in place of steps 4 and 5.

1. Take the persona apply lock. If it is held, try again at the next run.
2. Create the new key at the provider, with the persona's monthly limit and an expiry date 30 days
   after the next planned rotation. Record it as pending before writing any env file.
3. Test the new key against the provider. If that fails, delete it and change nothing.
4. Write the env files and restart only the app that uses them.
5. Check that the app is running. If it is not, put the old value back, restart, and delete the new key.
6. Delete the old key at the provider and clear the pending record.

An interrupted run is finished or undone from the pending record on the next run. The old key works
until step 6. The default schedule is every 90 days at a quiet hour, settable per secret, with an off
switch. The restart ends whatever the agent is doing, so the hour must avoid its scheduled jobs.
The timer runs hourly, because each key has its own hour (UTC). A due key is tried in that hour or the
two after it, at most once a day, so a held lock is retried an hour later.
Doctor warns about a failed or overdue rotation and about a key close to expiry.

A narrow restart subcommand is added to the persona launcher. ADR-0009 lists `restart_app`, but the
agent does not have it yet. The restart verifies the persona firewall before the app starts, as `up`
does today.

### OpenRouter workspaces

An OpenRouter workspace has its own rules, such as the filter for sensitive information. The owner wants `ciso`, whose
sources are public, in a workspace without that filter, and the other personas left as they are.

- The owner makes the workspace and moves the persona's key into it at OpenRouter. The key's value does not change, so
  Haven sees no outside change.
- Before each rotation the tool asks OpenRouter which workspace the current key is in, creates the new key there and
  records it. If OpenRouter no longer has the key, the recorded workspace is used. If the answer cannot be read, the
  rotation stops and nothing changes, because a key in the wrong workspace would get the wrong rules.
- A persona's first key goes to the default workspace. There is no setting for this in Haven.
- The management key must cover the whole account. One limited to a single workspace cannot make a key in another.
- **Consequence.** Haven does not read or change a workspace's rules, so it cannot tell that a filter is off.

### Persona lifecycle

| Event | Key |
| --- | --- |
| Create with Hermes or Canvas and internet on | Create a key for each of the two apps, with a monthly limit, and install it. If the provider is unreachable the persona is still created and the console shows the key as missing |
| Archive | Disable the key |
| Rehydrate | Enable the key, or create a new one if it is gone |
| Delete | Delete the key. A provider failure never blocks the delete; it is reported and retried |
| Restore from backup | Rotate, because the restored env file may hold a deleted key |

Existing personas keep their hand-entered keys until the owner chooses **Manage this key**. Haven
cannot delete the old hand-made key unless the owner does so at the provider.

### New operations in the ADR-0009 allowlist

| Operation | Kind | Effect |
| --- | --- | --- |
| `secrets_list` | read | Names, states and dates only. Also feeds the Status page section |
| `secret_set` | secret | Stores and tests a pasted value. The value is never returned, logged, audited or put in a job or argument |
| `secret_rotate` | write | Runs the rotation above for one secret. An optional `target` of `canvas` names the Canvas key |
| `secret_policy_set` | write | Sets the interval, hour, monthly limit or off switch, within fixed bounds |
| `key_reminder_set` | write | Adds, changes or removes a tracked key's name, use and date. Refuses text shaped like a key |
| `key_reminder_done` | write | Sets a repeating reminder's next date (#622) |
| `cloudflare_rotate` | write (job) | Rotates the DNS or the R2 key with the tool's fixed command (#622) |
| `secrets_check` | read | Compares the persona keys: fixed codes, persona names and variable names (#625) |
| `rotate_all_keys` | write (job) | Rotates every key Haven makes itself, then starts a backup. The typed phrase is the only field (#625) |

They use the existing admin session, exact `Origin` and CSRF checks. The tool calls only fixed
provider hosts over verified HTTPS and never sends anything but key-management requests.

## Risks the owner accepts by merging

- **The agent can read its own key.** The value is in its env file, so a malicious prompt could leak
  it. The monthly limit bounds the cost and rotation bounds the time. This is unchanged from today.
  The same is true of the Canvas key: anything that can read Canvas's server key can read it through Canvas's API.
- **The OpenRouter management key is on the Pi.** Root on the Pi could use it to create or change any
  key on the account, including limits. Capping automatic top-up at OpenRouter bounds the loss.
- **The Cloudflare management token is on the Pi.** It can create a token with more access than its own
  job needs, including to every DNS zone and R2 bucket in the account. Someone with root on the Pi could
  use it to redirect the domain or destroy the backups. This weakens the backup guide's advice to give
  the Pi a token that cannot delete. The owner chose this on 2026-12-22 with that warning. Give the
  token an expiry date, and keep an occasional copy of the backups outside this Cloudflare account.
  Haven renews that date itself, so it ends the token only after Haven has stopped renewing it, for example when
  the Pi is retired. It does not end a stolen token: whoever holds it can renew it too, so delete it at Cloudflare.
- **A persona's agent can read its own GitHub token** and use it on every repository the token covers until
  it expires or is revoked. Select only the repositories that persona needs. Branch protection still
  applies.
- **Control of the console** can replace, rotate or stop rotating keys. It cannot read a stored key back, but a
  pasted key is held in the console's memory while it is forwarded to the agent, so a compromised console could
  capture it at paste time. The owner accepted this on 2026-12-23 (#571). Pasting at the CLI hidden prompt avoids it.
- **Env files stay in backups**, inside restic's encryption. Rotated keys in old snapshots are dead.
- **A new Pi cannot open the store.** The owner pastes the management keys again, so they must also
  be kept in the owner's password manager.

## Delivery

Four issues, filed once this ADR is merged. An issue may take more than one PR:

1. Store, tool, OpenRouter provider, launcher restart subcommand and rotation with rollback.
2. Agent operations, Secrets page, persona lifecycle hooks and the Status page section.
3. Timer, doctor checks and pasted keys: RunPod and GitHub fine-grained tokens.
4. Cloudflare: DNS token first, then the R2 token. Last, because a mistake here can stop certificate
   renewal or backups.

Agent Canvas as a persona app (#564) keeps its provider settings differently from Hermes. How it
receives a managed key was decided in #600; see [Agent Canvas keys](#agent-canvas-keys).

## Acceptance

- Offline tests cover: a symlinked, hard-linked or wrongly owned env file is refused; other lines are
  unchanged; a failure or kill at every rotation step leaves one working key; no value appears in
  output, logs, jobs, arguments or audit lines; unknown secrets, fields and destinations are refused.
- One rotation of a test persona on Jarvis: Hermes answers with the new key, the old key is refused by
  the provider, and other personas are not restarted.
- Offline tests prove the Cloudflare templates cannot be widened by a request, and that a failed backup
  restores the old R2 token. On Jarvis, one DNS rotation and one R2 rotation finish with a certificate
  check and a complete backup, and the restore test passes afterwards.
- A classic GitHub token, a token that cannot reach a named repository and a token without an expiry date
  are covered by tests: the first two are refused and the third shows as no date set.
- The Status page shows each state above from fixture dates, including no date and stale.
- Open WebUI's RunPod function takes its key from the environment only as a default, so a saved setting
  may win. Issue 3 must prove that a changed env value reaches it before calling that rotation supported.

## Rollback

An earlier version of the tool ignores `openrouter-canvas-*` records. Canvas keeps a working key until its expiry
date; before then, type a key into the Haven OpenRouter connection yourself.

If an R2 token is waiting for a backup, let that finish before going back to an earlier version, which ignores it.
With an earlier version the backups keep a working token until its expiry date (`python3 -IB $T list --json` shows
it); before then, write a hand-made pair to `r2.env`.

An earlier version of the tool ignores the Cloudflare records. Caddy keeps a working token until its expiry date;
before then, write a hand-made token to `HAVEN_TLS_TOKEN_FILE` and run `install.sh`.

Turn rotation off in the console. Env files keep working keys, and hand entry in the Hermes WebUI
works as it does today. Set new keys before the managed ones reach their expiry date.

## Key list and daily health checks (#650)

In effect when the owner merges the change that adds this section.

**Decision.**

- **Rule.** Haven holds a key only if something on Jarvis uses it, or Haven needs it to rotate such a
  key. For a key used elsewhere that expires, Haven keeps a name, a use and a date. It never has the
  value and gets no credential to manage it. These are the RunPod pod's `TAILSCALE_AUTH_KEY` and the
  GitHub Actions `PR_UPDATE_TOKEN`.
- **New use of the keys.** The Pi now sends each stored key to its own provider once a day, to learn
  whether it still works. Before, only the OpenRouter keys and the Cloudflare management token were
  used that often. After no usable answer it tries again an hour later.
- **Limits.** Fixed hosts, read-only calls, verified HTTPS, no proxy, no redirect and a 10 second
  timeout. A key goes only to the provider that issued it, and only if it has the form of that
  provider's key. No value is put in output, logs, arguments, errors or health records.
- **A check changes nothing else.** It never changes a key or restarts an app. It can update the
  recorded expiry date of a GitHub token. It runs after the due rotations.

**Results** are *works*, *rejected*, *provider unreachable*, *cannot be checked* and *not set up*.
*Rejected* means HTTP 401, a Cloudflare token status of `disabled` or `expired`, or RunPod's answer
that the key is unauthorized. An outage, a rate limit, a server error, HTTP 403 (which can mean a
missing permission) or an unreadable answer keeps the last result and its date.

**Calls.** OpenRouter `GET /key`; a RunPod query for the configured pod with the key in the stack env
file; GitHub `GET /user`; Cloudflare's account token check; and a one-object listing of the backup
bucket with the R2 key in Haven's store (`r2.env` is not read). A DNS or R2 key that Haven has not yet
rotated is *not set up* in Haven and is not checked.

**Where it shows.** `test-keys` checks all keys now. `list --json` has every expected key under
`keys`. Doctor fails on a rejected key and warns about a key with no check for 3 days, one that cannot
be checked, an expected key that is not set up and a reminder with no date. Each result is a record
in the encrypted store, tied to the key by a keyed hash, so a replaced key starts unchecked.

**Keys nothing uses (#650).** No service receives the stack-wide `OPENROUTER_API_KEY`, the retired
Canvas state key `CANVAS_STATE_KEY` only matters while `canvas_data` exists, and the retired
OpenHands state folder (`OPENHANDS_STATE_DIR`) holds a key typed into the old app. The installer no
longer asks for, writes or creates any of them, and the profile import
([ADR-0003](0003-ciso-persona.md)) no longer copies the stack key. Haven deletes nothing: doctor
warns about each leftover until the owner removes it. Deleting the folder is the owner's decision of
2026-12-29, the approval that [ADR-0012](0012-retire-legacy-openhands.md) asked for. The
folder can also hold old conversations in `v1_conversations/`, which no backup ever captured, so doctor
says to copy out anything wanted first. The decision does not cover the conversations under
`${OPENHANDS_WORKSPACE}/conversations/`.
