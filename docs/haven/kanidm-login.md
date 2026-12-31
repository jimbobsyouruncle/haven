# The login server (Kanidm)

The first part of [ADR-0016](adr/0016-multi-user-login.md). Kanidm runs at `https://id.<TLS_DOMAIN>`, on the home
network and Tailscale only. It is off until you turn it on. **Haven's own sign-in does not change yet.**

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
| **Hub** | `https://hub.<TLS_DOMAIN>/`, the console's hub page |
| **Open WebUI** | `https://<TLS_DOMAIN>/` |
| **Administration** | `https://admin.<TLS_DOMAIN>/` |

Haven still asks for its own password at each one until [#683](https://github.com/jimbobsyouruncle/haven/issues/683).
Each tile is a registered client. Hub is the `haven` client that Haven will sign in with. The other two are only links:
Haven never reads their secrets.

A deploy does not change what Kanidm has registered. After an update, apply it once. This prints no setup link:

```bash
sudo /opt/haven/scripts/kanidm.py setup
```

## Dead ends go to the hub

With the Haven sign-in on, opening a page ends at `https://hub.<TLS_DOMAIN>/`, after sign-in if needed, when:

- the `http://` name is unknown, such as another name under `<LOCAL_DOMAIN>` or the bare IP address;
- the name under `<TLS_DOMAIN>` has no app;
- the app cannot be reached.

Everything else gets a plain error: POSTs, WebSockets, scripts, images and `curl`, an error the app sent itself, and an
outage of the sign-in service or the console. An `https://` name outside `<TLS_DOMAIN>` still shows a certificate
warning. `hub.<TLS_DOMAIN>` must resolve to Jarvis, like the other Haven names.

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

## Recovery

A new setup link for yourself, without signing in:

```bash
sudo /opt/haven/scripts/kanidm.py setup-link YOURNAME
```

Kanidm must be running. The command repeats the setup first (groups, two-factor rule, the tiles and their
registrations, API token), so it also repairs those. `setup` does only that.

## Status and off

```bash
sudo /opt/haven/scripts/kanidm.py status
sudo /opt/haven/scripts/kanidm.py disable     # keeps the database
```

## If it does not start

Kanidm writes the address of every request to its log, and a setup link's address holds its token, so **Docker keeps
no Kanidm log** and `docker logs haven-kanidm` shows nothing. To see why it does not start, run it once in the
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
quarterly Kanidm upgrades do that). `status` shows the end date; a doctor check comes with
[#682](https://github.com/jimbobsyouruncle/haven/issues/682). The certificate browsers see is Caddy's usual one.
