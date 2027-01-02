# Persona operator guide

A persona is a named, isolated workspace. It has its own non-root UID/GID,
private storage and private Docker network. You choose its name, purpose and
apps. "Assistant", "finance" and "research" are only example names. Apps in one
persona share its identity, its `projects` folder and its network. Other
personas cannot reach them.

Use the [web console](#use-the-web-console) for routine work. The
[command-line steps](#command-line-steps) after it run the same scripts. They
remain the fallback, and some tasks still need them.

The detailed reference is in [deploying a persona](../deploy/README.md#declaring-an-additional-persona),
the [app contract](README.md) and [restoring persona data](../backup/README.md#declared-persona-app-data).

## Available apps

| App | What it does | Browser access |
| --- | --- | --- |
| `hermes` | Hermes agent and WebUI with private state in `persona/` | `https://<persona>-hermes.<TLS_DOMAIN>` after Haven login (WebUI only; the gateway API stays unreachable) |
| `files` | FileBrowser Quantum over the `projects` folder | `https://<persona>-files.<TLS_DOMAIN>` after Haven login |
| `canvas` | Agent Canvas (UI and Agent Server) with private state in `canvas/` and checkouts in `projects/`; see [Agent Canvas first use](#agent-canvas-first-use) | `https://<persona>-canvas.<TLS_DOMAIN>` after Haven login (UI only; the Agent Server port is never routed) |
| `sample-web` | Synthetic read-only listing of `projects` at `http://sample-web:8000/` on the persona network | `https://<persona>-sample.<TLS_DOMAIN>` after Haven login |

`sample-web` exists to show that a second app and its browser route need only
its own reviewed `compose.yml` and `route` files. Enable it only to try the
workflow.

## Use the web console

The console is the owner's browser page for personas, described in
[ADR-0009](../docs/haven/adr/0009-web-admin-console.md). The deployment
serves it only when TLS and the Haven login are on. Every change it makes runs
the same provision, reconcile and route scripts as the command-line steps.

**Who can use it.** Anyone with a valid Haven login session on the LAN or
tailnet can open the console and run every operation it offers. There is no
separate admin password, so treat the Haven login as the key to every
persona. Disabling a persona or app and archiving a persona each show a
confirmation page first, but that guards against a slip, not against another
signed-in user. The console deletes persona data only through
**Delete** on a persona or an archive (below), and a backup only when the delete form's
backup option is ticked, and cannot run
arbitrary commands or start apps outside the reviewed catalog. ADR-0009
records this trust model and the accepted risk.

### Open the console and a persona's apps

1. Open `https://admin.<TLS_DOMAIN>` from the LAN or tailnet and sign in to
   Haven if asked.
2. Under **Open a persona's apps**, choose a persona. The console remembers
   the last choice.
3. Each app with a browser route has a tile that opens
   `https://<persona>-<app>.<TLS_DOMAIN>/` in a new tab, for example
   `research-files`. The Haven login covers it, so there is no second Haven
   sign-in. The tile shows the app's container state, and its route badge
   shows whether the route answered the browser. Apps without a browser route
   are listed with a note.
4. The **Personas** table lists every persona with its apps, internet setting,
   state, backup coverage and **Last apply** result. Select the last apply
   result to open that job. Jobs are forgotten when the host admin agent
   restarts.
5. To open apps without the console, use the hub, `https://hub.<TLS_DOMAIN>/`: it links
   everything you may open.

### Create a persona

**Before the first persona on a fresh host:** every new persona is encrypted,
so the encryption host steps come first (see
[Backups and recovery](#backups-and-recovery) for the list). Without the host
marker the **Create** page shows a notice linking to the **Encryption** page
instead of the form, and the console refuses a create request.

1. Under **Create a persona**, enter a **Name**: 1 to 26 lowercase letters,
   digits or hyphens, starting with a letter. The form flags a reserved name
   (`backup`, `canvas`, `deploy`, `hermes`, `ollama`, `webui`) or an existing
   one as you type. Avoid `admin` too: it clashes with the console's own host
   account, so provisioning fails.
2. Under **Apps**, tick at least one app. The list is the reviewed
   `persona-apps/` catalog.
3. Under **Internet**, choose **Off** (the console's default) or **On**. A
   cloud model provider needs **On**.
4. Select **Create persona**. The console opens the job view.

### Read the job view

Each change is one job at `https://admin.<TLS_DOMAIN>/job?id=<id>`. The page
refreshes every 2 seconds while the job runs. Its steps are:

1. **Provision identity and storage** (`provision-persona.sh`)
2. **Start apps and apply the internet setting** (`persona-hermes.sh reconcile`)
3. **Write routes and reload Caddy** (`persona-routes.sh`)

Each step shows `pending`, `running`, `succeeded` or `failed`. Open
**Output** to see its redacted output. When every step succeeds, the page
links the persona's apps under **Open** and the persona's name.

When a step fails, the page shows **Failed at step:** with the step's name,
and that step's output is open.

- **Provision or reconcile failed:** the declaration was not changed. An
  existing persona keeps its previous working state, and a new persona is not
  declared. Fix the cause shown in the output, then submit the form again.
- **Routes failed:** the new declaration is already saved and the apps are
  running. `persona-routes.sh` restores the previous route file on a
  validation or reload error. The next apply or deployment tries again. To
  retry now, run `sudo ./scripts/persona-routes.sh <persona>` as in
  [step 3](#3-configure-and-use-each-app).

Select **Back to the console** to return to the persona.

### Change a persona's apps or internet setting

Choose an enabled persona in the switcher. Under **Change** and the persona's
name:

- **Apps:** tick or untick apps, then select **Apply apps**. Keep at least
  one. A removed app's container is removed. Its directory and `projects` are
  kept, and adding it back reuses them. Persona data is never deleted. An app
  that is no longer in the reviewed catalog is named and dropped on apply.
- **Network:** the form shows the persona's one network setting. Pick
  **Internet**, **LAN only**, **Tailscale only** or **Off** and select
  **Change network**. They cannot be combined. Same-persona traffic and the
  browser routes work in every setting. For a persona with Hermes or Canvas, a
  warning says it needs a model provider it can reach: Internet reaches cloud
  models, LAN only and Tailscale only work with a model server on that network,
  and Off reaches none. The create form shows the same warning when you tick
  Hermes or Canvas. The Personas table and `doctor.sh` name the setting.

Each change opens the job view.

### Disable and re-enable a persona or an app

Choose an enabled persona in the switcher. Nothing here deletes persona data.

- **Disable one app:** under **Apps one at a time**, select the app's
  **Disable** button, for example **Disable files**. A confirmation page says the app's container and browser route are
  removed and that its data directory and `projects` are kept. Select
  the same button again to confirm. The last remaining app cannot be
  disabled alone: disable the persona instead.
- **Enable one app:** select its **Enable** button, for example **Enable files**, next to an app that is off. It
  reuses its kept directory.
- **Disable the persona:** under the persona's **Disable** panel, select **Disable
  persona**, then confirm with **Disable persona** on the next page. All its
  apps stop and their containers are removed. Its data, `projects`, identity
  and network stay.
- **Re-enable the persona:** a disabled persona offers only **Re-enable
  persona**, plus **Archive persona**. Tick the apps to start (at least one)
  and select **Re-enable persona**.

Each of these opens the job view. The command-line equivalent is
[step 5](#5-change-update-or-disable-apps).

### Archive a persona

Archiving needs the persona to be disabled first.

1. Disable the persona as above and wait for the job to succeed.
2. Choose the disabled persona and select **Archive persona**.
3. Read the confirmation page. It says what is removed (stopped containers,
   route, network, firewall rules, and the Unix user and group when
   provisioning created exactly those) and that the data directory and
   declaration move into a new root-only `persona-archive/` directory. It also
   says that backups keep the persona's data until retention expires, about
   six months.
4. Type the persona's name, then select the **Archive** button that carries the name, for example
   **Archive research**. The job view
   shows the result, and the persona disappears from the console. If the job
   fails, fix the cause and archive again: it resumes where it stopped.

To bring an archive back, open **Archived personas** in the sidebar and choose
**Rehydrate** on its row. A confirmation page follows, then a job. The persona
returns **disabled**: open its page and choose **Re-enable** to start its apps,
with its data intact. Rehydrate is disabled while a persona of that name
exists. Archiving never touches backups. To remove the data from them too, delete the archive with
**Also remove from backups** ticked, see [Delete a persona or an archive](#delete-a-persona-or-an-archive), or follow
[step 8](#8-archive-or-restore-a-persona) on the host.

### Delete a persona or an archive

Delete is permanent on the Pi. Use **Archive** if you may want the persona back.

- **From a persona's page** (enabled or disabled), select **Delete persona**. For an enabled
  persona the same job stops its apps first; if that fails, nothing is deleted. The job then
  archives the persona and deletes that archive, so no separate archive step is needed.
- **From Archived personas**, select **Delete permanently** on a row.
- **For several personas**, tick them on the Personas page and choose **Delete**. Type each name.
  One mistyped name refuses the whole batch.
- **For several archives**, tick them on Archived personas and choose **Delete permanently**. Type each name.

Each of these pages has an **Also remove from backups** box, **unticked by default**. Ticked, the job first
deletes on the Pi and then, once for the whole batch, asks the backup unit to rewrite every snapshot without
those personas and prune ([step 8](#8-archive-or-restore-a-persona) says how it works). That is slow on a Pi, runs after
the delete, and keeps the job open until it ends. The job page shows each persona's result apart from the delete:
**removed**, **blocked by Object Lock** (the data stays in the bucket until its lock expires; use the steps in
[step 8](#8-archive-or-restore-a-persona)), busy (the nightly backup was running; nothing changed) or failed. A backup
problem never marks the delete as failed. It is skipped for a persona whose delete failed. Unticked, backups keep
the data for about six months.

Every delete is a secure delete, and there is no mode to choose. The confirmation page asks you
to type the name and says what will happen. An encrypted persona or archive is crypto-erased: its
key is destroyed, then the ciphertext is removed. An unencrypted one has each file overwritten
once, removed, and the filesystem trimmed. **On flash storage that is not a
guarantee** (wear levelling can leave the old cells); only crypto-erase is. **Unless you tick Also remove from backups, backups still hold the
data** until their retention expires. The job fails, and says why, if a container or its log is left.

For a persona with Matrix accounts, delete also removes each account's room, uploads, devices and login
from the Matrix server, whether the persona is live or archived. The files are deleted here even if the
server cannot be reached. The job says `server cleanup: done`, or `server cleanup: pending` and Haven
retries until the server confirms. `unread` counts accounts whose list of files could not be read, and
`refused_files` lines Haven would not act on: such files expire on the server after 90 days unopened.
`other_rooms` counts rooms Haven did not make: the account leaves them and they are not purged.

### Check system health

Select **System health** in the console header, or open
`https://admin.<TLS_DOMAIN>/system`. It shows the latest deployment result
(commit and time) and the latest backup result, and has a **Run doctor**
button. Doctor runs as a job, one at a time, and its result is grouped as
failures, warnings and passes, with **What to do**. The console's run skips
the R2 checks, and doctor gives diagnostics, not security assurance. For the
R2 checks run `sudo ./doctor.sh` on the host.

### What still needs the command line

The console does not do these:

- **Restart an app** or read its logs. Use `persona-hermes.sh up` from
  [step 3](#3-configure-and-use-each-app).
- **Import a Hermes profile into a persona.** See
  [Import a Hermes profile into a persona](#import-a-hermes-profile-into-a-persona).
- **Restore an archived persona** and **remove an archived persona from
  backups.** Both are owner steps in
  [step 8](#8-archive-or-restore-a-persona).
- **App first-run setup**, such as a model key for Hermes. See
  [step 3](#3-configure-and-use-each-app).
- **The R2 checks of doctor and starting a backup.** Run `sudo ./doctor.sh`
  on the host. The **Backup** column and the System health page show only
  results, not a way to start a backup.

## Command-line steps

Run every command as the host administrator from the deployed checkout,
`/opt/haven`. The examples use a persona named `research`.

### 1. Create a persona

On a fresh host, finish the encryption host steps first. Without the marker
`/etc/haven/persona-encryption`, `provision-persona.sh` refuses to create a
persona and creates nothing (ADR-0011).

Write a declaration with the persona name, its apps and its internet setting.
Keep credentials out of it.

```bash
sudo install -d -m 0755 /etc/haven/personas
printf 'PERSONA_ID=research\nPERSONA_APPS=hermes,files\nPERSONA_INTERNET=true\n' |
  sudo install -m 0600 /dev/stdin /etc/haven/personas/research.env
```

The file name must match `PERSONA_ID`. Names use lowercase letters, digits and
hyphens. `canvas` is reserved for Agent Canvas.

### 2. Deploy it

The next owner-merge deployment provisions and starts every declaration. To
apply one now, open it inside a root shell, because only root can read it:

```bash
sudo sh -c './scripts/provision-persona.sh --declaration < /etc/haven/personas/research.env'
sudo sh -c './scripts/persona-hermes.sh reconcile < /etc/haven/personas/research.env'
```

Provisioning reserves a stable UID/GID and creates
`$HAVEN_DATA_DIR/research_data/{persona,projects,<app>}`. Repeating it changes
nothing. Reconcile checks the app definitions, applies the persona firewall and
starts the apps. Then run `sudo ./doctor.sh`. Its Personas section should pass
the persona's identity, storage and running apps.

### 3. Configure and use each app

Each app keeps its own settings and credentials in its private directory. One
app's configuration does not affect another's.

- **Hermes:** open its command line with
  `sudo docker exec -it "$(sudo docker ps -q --filter label=com.docker.compose.project=haven-persona-research --filter label=com.docker.compose.service=hermes)" hermes`.
  Hermes reads provider keys from `research_data/persona/.env`. Edit that file
  as root and keep it owned by the persona UID with mode `0600`. Then restart
  the persona's apps with
  `sudo sh -c './scripts/persona-hermes.sh up < /etc/haven/personas/research.env'`.
  Reconcile alone does not restart an unchanged app.
  To restart only one app, for example Hermes after its key changed, use
  `sudo sh -c './scripts/persona-hermes.sh restart hermes < /etc/haven/personas/research.env'`.
  It checks the persona firewall first, as `up` does, and leaves the other apps running.
- **Agent Canvas:** see [Agent Canvas first use](#agent-canvas-first-use).
- **Browser routes (Hermes, FileBrowser, Canvas, `sample-web`):** after reconcile, write the
  persona's Caddy route file and reload Caddy with
  `sudo ./scripts/persona-routes.sh research`. Add `--dry-run` first to see the
  change and the commands without making them. The script derives one
  `import persona_app ...` line per enabled app with a browser route, writes
  root-owned `$HAVEN_DATA_DIR/caddy/persona-files/research.caddy`, validates
  and reloads Caddy, and checks that each route sends a signed-out browser to
  Haven login. On a validation or reload error it restores the previous file.
  Run it again whenever you add or remove a routed app; with no change it
  rewrites nothing and does not reload. Open
  `https://research-<host>.<TLS_DOMAIN>`, for example `research-files`, and
  sign in to Haven. [FileBrowser needs no other sign-in](#filebrowser-sign-in). The Hermes WebUI
  has no login of its own and keeps its chat history in `persona/`.
- **Hermes first run in the browser:** open `https://research-hermes.<TLS_DOMAIN>`.
  The first-run wizard is skipped, because the WebUI refuses it from behind
  Caddy. Go to **Settings**, **Providers**, enter this persona's own API key,
  then choose a model. The WebUI writes the key to `research_data/persona/.env`.
  A cloud provider needs `PERSONA_INTERNET=true`; `lan` or `tailscale` suit a model server on that network
  (step 4). Never set `HERMES_WEBUI_ONBOARDING_OPEN` or
  `HERMES_WEBUI_TRUST_FORWARDED_FOR` to bring the wizard back: they would also
  open the embedded terminal and first-password setup to the browser, and the
  deployment refuses them.
- **Shared files:** Hermes sees `projects` as `/root/workspace` and FileBrowser
  as `/folder`. Files saved there survive container updates and recreation.

### Managed OpenRouter keys (ADR-0014)

`scripts/haven-secrets.py` keeps one OpenRouter management key and each
persona's own key in `/etc/haven/secrets/` (root only, encrypted under a key
derived from the Pi device key). It writes `OPENROUTER_API_KEY` in
`research_data/persona/.env`, and in each named Hermes profile's own
`persona/profiles/<profile>/.env` that already sets one, then restarts only that
persona's Hermes. Connecting a profile to Matrix gives it the persona's current key
if it has neither a key nor a model provider of its own; it then shares the monthly
limit, is rotated with the rest and keeps the key after a disconnect or removal.
A pasted GitHub token goes to every profile. Run it as
root; it takes the persona apply lock without waiting (exit 75 if held).

```bash
sudo python3 -IB ./scripts/haven-secrets.py set-management openrouter   # hidden prompt
sudo python3 -IB ./scripts/haven-secrets.py create research             # monthly limit 10 USD, or --limit N
sudo python3 -IB ./scripts/haven-secrets.py rotate research
sudo python3 -IB ./scripts/haven-secrets.py recover                     # finish or undo an interrupted run
sudo python3 -IB ./scripts/haven-secrets.py disable research            # also: enable, delete, list
```

A key in the env file that Haven did not write, or one changed since, stops
`create` and `rotate` (exit 3); `--take-over` replaces it, and Haven never deletes a
key it did not create. This includes a named profile with its own key, such as an
imported one: take over once, and check the monthly limit first, because all of the
persona's profiles then share one key. Values are never printed, logged or passed as arguments.

**A persona with its own OpenRouter workspace.** Make the workspace at OpenRouter and move the persona's
`haven-<persona>-...` key into it. The key keeps working, and each rotation then makes the new key in the same
workspace. Move the key; do not paste a new one into the persona, because Haven stops rotating a key it did not
write. The management key must not be limited to one workspace.

Agent Canvas has its own key. Add `--app canvas` to `create`, `rotate`, `disable`, `enable`, `delete`, `recover` or
`policy`; see [Agent Canvas first use](#agent-canvas-first-use).

### Agent Canvas first use

Any persona can enable `canvas`; the `developer` persona is created with `canvas`
and `files` (the console's "Start as a developer" link on the create page). The
persona's network setting governs Canvas like every app: with Off it cannot
reach a model provider or GitHub, with Internet it can reach any public IPv4
port, and with LAN only or Tailscale only it reaches only that network. Canvas keeps its private state in `<persona>_data/canvas/` (mounted at
both `/persona` and `/home/openhands/.openhands`, so default workspaces stay in
the encrypted persona directory) and checkouts in the shared `projects` folder,
which FileBrowser shows too. Other apps of the same persona, such as Hermes, can
reach Canvas's ports on the persona network; another persona cannot.

**Signing in.** Open `https://<persona>-canvas.<TLS_DOMAIN>` and sign in to Haven. That is the only sign-in: Canvas
opens without asking for a key. Without the Haven login the page, API and WebSocket are all refused.

Canvas still has an Agent Server key of its own. It generates the key on first start, keeps it in
`$HAVEN_DATA_DIR/<persona>_data/canvas/.openhands/agent-canvas/api-key.txt` (owned by the persona's UID, mode `0600`) and
puts it in the page it serves, so your browser uses it by itself. **Other apps of the same persona can load that page
too**, so an agent in the persona's Hermes could read Canvas's conversations and run commands in Canvas. To keep the two
apart, use separate personas. Haven does not store this key; to change the provider key below, it uses it in place,
inside the Canvas container.

**Changing that key.** You only need this if the key has leaked. Write a new one into the same file and restart only
Canvas. Use 32 or more letters, digits, hyphens or underscores. Keep the file's
owner and mode, which `tee` does when the file exists:

```bash
read -rs -p 'New Canvas key: ' KEY; echo
printf '%s' "$KEY" | sudo tee "$HAVEN_DATA_DIR/developer_data/canvas/.openhands/agent-canvas/api-key.txt" >/dev/null
unset KEY
sudo sh -c './scripts/persona-hermes.sh restart canvas < /etc/haven/personas/developer.env'
```

The CI smoke test starts the pinned image under this contract and shows that Canvas
generates the file, serves it in the page without a prompt, accepts that key and refuses a missing or wrong one, keeps the
key and a conversation across recreation, and uses a replaced key after a restart.

**Provider key from Haven (#600).** With the OpenRouter management key stored, a persona created with Canvas and
Internet on gets its own OpenRouter key. For an existing persona choose **Create a key** under Model keys (Canvas) on
the console's Secrets page, while Canvas is running. Haven keeps the key in a Canvas provider connection named
**Haven OpenRouter**. Then, once:

1. In Canvas open Settings, then LLM. Add or edit an LLM profile, set **Provider connection** to Haven OpenRouter,
   choose the model and make the profile active.
2. Start a new conversation and check that you get a reply.
3. Delete the old hand-made key at OpenRouter. Haven cannot delete a key it did not make.

Haven rotates the key on its own schedule (90 days by default) without restarting Canvas. **A conversation that
already exists keeps its old key and stops working after a rotation, also after a restart. Pick its model again in
that conversation to give it the new key.** Haven does not rotate while a conversation is running, or while Canvas is
stopped; it tries again later. If you edit or delete the connection in Canvas, the next rotation stops until you
choose to replace the outside value. From the command line:

```bash
sudo python3 -IB ./scripts/haven-secrets.py create developer --app canvas
sudo python3 -IB ./scripts/haven-secrets.py rotate developer --app canvas
```

**Other provider key and GitHub token.** For another provider, enter this persona's own
provider key in Canvas settings. Also enter a fine-grained GitHub token limited to the repositories you
choose (no organisation-wide or `repo`-everything token). Canvas encrypts stored
settings with the persona's settings-encryption key. Provisioning generates that
key once, when `canvas/` is new and empty, in
`.secrets/canvas-settings-key` (root-only, `0600`), and renders
`.secrets/canvas-env` (persona-owned, `0400`) which the container reads at start.
A reconcile never regenerates it and nothing prints it. Backups capture both
`.secrets` and `canvas/`; if the record is lost, stored provider keys cannot be
read and must be entered again. A persona whose `canvas/` already holds data
without a key record gets no new key: restore the record first (see
[declared persona app data](../backup/README.md#declared-persona-app-data)).

### FileBrowser sign-in

The file browser has no password. You open
`https://<persona>-files.<TLS_DOMAIN>` with your Haven sign-in, also while the
old Haven password is switched back on. Only the persona's owner, or an admin
with a current grant, gets in. Caddy hands the file browser a short statement
that the auth service signed for this persona, and passes on no cookie or
token of the browser's own.

Inside, you have the files: view, download, upload, change and delete. There are
no settings, share links or API tokens. Share links, API tokens, preferences and
history made with the old `admin` account stay in the database but are no longer
offered.

The launcher runs `scripts/persona-files-account.py` before the app starts. It
gives the local `admin` account a random password that nobody keeps, and then
removes the password copies that earlier releases stored in `.secrets`. A new
database gets this account before its first start, so that FileBrowser never
generates a password and prints it in its log. If the step fails, the file
browser stays stopped, the other apps start, and running the launcher again
repeats it. It needs the sign-in's public key,
`/etc/haven/statement/files.pub`, which the auth service writes.

Disabled personas and archives never start, so `scripts/persona-reconcile.sh`,
which every deploy runs, cleans them too. Unencrypted archives are cleaned then;
encrypted ones when they are restored. A locked persona does not fail a deploy:
it is reported, cannot be opened, and is cleaned by the next start or deploy
after its unlock, and `sudo ./doctor.sh` warns until then. Any other persona that
could not be cleaned fails the reconcile, and doctor fails while a readable copy
is left. A file browser that is paused (the nightly backup) or restarting is not
touched: run the step again afterwards, or stop that container first.

If the sign-in's key is missing, `persona-hermes.sh` starts the other apps and
then exits with status 1, so a deploy reports a failure.

The console's **Set**, **Reset** and **Reveal password** for this app no longer
serve any purpose and are being removed.

The first deploy of this release also runs `scripts/persona-routes.sh` once, so
that Caddy uses the file browser's own rule. That script checks that every
persona route, signed out, redirects to the Haven login. If one does not, the
new route files stay in place, the script names the address and the deploy
reports a failure. Fix that route and deploy again.

**Going back to an earlier release** leaves the random password in place, so
nothing is printed and no default works, and leaves the new route files, which
pass no password sign-in on. After the older release has deployed, for each
persona with a file browser:

1. On the host, run `sudo ./scripts/persona-routes.sh` from that release.
2. Reset the password in its console, then disable and enable the persona.

Do step 1 before going back further than the release that added
`persona_files_signed`: Caddy cannot load a route that names a rule it does not
have.

### 4. Turn internet access off or on

Internet access is on by default. Turning it off keeps same-persona traffic and
the authenticated browser route working.

```bash
sudo sh -c 'd=/etc/haven/personas/research.env
next="$(mktemp)"
./scripts/persona-hermes.sh internet-off < "$d" > "$next" &&
  install -m 0600 "$next" "$d" &&
  ./scripts/persona-hermes.sh reconcile < "$d"
rm -f -- "$next"'
```

Use `internet-on` to turn it back on. The setting stays in the declaration, so
later deployments keep it.

A persona has one network setting, written as `PERSONA_INTERNET`:

| Setting | `PERSONA_INTERNET` | Verb | Reaches |
| --- | --- | --- | --- |
| Internet | `true` (the default) | `internet-on` | Public IPv4 only |
| LAN only | `lan` | `lan-only` | `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16` |
| Tailscale only | `tailscale` | `tailscale-only` | `100.64.0.0/10` |
| Off | `false` | `internet-off` | Nothing outside the persona |

LAN only and Tailscale only have no public internet and use IP addresses, not
names: personas use public DNS, which both block. Use them with a model server
on that network (for example Ollama on a home server). Another persona and the
Pi itself stay blocked in every setting, and nothing on the LAN or tailnet can
open a connection to a persona. Tailscale only needs Tailscale up on the Pi
(`tailscale0`); if it is not, the persona starts with no outside access or not at
all. A compromised app in a LAN-only or Tailscale-only persona can reach every
device on that network, so those devices' own firewalls are the limit (ADR-0008).
Use `lan-only` or `tailscale-only` the same way as `internet-off` above.

### 5. Change, update or disable apps

Edit `PERSONA_APPS` in the declaration, then run step 2 or wait for the next
deployment.

- **Add an app:** append its name. Provisioning creates its private directory.
- **Remove an app:** delete its name. Its container is removed. Its directory
  and `projects` are kept, and adding it back later reuses them.
- **Update an app:** merge a changed definition or image pin through a pull
  request. The deployment recreates only that app.
- **Disable the persona:** set `PERSONA_APPS=`. All its containers stop. Its
  identity, data and network stay. To re-enable it, restore the app list.
- **Retire the persona:** disable it, then archive it with
  [step 8](#8-archive-or-restore-a-persona). Do not just delete the
  declaration. Haven never deletes persona data.

To remove an app's browser route, remove the app and run
`sudo ./scripts/persona-routes.sh research`. A persona with no routed apps,
including a disabled one, has its `.caddy` file removed.

**Upgrading from a FileBrowser-only route:** route addresses now come from a
larger per-persona range. The first reconcile after the upgrade restarts a
persona that has FileBrowser to move it to its new network and address. Then
run `sudo ./scripts/persona-routes.sh` to replace each old
`import persona_files ...` line with the derived `import persona_app ...`
line(s) and reload Caddy. The hostname stays `<persona>-files`. Until then,
the browser route fails closed with a gateway error.

**Upgrading to the Hermes WebUI route:** Hermes now has a reserved address on
slot 4. The first reconcile after the upgrade restarts Hermes once on that
address; a persona whose network had no route range is stopped and moved to
its `/28` first. Hermes' data in `persona/` is kept. Then run
`sudo ./scripts/persona-routes.sh` to add the `<persona>-hermes` route.

**Upgrading to the skipped Hermes wizard:** the first reconcile, or the next
deployment, after the upgrade recreates Hermes once with the new setting.
Hermes' data in `persona/` is kept.

### Finance planner persona

A persona's Hermes can carry extra tools ("capabilities", ADR-0008). Two exist:

| Id | What it adds | Network |
| --- | --- | --- |
| `finance-calc` | Financial calculator tools | None |
| `owl-retirement` | Owl retirement planning tools | None |

Both are third-party code built into that persona's Hermes image. Their answers are
not financial advice; check the numbers.

Add one line to the persona's declaration, after `PERSONA_INTERNET` if it is there,
then provision and reconcile it as in steps 1 and 2:

```
PERSONA_CAPABILITIES=finance-calc,owl-retirement
```

Only that persona's Hermes is rebuilt and restarted, which ends whatever it is doing.
To see what was built in:

```bash
sudo docker exec haven-persona-<persona>-hermes-1 cat /opt/haven/capabilities/selected
```

To remove a capability, edit or delete the line and reconcile again. The persona's
data is kept. If an update removes an id from the catalog, provisioning names it and
leaves the running container alone until you edit the line.

**Before rolling Haven back** to a version without capabilities, delete the line from
every declaration and reconcile: older code refuses a fourth line.

### 6. Add another persona

Repeat steps 1 to 5 with a different name. No Haven code changes are needed.
Each persona gets its own UID/GID, storage and network. Its apps cannot reach
another persona's containers, files or services.

### 7. Add a new kind of app

Add `persona-apps/<app>/compose.yml` in a pull request, following the
[app contract](README.md). For a browser route, also add
`persona-apps/<app>/route` with one WebUI port. The launcher rejects
definitions that break the contract before it changes anything. After the PR
merges, add the app name to a declaration. `sample-web` is a worked example. Some products also need their
own setup inside the app after the first start.

### 8. Archive or restore a persona

Archiving takes a persona you no longer use out of service without deleting
anything. Disable it first ([step 5](#5-change-update-or-disable-apps)) and
deploy, so its apps are stopped. Then run:

```bash
sudo ./scripts/persona-archive.sh research
```

The script reports each step:

1. It refuses an enabled persona, a running container, an invalid or reserved
   name, Canvas, and a data directory that is a symlink or a mount point.
2. It removes the persona's stopped containers, its route file (Caddy is
   reloaded), its network and its firewall rules.
3. It creates `$HAVEN_DATA_DIR/persona-archive/research-<UTC time>/`, owned by
   root with mode `0700`, and renames `research_data` into it. Nothing is
   copied. It moves an encrypted persona's key file to
   `/etc/haven/persona-keys/archived/research-<UTC time>.key`.
4. It removes the `haven-research` user and group if they are exactly what
   provisioning created and nothing runs as them. Otherwise it leaves them and
   says why. The UID/GID reservation stays, so the IDs are never reused.
5. It moves the declaration into the archive and writes an `ARCHIVE` summary
   there.

If a step fails, fix the cause and run the same command again. It resumes the
same archive. Doctor, the backup and the console stop listing the persona.

**Backups.** New backups do not include the archive. Earlier snapshots still
hold the persona's data until retention expires, about six months. To keep an
archive for longer, copy it somewhere safe yourself.

**Restore an archive.** The console's **Archived personas** page runs the same
script. From the host, list the archives, then restore one by its directory
name. The persona name must not be in use:

```bash
sudo ./scripts/persona-restore.sh --list
sudo ./scripts/persona-restore.sh research-20261219T120000Z
```

`--list` reads only. It prints one tab-separated line per finished archive:
name, persona, archived time (UTC), size in bytes and `yes` or `no` for an
encrypted persona. The restore refuses anything but a name of the form
`<persona>-<UTC time>` in `persona-archive/`, an unsafe or unfinished archive,
and a persona name that already has a declaration, data directory or key file.
It renames the data directory back (never a copy, so owners and modes are kept,
including the root-only `.secrets`), moves an encrypted persona's key file back
and unlocks it, moves the declaration back, then runs
`provision-persona.sh research` and `--check`. If a step fails, the archive
directory stays and the same command resumes. It prints no secrets.

Provisioning recreates the user and group with the reserved IDs, so the files
keep their owner. The persona comes back disabled. Turn it on in the admin
console (**Re-enable persona**, then choose its apps): that starts its apps and writes its
routes. Without the console, restore its app list in the declaration, run
[step 2](#2-deploy-it) and then `sudo ./scripts/persona-routes.sh research`.

**Matrix accounts** ([ADR-0015](../docs/haven/adr/0015-matrix-chat.md)). If the persona's Hermes has
Matrix accounts, archiving locks them on the server (they stay signed in, so nothing is lost) and restoring
unlocks them. A new persona with the same name does not get them. Archive and restore do not wait for the
Matrix server: they then say `lock pending` or `unlock pending`, and Haven retries every 15 minutes while
Matrix is on. The admin console shows these words on the job, and what is still open on **Status**
(`sudo ./scripts/matrix-cleanup.py list`). If restore says `connect again`, the server no
longer has that account. A restore from backup has no Matrix keys: connect the persona again (**Matrix** in the
admin console).

**Encrypt an existing persona (opt-in).** New personas are always encrypted
and need the host marker `/etc/haven/persona-encryption`. An older
plaintext persona stays as it is until you migrate it, one at a time:

```bash
sudo ./scripts/persona-encrypt.sh research
```

It refuses without the marker, without a declaration, for a symlinked or
mounted data directory, for a staging directory it did not make, and while the
persona still has containers. It stops the persona's apps, copies
`research_data` into `research_data.encrypting` (a new key, owners, modes and
timestamps kept, `.secrets` included, no symlinks followed, no mount points
crossed), compares the two trees, renames the plaintext directory to
`research_data.plaintext` and the copy into place, then runs the provisioning
check and reconciles the apps. It never deletes the plaintext: it prints the
command to remove it once you have checked the persona works. Plaintext written
before the migration may still survive in flash cells; migration protects what
is written afterwards. If a run fails before the renames, the same command
removes its own staging directory and key and starts again. After the renames,
the same command repeats the check and reconcile. It prints no secrets or keys.

**Remove an archived persona from backups.** The console's **Also remove from backups** option on
delete does this (the steps below are the fallback). See
[Delete a persona or an archive](#delete-a-persona-or-an-archive). The admin agent never holds
the backup password or the R2 keys; it asks `haven-backup-forget.service` to rewrite every snapshot
without the persona and prune ([how it works](../backup/README.md#removing-a-persona-from-backups)).
The job page shows the result for each persona: removed, busy (the nightly backup was running; ask
again), or **blocked by Object Lock**. Snapshots keep the persona's name and UID/GID in
`env/persona-identities`, which holds no data.

If the bucket uses [R2 Object Lock](../backup/README.md#ransomware-resistance), the Pi's token
cannot delete, so the console reports `blocked by Object Lock`: the data stays in R2 until its lock
expires. Do it by hand from the trusted machine that runs retention. Load the restic repository
environment as in [recovering a single file](../backup/README.md#recovering-a-single-file), then
rewrite every snapshot without the persona and prune:

```bash
restic rewrite --dry-run --exclude '/**/files/personas/research'
restic rewrite --forget --exclude '/**/files/personas/research'
restic prune
```

Run the dry run first and check that it lists only the persona's files. Prune is slow on a Pi.
Pause the backup timers on the Pi while this runs.

The console's **Delete** (see [Delete a persona or an archive](#delete-a-persona-or-an-archive))
removes the data on the Pi, and from backups only when **Also remove from backups** is ticked. The command line below never touches
backups, so run the steps above afterwards if the
data must leave them too. As a root-only command line equivalent, `sudo scripts/persona-delete.sh
--archive NAME` or `--persona NAME` does the same as the console job.

### Import a Hermes profile into a persona

One-time move of a named profile (for example `ciso`) from the shared Haven
Hermes into a persona that runs Hermes ([ADR-0003](../docs/haven/adr/0003-ciso-persona.md)).
It copies the profile's scheduled jobs, the credentials those jobs use and the
profile's chats. It copies nothing from other profiles, and not the shared
WebUI login. Run it as root on the host. The persona must be new and empty:
created normally (console, app `hermes`, internet on), with no chats or jobs yet.

1. **Check first.** This reads only and changes nothing:

   ```bash
   sudo ./scripts/persona-import-hermes-profile.sh ciso ciso
   ```

   The first name is the persona and the second is the Hermes profile. It lists
   each job (name, schedule, enabled state, delivery type), the **names** of the
   credentials and where each comes from, the chat counts, and anything the
   persona cannot satisfy. It never prints a key value, a prompt or chat text.
   Read the list against what you expect. `BLOCKED` lines must be fixed first.
   A delivery credential gap names the platform and the job and field
   (`deliver` or `failure_deliver`) that needs it, never the destination. `origin`
   resolves to the platform of the job's origin, or to local when it has none.
   `webui` (a job made in a WebUI chat) needs no credential, but the pinned Hermes
   has no `webui` delivery, so the check lists it as `no credential needed` and adds
   a `WARNING` naming the job and field: that delivery fails on every run and the
   output stays in the job's saved output. Any other unknown platform stays
   `BLOCKED`.
   `WARNING` lines (a job that uses `/agent-repos`, the shared stack network or a
   tailnet address, which a persona does not have) need you to decide.
2. **Import.** The persona's apps are stopped for the copy and started again
   at the end:

   ```bash
   sudo ./scripts/persona-import-hermes-profile.sh --apply ciso ciso
   ```

   Add `--accept-warnings` once you have read the warnings. If a credential
   cannot be found the script stops and names it. `--allow-unresolved NAME`
   accepts that one gap, for a name the script cannot check. While it runs it
   holds the persona apply lock, so a deployment waits and a console change is
   refused, and it holds the data directory lock, so provisioning waits. If
   either is busy it says what it is waiting for and gives up after two minutes
   with nothing changed. Run it inside `tmux` and run it again when the other
   change has finished.
3. **Check it.** Open `https://ciso-hermes.<TLS_DOMAIN>`, choose the `ciso` profile
   and open a few old chats. Run the digest once by hand and compare it with a
   recent one. Keep the shared profile in place until the digest has arrived
   from the persona for at least three days in a row.

What the script does to the shared Hermes: it parks the profile (Hermes' own
`gateway.parked` marker, so the shared gateway stops serving the profile's chat
adapters and jobs) and pauses its jobs, and changes nothing else there. A job is
never live in both places: the copy's jobs start only after the source is
verified paused, and a crash, an interrupted run or a reboot leaves at most one
live copy. To run it again after an interruption, repeat step 2.

**Roll back.** This stops the persona, pauses its copy and then resumes the
original jobs in the shared Hermes. It leaves the persona stopped and its copy
paused:

```bash
sudo ./scripts/persona-import-hermes-profile.sh --rollback ciso ciso
```

A rolled-back persona cannot be imported into again. Delete it and create a new
one first. The script refuses a persona that already has chats, jobs or another
profile, a locked persona and one that is not encrypted. The copy is private to
the persona (its own UID, modes `0700` and `0600`) and is never staged outside
its encrypted directory. The import does not delete anything: deleting the old
profile and the shared Hermes is a separate owner step after the digest check.

## Persona owners

Every persona has one owner: a `PERSONA_OWNER` line in its root-owned declaration, holding Kanidm's permanent user
ID ([ADR-0016](../docs/haven/adr/0016-multi-user-login.md)). Create, change, disable, archive, restore and backup keep
it. A missing or malformed owner means nobody: `doctor.sh` and `persona-owner.py status` name it.

Give today's personas and archives to the owner of Haven, once. It needs Kanidm to be on, looks up your Kanidm account,
shows what it will change and asks you to type the name. It restarts nothing and changes no Matrix pairing. Running it
again changes nothing, unless a persona was since added by hand without an owner. From then on a new persona made in the
console belongs to the owner of Haven, until the console knows who is asking (#686).

```bash
sudo ./scripts/persona-owner.py assign YOUR_KANIDM_NAME
sudo ./scripts/persona-owner.py status
```

**A persona's Matrix profiles obey its owner's Matrix account.** For the owner of Haven that is the account marked as
theirs under **Accounts**. Link another person's account once; changing a link is not possible yet.

```bash
sudo ./scripts/persona-owner.py link THEIR_KANIDM_NAME THEIR_MATRIX_ACCOUNT
```

**Moving a persona** gives the new owner its chats, files and stored keys. An admin proposes it; nothing changes until
the current owner agrees, and `accept` is run only when they do:

```bash
sudo ./scripts/persona-owner.py move PERSONA NEW_OWNER
sudo ./scripts/persona-owner.py accept PERSONA CURRENT_OWNER --restart
sudo ./scripts/persona-owner.py cancel PERSONA      # instead, to drop the proposal
```

Accepting signs the persona's Matrix accounts out, removes everyone from their rooms (nothing is purged, and phones
keep what they stored) and changes the owner. The new owner connects again under **Agents**, which makes a new room and
needs a new code.

Haven writes `/etc/haven/access/map.json` (persona hostname, owner, any running grant and who the owner of Haven is)
for the login service, which decides by it who may open what.

### Who may open what

The login service checks every request by its hostname
([ADR-0016](../docs/haven/adr/0016-multi-user-login.md#where-access-is-checked)):

- **Open WebUI, Ollama, the status pages and the console** are for admins.
- **The hub**, `https://hub.<TLS_DOMAIN>/`, opens for everyone signed in and links only what you may open (#691).
- **A persona's apps** are for its owner, or for an admin while the owner's grant lasts (the console cannot make a
  grant yet, #686). A persona without an owner opens for nobody.
- **The old password login** (`kanidm.py sign-in off`) is the owner of Haven: their own personas, never anyone else's.
  Until `persona-owner.py assign` has recorded that owner, which needs Kanidm, no persona opens with it or otherwise.
- A persona you may not open behaves like a name that does not exist: a page goes to the hub, anything else gets
  "not found". Access opened on a grant, a live connection included, is cut after 4 minutes at most.

**If your own persona sends you to the hub**, check that you signed in with the Kanidm account that owns it, then
write the map again. A missing or damaged map opens no persona, while the console and the other Haven pages still work:

```bash
sudo /opt/haven/scripts/persona-owner.py status
sudo /opt/haven/scripts/persona-owner.py map
sudo docker logs haven-auth 2>&1 | grep "access map"
```

A deploy writes the map before it starts the login service, and stops if it cannot.

**Rolling back to a Haven without owners:** older code refuses a declaration with this line. Remove the lines first,
then deploy the older version:

```bash
sudo sh -c 'sed -i "/^PERSONA_OWNER=/d" /etc/haven/personas/*.env'
sudo sh -c 'sed -i "/^PERSONA_OWNER=/d" HAVEN_DATA_DIR/persona-archive/*/*.env'   # your data directory
sudo rm -rf /etc/haven/owners /etc/haven/access /etc/haven/statement
```

## Backups and recovery

The nightly system-mode backup copies every directory under each persona's
data root, including disabled apps' directories. Doctor reports whether the
latest capture covered each persona. A full `restore.sh` leaves persona data
untouched. To restore one persona, follow
[restoring persona data](../backup/README.md#declared-persona-app-data).

After a host reboot, persona apps stay stopped until the next deployment. To
start them sooner, run `persona-hermes.sh reconcile` for each declaration.
With persona encryption enabled (the `/etc/haven/persona-encryption` marker,
ADR-0011) the boot units unlock encrypted personas and start the declared apps
after a reboot with no owner action. Restoring an archive of a plaintext
persona still works (it is not a create): the persona then shows as
unencrypted on the Encryption page, where **Encrypt** migrates it.

Each deploy installs what encryption needs and a script may install:
`python3-cryptography` (and `rpi-eeprom` on a Pi 5) and both boot units.
Until the marker exists, the install output and `sudo ./doctor.sh` list what
is left, in order: the scratch Pi 5 test and the backup checks on real
hardware, `tune2fs -O encrypt` on the unmounted data filesystem, programming
the Pi 5 OTP key (it cannot be undone), then creating the marker. No script,
deploy or the admin agent runs these. Doctor says "Ready: create the marker"
once the first steps it can check are done.

## Limitations

- Each routed app has one browser port behind the shared Haven login. A
  persona can have at most six routed apps. Apps have no Haven session of
  their own, so each app's own login, if any, still applies. The Hermes WebUI
  has none, so the Haven login is its only gate.
- Only apps with a reviewed definition in `persona-apps/` can run. Arbitrary or
  privileged images, published ports and host mounts are rejected.
- All apps in one persona share its identity and `projects` folder. Use a
  separate persona for anything that must be kept apart.
- Only admins can sign in to Haven, until the last part of multi-user sign-in (#687).
