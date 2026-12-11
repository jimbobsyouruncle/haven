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
| `hermes` | Hermes agent with private state in `persona/` | None. Use it from a shell, or through a messaging gateway you configure |
| `files` | FileBrowser Quantum over the `projects` folder | `https://<persona>-files.<TLS_DOMAIN>` after Haven login |
| `sample-web` | Synthetic read-only listing of `projects` at `http://sample-web:8000/` on the persona network | None |

`sample-web` exists to show that a second app needs only its own reviewed
`compose.yml`. Enable it only to try the workflow.

## 1. Create a persona

Write a declaration with the persona name, its apps and its internet setting.
Keep credentials out of it.

```bash
sudo install -d -m 0755 /etc/haven/personas
printf 'PERSONA_ID=research\nPERSONA_APPS=hermes,files\nPERSONA_INTERNET=true\n' |
  sudo install -m 0644 /dev/stdin /etc/haven/personas/research.env
```

The file name must match `PERSONA_ID`. Names use lowercase letters, digits and
hyphens. `canvas` is reserved for Agent Canvas.

## 2. Deploy it

The next owner-merge deployment provisions and starts every declaration. To
apply one now:

```bash
d=/etc/haven/personas/research.env
sudo ./scripts/provision-persona.sh --declaration < "$d"
sudo ./scripts/persona-hermes.sh reconcile < "$d"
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
  the persona's apps with `sudo ./scripts/persona-hermes.sh up < "$d"`.
  Reconcile alone does not restart an unchanged app.
- **FileBrowser:** add the HTTPS route once. Reconcile prints a line such as
  `Caddy route: import persona_files research <address>`. Save the
  `import ...` part as root-owned `$HAVEN_DATA_DIR/caddy/persona-files/research.caddy`
  and reload Caddy:
  `sudo docker exec haven-proxy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile`.
  Open `https://research-files.<TLS_DOMAIN>`, sign in to Haven, then create
  FileBrowser's own account.
- **Shared files:** Hermes sees `projects` as `/root/workspace` and FileBrowser
  as `/folder`. Files saved there survive container updates and recreation.

## 4. Turn internet access off or on

Internet access is on by default. Turning it off keeps same-persona traffic and
the authenticated browser route working.

```bash
d=/etc/haven/personas/research.env
next="$(mktemp)"
sudo ./scripts/persona-hermes.sh internet-off < "$d" > "$next" &&
  sudo install -m 0644 "$next" "$d" &&
  sudo ./scripts/persona-hermes.sh reconcile < "$d"
rm -f -- "$next"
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

To remove FileBrowser's browser route, delete the persona's `.caddy` file and
reload Caddy.

## 6. Add another persona

Repeat steps 1 to 5 with a different name. No Haven code changes are needed.
Each persona gets its own UID/GID, storage and network. Its apps cannot reach
another persona's containers, files or services.

## 7. Add a new kind of app

Add `persona-apps/<app>/compose.yml` in a pull request, following the
[app contract](README.md). The launcher rejects definitions that break the
contract before it changes anything. After the PR merges, add the app name to
a declaration. `sample-web` is a worked example. Some products also need their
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

- FileBrowser is the only app with a browser route. A route for any other app
  needs a separate owner-approved firewall and Caddy change.
- Only apps with a reviewed definition in `persona-apps/` can run. Arbitrary or
  privileged images, published ports and host mounts are rejected.
- All apps in one persona share its identity and `projects` folder. Use a
  separate persona for anything that must be kept apart.
- Haven has one owner login. There is no per-persona or multi-user sign-in.
