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
place of Kanidm's pictures, and `override.css` replaces the name on the page. Kanidm itself still calls the site
`Kanidm id.<TLS_DOMAIN>`, so a passkey prompt or an authenticator app may show that name.

## Recovery

A new setup link for yourself, without signing in:

```bash
sudo /opt/haven/scripts/kanidm.py setup-link YOURNAME
```

Kanidm must be running. The command repeats the setup first (groups, two-factor rule, Haven's registration, API
token), so it also repairs those.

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
