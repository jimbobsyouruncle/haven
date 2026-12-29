# Deploy Haven on Jarvis

An eligible protected-main merge triggers [Deploy Control Plane](../.github/workflows/deploy.yml). GitHub validates the exact merge and waits for the pinned sandbox image. It connects over Tailscale using the pinned SSH host key and the restricted `haven-deploy` account. The root systemd service independently checks the active deployment and exact current main, then reconciles the installed checkout and Compose stack. Documentation-only merges skip deployment.

The service holds the deployment locks through installer and health checks. An unsuccessful command fails the unit and the GitHub job. Inspect the failing step on Actions or locally with:

```bash
sudo journalctl -u "haven-deploy@${sha}.service" --no-pager
```

The unit also writes the attempt log at `$HAVEN_LOG_DIR/deploy/$sha.log`. An authorized retry can run against the resulting state. For the same current main commit, rerun **all jobs**. If main has moved, deploy an eligible merge of the fix. Retain the live data in place during diagnosis.

## One-time Jarvis bootstrap

Run from an owner shell on Jarvis after reviewing and merging the replacement PR. Set `sha` to that PR's full **merge commit** from GitHub while it is current main. The driver checks the installed canonical layout, restricted SSH entry point, exact SHA and required PR checks before changing the installed checkout. It uses the same locks and reconciliation as normal deployment. The old journal is inert.

```bash
sudo -i
set -e
sha=REPLACE_WITH_FULL_MERGE_SHA
work="$(mktemp -d /root/haven-deploy.XXXXXXXX)"
trap 'rm -rf -- "$work"' EXIT
git clone --single-branch --branch main https://github.com/jimbobsyouruncle/haven.git "$work"
test "$(git -C "$work" rev-parse HEAD)" = "$sha"
python3 -IB "$work/scripts/deploy-host.py" --bootstrap "$sha"
exit
```

If bootstrap fails, read its reported step and rerun the same bootstrap after fixing the cause. The next eligible merge uses the unchanged SSH entry point and the replacement systemd unit installed by the bootstrap.

## Storage and recovery

Keep `/opt/haven` for application code and generated configuration. The canonical layout under `/etc/haven` points outside that checkout for persona state, application data, project trees, backups and credentials. Routine reconciliation preserves the existing Compose project, mount paths, and user and group IDs. It never removes persistent volumes or restores a database. A changed service can restart. A failed attempt can leave services partially updated or unavailable.

For disaster recovery:

