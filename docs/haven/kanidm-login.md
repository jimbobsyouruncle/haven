# The login server (Kanidm)

Part of [ADR-0016](adr/0016-multi-user-login.md). Kanidm runs at `https://id.<TLS_DOMAIN>`, on the home
network and Tailscale only. It is off until you turn it on. **Haven keeps its own password until you also
[turn on Kanidm sign-in](#sign-in-to-haven-through-kanidm).**

All commands run on Jarvis.

## Turn it on

Needed first: HTTPS by DNS (`TLS_ENABLED=yes`, `TLS_VALIDATION=dns`, `TLS_DOMAIN`) and `AUTH_ENABLED=on`.

```bash
sudo /opt/haven/scripts/kanidm.py enable                 # type the address to confirm
sudo /opt/haven/scripts/kanidm.py create-admin YOURNAME  # prints a setup link
```

**The address is permanent.** Passkeys belong to `id.<TLS_DOMAIN>`; changing the domain breaks all of them, so Haven
refuses it.

The setup link is shown once, on the terminal only, and works for 1 hour. Treat it like a password.

## The Applications page

Kanidm's Applications page shows three tiles to members of `haven_admins`, and nothing to anyone else:

| Tile | Opens |
| --- | --- |
| **Hub** | `https://hub.<TLS_DOMAIN>/`, Haven's launcher page |
| **Open WebUI** | `https://<TLS_DOMAIN>/` |
| **Administration** | `https://admin.<TLS_DOMAIN>/` |

With [Kanidm sign-in](#sign-in-to-haven-through-kanidm) on, a tile opens Haven without its old password.
Each tile is a registered client. Hub is the `haven` client that Haven signs in with, and Open WebUI the
`haven_webui` client that [Open WebUI signs in with](#sign-in-to-open-webui-through-kanidm). Administration is only a
link: Haven never reads its secret.

A deploy does not change what Kanidm has registered. After an update, apply it once. This prints no setup link:

```bash
sudo /opt/haven/scripts/kanidm.py setup
```

## Sign in to Haven through Kanidm

A deploy changes nothing about how you sign in. Once you have [enrolled](#enrol-two-passkeys-or-security-keys), turn it
on, and keep the terminal open until you have signed in from a new private window:

```bash
sudo /opt/haven/scripts/kanidm.py sign-in on     # switch to Kanidm
sudo /opt/haven/scripts/kanidm.py sign-in off    # back to the old password
sudo /opt/haven/scripts/kanidm.py status         # "Haven sign-in: Kanidm" or "password"
```

`sign-in on` refuses, and changes nothing, unless Kanidm runs, a member of `haven_admins` has a passkey or code, and the
auth service reaches Kanidm with the client secret. `sign-in off` needs neither Kanidm nor Docker: it removes one file,
and the next request uses the password. Both stay as set through a reboot and a deploy. Nothing on the web can switch.

While it is on:

- No Haven page asks for the old password, and sessions made with it stop working. Hermes and File Browser keep their
  own logins, and so does Open WebUI until you
  [switch it too](#sign-in-to-open-webui-through-kanidm).
- **Only members of `haven_admins` get in.** Everyone else is refused. A persona's apps also need you to be its
  [owner](../../persona-apps/GUIDE.md#who-may-open-what).
- A session lasts up to 24 hours. Kanidm is asked about it again at least once a minute while it is used, so a disabled
  account or a removed group ends it within a minute. An open live connection is not cut.
- If Kanidm cannot be reached, open sessions work for at most 15 more minutes and nobody new can sign in. Use
  `sign-in off`.
- **The admin console asks you to sign in again**, unless you authenticated moments ago on the way there. Its 30-minute
  idle and 8-hour limits stay.
- **Sign out** with the link in the console, or at `https://<TLS_DOMAIN>/auth/logout`. Kanidm may still know your browser; sign out there too to end that.
- A deploy that recreates the auth service ends all Haven sessions. Sign in again.

A browser that sends two Haven cookies is refused. Clear the cookies for `<TLS_DOMAIN>` and sign in again.

## Sign in to Open WebUI through Kanidm

Opening Open WebUI then signs you in with your Kanidm account. There is no second password, and your existing account,
with its chats and admin role, is the one you get. It is for `haven_admins` only. A deploy changes nothing: you turn it
on, after [Haven's own sign-in](#sign-in-to-haven-through-kanidm) is on.

```bash
sudo /opt/haven/scripts/kanidm.py set-email YOURNAME      # asks for the email of your Open WebUI account
sudo /opt/haven/scripts/kanidm.py open-webui on YOURNAME
```

`open-webui on` links your account to Kanidm's permanent ID for you, then restarts Open WebUI. It never links accounts
by email at sign-in, so nobody else can claim yours. It refuses, and the password stays on, unless:

- exactly one Open WebUI account has your email, and it is an admin;
- Open WebUI gives new accounts no access (**Default User Role** is `pending`) and **Enable New Sign Ups** is off;
- its **WebUI URL** is empty or `https://<TLS_DOMAIN>`, and it can reach `https://id.<TLS_DOMAIN>`.

After the restart it checks what is really in use. If Open WebUI still takes a password, it is put back as it was.

The first time, Kanidm asks you to allow Open WebUI to see your email. Open a new private window to try it.

While it is on:

- The old Open WebUI password is refused, and so is sign-up with a password.
- Opening `https://<TLS_DOMAIN>/` goes straight to Kanidm. After a failed sign-in, Open WebUI's page may still show a
  password form. It refuses every password; use **Continue with Haven**.
- Signing out in Open WebUI takes you to Haven's sign-out page. To change person, sign out of Haven **and of Kanidm**.
  A new Haven sign-in or a sign-out removes Open WebUI's token from the browser, so the next person does not see your chats.
- Another admin gets their own, empty Open WebUI account the first time they sign in. Their chats are private only as
  far as Open WebUI keeps them private: admins there can read everyone's.
- Only `kanidm.py set-email` can change an email. People cannot change their own in Kanidm.
- Open WebUI writes no access log, because it would hold sign-in codes.

**The way back:**

```bash
sudo /opt/haven/scripts/kanidm.py sign-in off       # Haven and Open WebUI take their passwords again
sudo /opt/haven/scripts/kanidm.py sign-in on        # both use Kanidm again
sudo /opt/haven/scripts/kanidm.py open-webui off    # only Open WebUI goes back, for good
sudo /opt/haven/scripts/kanidm.py status            # "Open WebUI sign-in: Kanidm" or "its own password"
```

`sign-in off` removes the settings and restarts Open WebUI. If Docker does not answer it says so, and the password
works after `sudo docker restart open-webui`. `disable` also brings the password back, and so does a deploy without
Kanidm or a return to an earlier Haven release. Chats and accounts are never deleted. The only change to Open WebUI's
database is the sign-in ID on your own account, and an earlier release ignores it.

If you have forgotten the old password, `./scripts/reset-passwords.sh` sets a new one.

## Dead ends go to the hub

With the Haven sign-in on, opening a page ends at `https://hub.<TLS_DOMAIN>/`, after sign-in if needed, when:

- the `http://` name is unknown, such as another name under `<LOCAL_DOMAIN>` or the bare IP address;
- the name under `<TLS_DOMAIN>` has no app;
- the app cannot be reached.

Everything else gets a plain error: POSTs, WebSockets, scripts, images and `curl`, an error the app sent itself, and an
outage of the sign-in service or the console. The hub itself never sends you on. An `https://` name outside `<TLS_DOMAIN>` still shows a certificate
warning. `hub.<TLS_DOMAIN>` must resolve to Jarvis, like the other Haven names.

## Managing people

Admins use the **Users** page of the admin console to invite, change and remove people. Standard users cannot sign in to
Haven yet.

A reset removes the person's passkeys, password and code; they come back only through the new link. Disabling also locks
their linked Matrix account.

A reset, disable, removal or changed role ends that person's Haven sessions at once. The person whose sign-in or Matrix
password was reset sees who did it, and when, at their next sign-in until they dismiss it. A changed Matrix account for
someone who already has one waits until they accept it. A setup link made on the host is not announced.

## Enrol two passkeys or security keys

1. Open the setup link on your computer, choose **Add Passkey**, then **Save**.
2. Run `sudo /opt/haven/scripts/kanidm.py setup-link YOURNAME` again, open the new link on your phone (or use the
   computer with a security key), add a second passkey and save. The first one stays.

**Signing in:** the page opens the passkey prompt by itself. **Wait for the prompt.** Clicking **Use Passkey** while it
is still opening leaves you stuck on the page with no message; reload and wait.

## Enrol a one-time code

Make a new setup link, then on that page add a password, add a one-time code (TOTP) for it, and save. A password
without a second factor cannot be saved.

Kanidm's codes use SHA-256. **Some authenticator apps ignore that and show wrong codes.** Test your app by signing in
with a code before you rely on it.

## Name and logo

The pages say **Haven Identity** and show the Haven logo. The files are in `kanidm/branding/`; Caddy serves them in
place of Kanidm's pictures, and `override.css` replaces the name on the page and gives each tile its icon. Kanidm
itself still calls the site `Kanidm id.<TLS_DOMAIN>`, so a passkey prompt or an authenticator app may show that name.

## Recovery

A new setup link for yourself, without signing in:

```bash
sudo /opt/haven/scripts/kanidm.py setup-link YOURNAME
```

Kanidm must be running. After a restore, run `setup` once: it also gives Haven and Open WebUI their current client
secrets. The command repeats the setup first (groups, two-factor rule, the tiles and their
registrations, API token), so it also repairs those. `setup` does only that.

## Status and off

```bash
sudo /opt/haven/scripts/kanidm.py status
sudo /opt/haven/scripts/kanidm.py disable     # keeps the database, and switches back to the old password
```

## Who signed in, and who changed an account

```bash
sudo /opt/haven/scripts/kanidm.py events        # the last 50
sudo /opt/haven/scripts/kanidm.py events 500
```

One JSON line per event, oldest first, with the time in UTC. It works while Kanidm is off or down.

| `event` | Recorded when | `source` |
| --- | --- | --- |
| `sign_in` | A sign-in at Kanidm succeeded or failed. A name Kanidm does not know is `unknown account`: the typed text is not kept, because it may be a password | `kanidm` |
| `haven_sign_in` | A sign-in to Haven succeeded or failed (`auth`), with either login, or Kanidm refused it to someone who is not an admin (`kanidm`) | `auth`, `kanidm` |
| `grant_opened` | An admin opened another person's persona on the owner's permission: once for each session, persona and grant. If it cannot be written, the persona does not open | `auth` |
| `sign_in_settings_opened` | Someone opened an account's passkeys, password and code settings, by setup link or signed in | `kanidm` |
| `account_created`, `role_changed`, `setup_link_made`, `email_set`, `open_webui_linked` | `kanidm.py` did it, or tried and failed. No email is recorded | `admin` |
| `kanidm_enabled`, `kanidm_disabled`, `sign_in_switched`, `open_webui_switched`, `login_database_restored` | The root commands | `admin` |

Each line carries what is known: `account`, `user_id` (Kanidm's permanent ID), `actor` and the client `address`.
`actor` on a root command is `root`, with the account that used `sudo`. `idm_admin` signing in is `kanidm.py` itself.
No line holds a password, code, token, cookie, setup link, request address or body.

**Not recorded:**
- **Saving a changed passkey, password or one-time code.** Kanidm 1.12 does not say in its log whose change it saved,
  only that the settings were opened.
- A callback for a sign-in that is old or was not started in that browser, and attempts stopped by the rate limit.
- Changes made to Kanidm without Haven's tool. Disabling and removing accounts is not in the tool yet (#687).

**Limits.** The files are under `$HAVEN_DATA_DIR/events/`, readable by root and the one service that writes each.
Personas and the web do not reach them, except that a\npersona's owner is shown the `grant_opened` lines for that persona. The nightly backup does not take them. Each writer keeps two files of at
most 2 MB, and nothing older than 90 days is shown. Anyone who can reach the sign-in page can fill a file with failed
sign-ins and push older ones out. The Kanidm lines are read from its text log, so treat them as a record of what
Kanidm said, not as proof against someone who can control what Kanidm logs.

## If it does not start

Kanidm writes the address of every request to its log, and a setup link's address holds its token, so **Docker keeps
no Kanidm log** and `docker logs haven-kanidm` shows nothing. Haven's filter (`kanidm/log.py`) is the container's
first process: it reads Kanidm's output in memory, keeps the events above and drops the rest. If the filter stops,
Kanidm keeps running and the filter is started again; what was logged meanwhile is lost. It runs with a Python
copied from the image of the auth service into `$HAVEN_DATA_DIR/kanidm/runtime`, since Kanidm's image has none. To see why it does not start, run it once in the
foreground, then stop it with Ctrl-C:

```bash
sudo docker stop haven-kanidm
image="$(sudo docker inspect -f '{{.Config.Image}}' haven-kanidm)"
sudo docker run --rm --init --network none --user 10001:10001 --volumes-from haven-kanidm "$image" \
  /sbin/kanidmd server -c /config/server.toml
sudo docker start haven-kanidm
```

## The internal certificate

Caddy checks Kanidm with a private certificate that Haven makes for that one connection. It lasts 825 days. Every
deploy replaces it once less than a year is left, so it renews as long as Haven is deployed at least once a year (the
quarterly Kanidm upgrades do that). `status` shows the end date, and `doctor.sh` warns when fewer than 30 days are
left. The certificate browsers see is Caddy's usual one.

## Checks

`sudo /opt/haven/doctor.sh` reports these while Kanidm is on, and nothing while it is off:

| Check | Fails | Warns |
| --- | --- | --- |
| Server | Stopped, missing or unhealthy | Still starting |
| Certificate | Expired or missing | Fewer than 30 days left |
| Backup | None, or older than 26 hours | The same, within 7 hours of a server start |
| Release | | Fewer than 30 days of Kanidm support left |

## Backups

Kanidm writes its own consistent backup every 6 hours (UTC) to `$HAVEN_DATA_DIR/kanidm/data/backup` and keeps 8. The
directory is open to root and Kanidm only. The nightly [backup](../../backup/README.md) takes the newest one and the
newest pre-upgrade one into the encrypted repository, and nothing else from Kanidm. **The files hold password hashes,
passkeys and one-time code secrets**: copy them nowhere else. A full `restore.sh` does not download them.

The nightly run can read them only in system mode, or when run as root; otherwise it reports itself incomplete.

## Restore

A restore **replaces every account and passkey** with what the backup holds. It needs a backup from the same Kanidm
release as the one deployed. It asks for the address, keeps the database it replaces in `kanidm/data/previous`, and
puts that back if the restore fails.

From a backup on this host:

```bash
sudo ls /srv/haven/data/kanidm/data/backup     # your HAVEN_DATA_DIR
sudo /opt/haven/scripts/kanidm-upkeep.py restore /srv/haven/data/kanidm/data/backup/FILE
```

From the nightly backup, through memory only (`/run`):

```bash
sudo install -d -m 0700 /run/haven-login-restore
sudo sh -c 'set -a; . /etc/credstore/haven-backup/r2.env; RESTIC_PASSWORD_FILE=/etc/credstore/haven-backup/repo-password
  restic restore latest --tag haven --target /run/haven-login-restore --include "/**/files/kanidm"'
sudo find /run/haven-login-restore -name '*.json.gz'
sudo /opt/haven/scripts/kanidm-upkeep.py restore /run/haven-login-restore/PATH_FROM_ABOVE
sudo rm -rf /run/haven-login-restore
```

On a new Pi: restore Haven, run `sudo /opt/haven/scripts/kanidm.py enable` with the same `TLS_DOMAIN`, then restore as
above. Recovery of one account does not need a restore: see [Recovery](#recovery).

## Upgrades

Kanidm releases every 3 months, supports each release for 4, and **cannot skip one**. An upgrade is a change of the
image in `kanidm/docker-compose.kanidm.yml` (Dependabot proposes it) together with `RELEASE` in
`scripts/kanidm-upkeep.py`, which holds the new release and its publication date from Kanidm's release notes. Read
those notes; before merging,
`sudo docker exec haven-kanidm /sbin/kanidmd domain upgrade-check -c /config/server.toml` asks the running server
about data that would block the next release, and prints the answer.

On deploy, `install.sh`:

1. Refuses an image more than one release away from the one last running, before it writes anything. The whole deploy
   stops. Deploy the release in between first.
2. Stops Kanidm for a moment and backs up with the old image (`pre-upgrade-*.json.gz`, the last 5 are kept). If that
   fails, nothing is upgraded.
3. Records the new image once Kanidm answers.

**To undo a failed upgrade,** revert the image change and deploy. The older server does not open an upgraded database,
so restore the `pre-upgrade-*` file afterwards, with the command above.
