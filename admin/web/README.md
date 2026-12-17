# haven-admin web console

The owner's browser console from
[ADR-0009](../../docs/haven/adr/0009-web-admin-console.md), issue
[#348](https://github.com/jimbobsyouruncle/haven/issues/348): a persona
dashboard and a persona switcher. Nothing here is deployed or verified on a
host yet.

| File | Purpose |
| --- | --- |
| `haven-admin-web` | Stateless HTTP service, Python standard library only. |
| `test-haven-admin-web` | Offline tests: real HTTP server, fake agent on a real Unix socket. |
| `../docker-compose.admin.yml` | Compose overlay for the `haven-admin` service. Wired by #378. |

## Boundary

- To be served at `https://admin.<TLS_DOMAIN>` inside the authenticated
  wildcard site of `status/Caddyfile.tmpl`: `trusted_only` (LAN and tailnet),
  then the Haven login (`forward_auth`), then `secure_headers`, with
  `haven_auth` and `Authorization` stripped (ADR-0009). That route is added
  with the deployment wiring in
  [#378](https://github.com/jimbobsyouruncle/haven/issues/378), so the
  console is never reachable before it is deployed.
- Runs as a dedicated non-root UID/GID with a read-only root filesystem, no
  capabilities, `no-new-privileges`, no Docker socket, no secrets and no
  persona storage. It refuses to start as root. Its only network is the
  internal `haven-admin` network, which only Caddy also joins.
- Its only backend is the agent socket (`/run/haven-admin/agent.sock`, the
  read-only bind of `${HAVEN_DATA_DIR}/admin-agent`). It sends only `list`,
  with the browser address Caddy forwarded as `client` for the audit log.
- Only `GET` and `HEAD`. Every other method gets `405`, so this release has no
  state-changing request and needs no CSRF token yet. The write operations
  of later children must add the `Origin` and CSRF checks ADR-0009 requires.
- Every displayed value is HTML-escaped. Route hosts are checked again before
  they become links. A strict Content-Security-Policy allows only the
  console's own script and style, and `connect-src` only to
  `https://*.<TLS_DOMAIN>` for the reachability check.

## Pages

- **Persona switcher.** Choose a persona to get one tile per routed app,
  linking to `https://<persona>-<app>.<TLS_DOMAIN>/`. The `haven_auth` cookie
  covers subdomains, so no second login is needed. Each tile shows the
  container state from the agent and a live check from the browser (a
  `no-cors` request: it proves only that the route answers). Apps without a
  browser route get a note. The last choice is remembered in the
  `haven_admin_persona` cookie (`Secure`, `HttpOnly`, `SameSite=Lax`). It
  holds only a persona name and is ignored unless the agent lists that persona.
- **Dashboard.** Every persona with its apps, internet setting, container
  state, backup coverage and last apply result. The last apply result is the
  agent's newest in-memory job, so it is empty after an agent restart.
- **Shared services.** Open WebUI, Hermes, Canvas, Status and the hub.

## Tests

```bash
python3 -B admin/web/test-haven-admin-web
```