1. Prepare the host using [bootstrap](../scripts/bootstrap.sh) and obtain a fresh checkout of an approved commit compatible with the snapshot. Use the same persona identities and destination paths from the protected recovery records.
2. Recreate access to the encrypted backup repository independently of the old host or checkout. Rehearse using `backup/restore.sh --test --snapshot SNAPSHOT_ID` from the fresh checkout. For a real restore, follow the [backup runbook](../backup/README.md#restoring) to restore protected configuration and persistent data.
3. Reconcile with `install.sh` against the restored layout and verify with `doctor.sh`, the sandbox firewall check, and the configured HTTPS and authentication routes. Verify the backup timer and a successful snapshot after recovery.

Schema and storage changes can make an older application revision incompatible with live data. Review the migration, confirm a compatible snapshot, and make a deliberate restore decision before replacing live data.

## Declaring an additional persona

**Encryption comes first on a fresh host.** Every new persona is encrypted
(ADR-0011), and `provision-persona.sh` and the console refuse to create one
until the owner has finished the encryption host steps and created
`/etc/haven/persona-encryption`. Run `sudo ./doctor.sh` to see the steps that
remain, then create the first persona. Existing personas are not affected.

Keep one operator-reviewed, credential-free declaration per additional persona.
Use these literal settings in order. The third line is optional and defaults to `true`.
`PERSONA_APPS` lists enabled apps, comma-separated. Each must have a reviewed
definition in [persona-apps](../persona-apps/README.md).

```dotenv
PERSONA_ID=research
PERSONA_APPS=hermes
PERSONA_INTERNET=true
```

### Deployment reconciliation

Save each declaration as root-owned `/etc/haven/personas/<PERSONA_ID>.env`,
mode `0600`, in a root-owned `0755` directory. The web admin console's host
agent writes new declarations this way and keeps an existing file's mode.
Deployment also accepts an existing `0644` declaration: it requires a
root-owned file that is not group- or other-writable. The file name must match
`PERSONA_ID`. Each owner-merge deployment provisions and reconciles every
declaration after `install.sh`. Compose recreates only changed or newly enabled
services, removes the containers of disabled apps and starts stopped ones after
the persona firewall is verified. Running, unchanged services and other
personas keep running. A persona network that must be replaced, for example
when FileBrowser is first enabled, restarts that persona only. A failed
persona fails the deployment after the others have been reconciled.

To change a persona, edit its declaration with `sudoedit`, which keeps the
file's owner and mode, and run the same reconciliation now or wait for the next
deployment. Your shell, not `sudo`, opens a `<` redirect, so read a `0600`
declaration inside a root shell:

```bash
sudo sh -c './scripts/provision-persona.sh --declaration < /etc/haven/personas/research.env'
sudo sh -c './scripts/persona-hermes.sh reconcile < /etc/haven/personas/research.env'
```

Run `sudo ./doctor.sh` to check personas. Without root, Doctor cannot read a
`0600` declaration. It reports that persona as not readable, without a failure,
and skips its identity, app and backup checks.

- **Enable** an app by adding it to `PERSONA_APPS`. Provisioning creates its
  private directory.
- **Update** an app by merging a changed definition or image pin. The next
  deployment recreates only that service.
- **Disable** an app by removing it from the list. Its container is removed;
  its directory and the shared projects folder stay.
- **Disable the persona** with `PERSONA_APPS=`. Reconciliation stops and removes
  its containers and keeps its identity, storage and network.
- **Remove** a declaration file only after disabling it. Deployment ignores
  personas without a declaration and never deletes data.

Run these commands from a trusted checkout as the host administrator. The first
reserves a stable non-root UID/GID and creates private state and project
directories. Repeating it reconciles the same identity and storage. The second
checks the enabled persona's existing identity and storage without writing them.

```bash
sudo ./scripts/provision-persona.sh --declaration < research.env
sudo ./scripts/provision-persona.sh --declaration --check < research.env
```

Set `PERSONA_APPS=` to disable provisioning through the declaration. A disabled
declaration check validates its syntax and reports it disabled. The account,
reserved IDs, and data remain in place for re-enabling.
Canvas and Hermes run as persona apps and follow the persona deployment path.

### Running a declared Hermes instance

The root-only launcher checks the provisioned identity and storage and the
declared app definitions, then starts the enabled apps on one private bridge
after the host firewall is verified.
Containers on the same persona bridge can communicate freely. Internet-enabled
personas use public IPv4 via the host's public uplink. Local host services,
other Docker bridges, other personas, and Docker-published port forwarding
are blocked. Leave the project stopped after a host reboot until the launcher
has reapplied its rules. Persona services have no published ports.

```bash
sudo ./scripts/persona-hermes.sh up < research.env
sudo ./scripts/persona-hermes.sh down < research.env
```

To turn internet access off, update the operator-owned declaration from
`internet-off` and reapply it. Use `internet-on` to turn it back on. Save the
updated file before reapplying so the policy survives restart. A mode change
reapplies firewall rules and recreates the persona's containers while
retaining their addresses, state, projects and identity reservations. The
first start after upgrading from an internal bridge replaces that bridge.
Teardown also retains the persona's data. Persona apps stay stopped after a
host restart until the next deployment or `reconcile` reapplies the firewall.
Once the owner creates `/etc/haven/persona-encryption` (ADR-0011, required
before any new persona), `haven-persona-keys.service` unlocks encrypted personas at boot and
`haven-persona-start.service` then runs `reconcile` for every declaration. A
persona that cannot unlock stays locked and stopped; check
`systemctl status haven-persona-keys`.

```bash
next="$(mktemp ./research.env.XXXXXXXX)"
if sudo ./scripts/persona-hermes.sh internet-off < research.env > "$next"; then
  mv -- "$next" research.env
  sudo ./scripts/persona-hermes.sh up < research.env
else
  rm -- "$next"
fi
```

## Matrix chat (off until you turn it on)

A private chat server for your home network and Tailscale
([ADR-0015](../docs/haven/adr/0015-matrix-chat.md)). The server cannot read
your messages.

**Before you start:** HTTPS with DNS validation, persona encryption set up
(`/etc/haven/persona-encryption` and the device key), and 5 GiB free.

1. In Pi-hole, add a Local DNS record: `matrix.<TLS_DOMAIN>` to the Pi's
   address, as you did for the other names. Do the same for Tailscale devices if
   they do not use Pi-hole.
2. On the Pi, in `/opt/haven`, run `sudo ./scripts/matrix-server.sh enable`.
   Type the domain when asked. **It can never be changed**: accounts look like
   `@you:<TLS_DOMAIN>`. The command deploys Haven and waits for the server.
3. Make your account and mark it as yours:
   `sudo ./scripts/matrix-admin.py account-add NAME --password-stdin`, then
   `sudo ./scripts/matrix-admin.py owner NAME`. Use a password of 16 characters
   or more that you use nowhere else. If you already made your account with the
   old `create-owner` command, run only `owner NAME`.
4. Sign in with Element X. The admin console's **Matrix** page has a QR code and
   a link under **Add a phone** that fill in the server (on iPhone also your user
   name). Or enter server `https://matrix.<TLS_DOMAIN>`, your user name and that
   password. Save the app's recovery key in your password manager.
5. Run `sudo ./doctor.sh`.

**After that, use the admin console.** Its **Matrix** page adds, renames and removes accounts, resets passwords, signs
devices out, disables and enables accounts, lists every room, makes and deletes groups and changes their members, and
shows the server's state and restarts it.
The same account changes from the command line: `accounts` lists them, and
`account-add`, `account-rename`, `password-reset`, `account-disable`,
`account-enable` and `account-remove NAME --confirm NAME` change them. Each
prints one line of JSON. Without `--password-stdin` a password is generated and
shown once. A reset signs out every device. A removed name can never be used
again, and no account can be disabled or removed until one is marked as yours.
The first change makes Haven's own `@haven-admin` account, which restarts the
chat server twice. `accounts` never does; before that change it answers
`not_set_up`.

**Devices and groups:** `account-devices NAME` and `device-remove NAME DEVICE`
(or `--all`) show and sign out devices. `groups` lists every room.
`group-create TITLE --admin NAME --member NAME` makes a private, encrypted group
of at most 20, and `group-add` and `group-remove` change one made this way, by
the room ID from `groups`. Put
the ID in single quotes, because it starts with `!`. `group-delete ROOM --confirm TITLE` deletes a group
and its messages; uploaded files stay, encrypted, until they expire. If a
deletion reports `delete_failed`, run it again. A group that `groups` then shows
without a name is confirmed with its room ID. Haven can
change members only while one of the group's admins is still in it. After that
it can only delete the group.

If `enable` or a command that changes something is interrupted, run it again.
`status` shows the state. After a reboot, `haven-matrix.service` unlocks and starts it.

**Persona accounts:** each Hermes profile of an encrypted persona can have its
own account and private chat with you, at most four per persona. None is made
by default.

Do this in the admin console, with no command line: **Matrix** in the sidebar, or
**Connect to Matrix** on the persona's page. After connecting, accept the chat in
Element X, press **Show code** and send the code in the chat within 10 minutes.
Pairing is needed once: again only after a disconnect,
a restore from backup or a reset of your Matrix identity. Disconnect and Remove are on the same page. The same from the command line:

```bash
sudo ./scripts/persona-matrix.py list PERSONA
sudo ./scripts/persona-matrix.py add PERSONA PROFILE NAME
sudo ./scripts/persona-matrix.py code PERSONA PROFILE
sudo ./scripts/persona-matrix.py disconnect PERSONA PROFILE
sudo ./scripts/persona-matrix.py remove PERSONA PROFILE --confirm NAME
```

`PROFILE` is `default` or a profile made in Hermes, and `NAME` the account to
make. A profile with neither an OpenRouter key nor a model provider of its own
gets the persona's key when it connects; `add` says so in `model` (`shared`,
`own`, `none`, `skipped` or `unknown`), and `list` shows `ok`, `none` or
`unknown`. To repair a connected profile that shows `none`, `disconnect` it and
`add` it again. Accept the room in your app, run `code` and send the code there within 10
minutes: from then on the profile answers only your verified devices. `add`,
`disconnect` and `remove` answer `restart_needed` when they would interrupt the
persona's running chats and tasks; add `--restart` to go on. A persona's first
account rebuilds its Hermes, which takes a while. `disconnect` signs the account
out and keeps the chat and its recovery key; the same `add` connects it again, with a new code.
`remove` deletes the account, its chat and its uploads, and frees the name. It
prints `pending` while the server has not confirmed that. If `add`, `disconnect`
or `remove` is interrupted, run it again. If `add` ends with a `chat` other than
`syncing`, check `list` after a minute, then `disconnect` and `add` again. Do
the same after restoring a persona from a backup, which holds no Matrix keys.
Several sign-ins in a row can answer `rate_limited`: wait a few minutes.

