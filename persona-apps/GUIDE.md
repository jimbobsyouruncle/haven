# Persona operator guide

A persona is a named, isolated workspace. It has its own non-root UID/GID,
private storage and private Docker network. You choose its name, purpose and
apps. "Assistant", "finance" and "research" are only example names. Apps in one
persona share its identity, its `projects` folder and its network. Other
personas cannot reach them. Run every command below as the host administrator
from the deployed checkout, `/opt/haven`.

The detailed reference is in [deploying a persona](../deploy/README.md#declaring-an-additional-persona),
the [app contract](README.md) and [restoring persona data](../backup/README.md#declared-persona-app-data).

## Available apps

| App | What it does | Browser access |
| --- | --- | --- |
| `hermes` | Hermes agent and WebUI with private state in `persona/` | `https://<persona>-hermes.<TLS_DOMAIN>` after Haven login (WebUI only; the gateway API stays unreachable) |
| `files` | FileBrowser Quantum over the `projects` folder | `https://<persona>-files.<TLS_DOMAIN>` after Haven login |
| `sample-web` | Synthetic read-only listing of `projects` at `http://sample-web:8000/` on the persona network | `https://<persona>-sample.<TLS_DOMAIN>` after Haven login |

`sample-web` exists to show that a second app and its browser route need only
its own reviewed `compose.yml` and `route` files. Enable it only to try the
workflow.

## 1. Create a persona

Write a declaration with the persona name, its apps and its internet setting.
Keep credentials out of it.

```bash
sudo install -d -m 0755 /etc/haven/personas
printf 'PERSONA_ID=research\nPERSONA_APPS=hermes,files\nPERSONA_INTERNET=true\n' |
  sudo install -m 0600 /dev/stdin /etc/haven/personas/research.env
```

The file name must match `PERSONA_ID`. Names use lowercase letters, digits and
hyphens. `canvas` is reserved for Agent Canvas.

## 2. Deploy it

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

## 3. Configure and use each app

Each app keeps its own settings and credentials in its private directory. One
app's configuration does not affect another's.

- **Hermes:** open its command line with
  `sudo docker exec -it "$(sudo docker ps -q --filter label=com.docker.compose.project=haven-persona-research --filter label=com.docker.compose.service=hermes)" hermes`.
  Hermes reads provider keys from `research_data/persona/.env`. Edit that file
  as root and keep it owned by the persona UID with mode `0600`. Then restart
  the persona's apps with
  `sudo sh -c './scripts/persona-hermes.sh up < /etc/haven/personas/research.env'`.
  Reconcile alone does not restart an unchanged app.
- **Browser routes (Hermes, FileBrowser, `sample-web`):** after reconcile, write the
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
  sign in to Haven. Then create FileBrowser's own account. The Hermes WebUI
  has no login of its own and keeps its chat history in `persona/`, apart from
  the shared Haven Hermes.
- **Hermes first run in the browser:** open `https://research-hermes.<TLS_DOMAIN>`.
  The first-run wizard is skipped, because the WebUI refuses it from behind
  Caddy. Go to **Settings**, **Providers**, enter this persona's own API key,
  then choose a model. The WebUI writes the key to `research_data/persona/.env`,
  not to the shared Haven Hermes. A cloud provider needs `PERSONA_INTERNET=true`
  (step 4). Never set `HERMES_WEBUI_ONBOARDING_OPEN` or
  `HERMES_WEBUI_TRUST_FORWARDED_FOR` to bring the wizard back: they would also
  open the embedded terminal and first-password setup to the browser, and the
  deployment refuses them.
- **Shared files:** Hermes sees `projects` as `/root/workspace` and FileBrowser
  as `/folder`. Files saved there survive container updates and recreation.

## 4. Turn internet access off or on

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

## 5. Change, update or disable apps

Edit `PERSONA_APPS` in the declaration, then run step 2 or wait for the next
deployment.

- **Add an app:** append its name. Provisioning creates its private directory.
- **Remove an app:** delete its name. Its container is removed. Its directory
  and `projects` are kept, and adding it back later reuses them.
- **Update an app:** merge a changed definition or image pin through a pull
  request. The deployment recreates only that app.
- **Disable the persona:** set `PERSONA_APPS=`. All its containers stop. Its
  identity, data and network stay. To re-enable it, restore the app list.
- **Remove the declaration:** disable the persona first. Haven never deletes
  persona data.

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

## 6. Add another persona

Repeat steps 1 to 5 with a different name. No Haven code changes are needed.
Each persona gets its own UID/GID, storage and network. Its apps cannot reach
another persona's containers, files or services.

## 7. Add a new kind of app

Add `persona-apps/<app>/compose.yml` in a pull request, following the
[app contract](README.md). For a browser route, also add
`persona-apps/<app>/route` with one WebUI port. The launcher rejects
definitions that break the contract before it changes anything. After the PR
merges, add the app name to a declaration. `sample-web` is a worked example. Some products also need their
own setup inside the app after the first start.

## Backups and recovery

The nightly system-mode backup copies every directory under each persona's
data root, including disabled apps' directories. Doctor reports whether the
latest capture covered each persona. A full `restore.sh` leaves persona data
untouched. To restore one persona, follow
[restoring persona data](../backup/README.md#declared-persona-app-data).

After a host reboot, persona apps stay stopped until the next deployment. To
start them sooner, run `persona-hermes.sh reconcile` for each declaration.

## Limitations

- Each routed app has one browser port behind the shared Haven login. A
  persona can have at most six routed apps. Apps have no Haven session of
  their own, so each app's own login, if any, still applies. The Hermes WebUI
  has none, so the Haven login is its only gate.
- Only apps with a reviewed definition in `persona-apps/` can run. Arbitrary or
  privileged images, published ports and host mounts are rejected.
- All apps in one persona share its identity and `projects` folder. Use a
  separate persona for anything that must be kept apart.
- Haven has one owner login. There is no per-persona or multi-user sign-in.