**Unfinished cleanups:** when a persona account is removed while the server
cannot be reached, what it left there stays on a root-only list and is retried
every 15 minutes. `doctor.sh` names those accounts, and
`sudo ./scripts/matrix-cleanup.py list` shows why (`run` tries at once).
An account is off the list only after the server confirmed everything is gone.

**Not backed up:** messages, files, accounts and the server's keys. If the Pi
or its disk is lost, the chat history is gone and you set Matrix up again. A
file nobody opens for 90 days is deleted from the server.

**Turn it off:** `sudo ./scripts/matrix-server.sh disable`. The server and its
web address go away; the encrypted data, its key and the name stay, and
`enable` brings them back. Nothing here deletes them. `TLS_DOMAIN` cannot be
changed afterwards: `install.sh` refuses.

**Going back to an earlier Haven release** removes the server and its address
and keeps the data.

The data is in `<HAVEN_DATA_DIR>/matrix-server`, under its own key in
`/etc/haven/service-keys/`; persona unlock never opens it. With a data
directory other than `/var/lib/haven`, the backup units' `InaccessiblePaths=`
does not cover it; the backup still never reads it.

### Persona app HTTPS access

Set `PERSONA_APPS=hermes,files` in the persona declaration, then provision and
start it using the commands above. The launcher prints one Caddy route import
per enabled app with a reviewed [browser route](../persona-apps/README.md#browser-routes),
for example `import persona_app assistant files 10.231.126.50 8080`. Use the
lines printed for your persona. Their addresses remain stable across container
recreation and internet setting changes.

On a Haven installation with authenticated HTTPS and wildcard DNS and TLS
coverage for `TLS_DOMAIN`, write those lines to the persona's route file and
apply them to the running proxy with:

```bash
sudo ./scripts/persona-routes.sh --dry-run assistant   # show the diff and commands
sudo ./scripts/persona-routes.sh assistant             # or omit the name for every persona
```

The script derives the lines from the declaration and the reviewed routes, as
the launcher does, and writes a root-owned
`$HAVEN_DATA_DIR/caddy/persona-files/assistant.caddy` atomically. It validates
and reloads Caddy through `docker exec haven-proxy`, then checks that each
route sends a signed-out request to Haven login. On a validation or reload
error it restores the previous file and exits non-zero. A second run with no
change rewrites nothing and does not reload. Keep the directory and route
files writable only by root.

Open `https://assistant-files.<TLS_DOMAIN>` and sign in to Haven before using
FileBrowser's own account. Other routed apps use `assistant-<host>`, for
example `assistant-sample` for `sample-web`. An unsigned browser should be sent
to Haven login. With `PERSONA_INTERNET=false`, the browser routes and
same-persona HTTP still work. App ports stay unpublished.

The dedicated Caddy subnet is `10.231.32.0/29`, and each persona with a browser
route reserves a `/28` from `10.231.64.0/18`. Keep those ranges clear of
existing host, VPN and Docker routes. Before #337, FileBrowser subnets came
from `10.231.0.0/19`. The first reconcile after that upgrade moves such a
persona to its `/28`; then run `sudo ./scripts/persona-routes.sh` to replace
its old `import persona_files ...` line. To remove access, remove the routed
apps or disable the persona and run the script, which removes a `.caddy` file
with no routes and reloads Caddy, before manually deleting its reserved Docker
network. The launcher retains the network on normal teardown.
