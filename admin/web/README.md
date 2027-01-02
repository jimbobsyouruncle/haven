# haven-admin web console

The owner's browser console from
[ADR-0009](../../docs/haven/adr/0009-web-admin-console.md), issue
[#348](https://github.com/jimbobsyouruncle/haven/issues/348),
[#349](https://github.com/jimbobsyouruncle/haven/issues/349),
[#350](https://github.com/jimbobsyouruncle/haven/issues/350) and
[#388](https://github.com/jimbobsyouruncle/haven/issues/388): a persona
status page, personas table, persona pages, hub, forms to create a persona, change its apps or
internet setting, disable and re-enable it or one of its apps, archive a
disabled persona, and a job view. The #350 and #388 changes are not deployed
or verified on a host yet.

| File | Purpose |
| --- | --- |
| `haven_admin_web.py` | Stateless HTTP service, Python standard library only. |
| `static/console.css`, `static/console.js` | The console's stylesheet and script (#438). |
| `static/logo.svg` | The Haven logo: sidebar brand and browser tab icon. |
| `test_haven_admin_web.py` | Offline tests: real HTTP server, fake agent on a real Unix socket. |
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
  internal `haven-admin` network, which only Caddy and the status service also
  join (#440): it reads the status JSON and posts the diagnostic, nothing else.
  The console answers only Caddy's pinned address on that network
  (`HAVEN_ADMIN_PROXY_ADDR`, `172.28.250.2`): any other peer, such as the status
  container, gets a fixed 403, and the console will not start without the
  address. Only the container's own loopback `GET /healthz` is exempt.
- Its only backend is the agent socket (`/run/haven-admin/agent.sock`, the
  read-only bind of `${HAVEN_DATA_DIR}/admin-agent`). It sends the reads
  `list`, `list_names`, `catalog`, `status`, `job`, `deploy_status` and `backup_status`, the
  `doctor` read job, the read `deploy_log` (`GET /deploy-log`, the redacted tail of the latest deploy's run log, #429), the write `backup_run` (`POST /backup-run` from its confirmation page `GET /backup-run`, no field, #429), and the writes `create_persona`,
  `set_apps`, `set_internet`, `disable_persona`, `enable_persona` and
  `archive_persona` and `restore_persona`, the read `list_archives`, the read `encryption_status` and the writes
  `enable_persona_encryption`, `encrypt_persona` and `remove_persona_plaintext` (#490), and the secret operations `app_credential_reveal` and
  `app_credential_reset` (FileBrowser's admin password; no password
  re-entry, owner decision on #492), each
  with the browser address Caddy forwarded as `client` for the audit log. For Matrix (#632) it sends the reads
  `matrix_profiles` and `matrix_cleanups`, the writes `matrix_profile_connect`, `matrix_profile_disconnect` and
  `matrix_profile_remove`, and the secret operation `matrix_profile_code`. For the server and its accounts (#646) it sends
  `matrix_status`, `matrix_accounts`, `matrix_devices`, `matrix_account_create`, `matrix_password_reset`,
  `matrix_account_update`, `matrix_device_remove`, `matrix_account_remove` and `matrix_restart`, and `matrix_groups`,
  `matrix_group_create`, `matrix_group_members` and `matrix_group_delete`.
- Each agent request carries the `X-Haven-Identity` header of the browser
  request it serves, as `identity` (#686). The agent checks it. The console
  never stores, logs or shows it.
- **Who sees what** (#686). The agent says who is looking in its `list`, `list_names` and
  `catalog` answers, and whose each persona is. Only while it has not answered
  does the role in the statement stand. Nothing the browser sends counts. This
  chooses what is shown: the agent and the auth service judge every action.
  - Admin only: Status, System health, Encryption, Secrets, the Matrix server,
    its accounts and groups, and the shared services on the Hub. Anyone else
    gets a refusal page. Every page and form is listed by role, and one that
    is not listed does not exist.
  - A standard user sees their own personas, archives, jobs and Matrix
    profiles, with Internet or Off and no removal from backups. They cannot
    sign in until [#687](https://github.com/jimbobsyouruncle/haven/issues/687).
  - A persona's owner gives admins access for 1 to 24 hours, ends it, and
    accepts a proposed move on the persona page (`POST /grant`, `/end-access`
    and `/accept-move`). Other admins get no app links, password forms or
    pairing for it, except passwords and links while a grant runs.
  - While access is on, the owner sees which admins opened the persona. The
    page says so when none has, or when the record cannot be read.
- `GET` and `HEAD` for pages. `POST` only to `/create`, `/apps`,
  `/internet`, `/enable`, `/disable`, `/app-enable`, `/app-disable` and
  `/archive`, `/restore` (rehydrate an archive; no re-entry window, by the owner's decision), `/credential-reveal`, `/credential-reset`, `/credential-set` (typed password; a form on `GET /credential-set`, linked after an apply that leaves `files` enabled; these four need no re-entry window (#492) and answer with the password page, never a redirect), `/doctor` (a read job, with only the CSRF field), `/backup-run` (starts one backup; from its confirmation page, with only the CSRF and confirm fields), and `/encryption-enable`, `/encrypt` and `/remove-plaintext` (#490: each from its confirmation page with the typed phrase or persona name; no re-entry window, by the owner's decision on #492). Every
  other method gets `405`. Matrix adds the `POST`s `/matrix-connect`, `/matrix-disconnect`, `/matrix-remove` and
  `/matrix-code`, and for accounts `/matrix-account-add`, `/matrix-account-reset`, `/matrix-account-update`,
  `/matrix-device-remove`, `/matrix-account-remove`, `/matrix-restart`, `/matrix-group-create`, `/matrix-group-member`
  and `/matrix-group-delete`. Before anything reaches the agent, a `POST` must
  have:
  - an `Origin` that equals `https://admin.<TLS_DOMAIN>` exactly, and no
    `Sec-Fetch-Site` other than `same-origin`;
  - an urlencoded body of at most 4 KiB with a known `Content-Length`;
  - a `csrf` field equal to the `__Host-haven_admin_csrf` cookie. The cookie
    is a random 256-bit value (`Secure`, `HttpOnly`, `SameSite=Strict`,
    `Path=/`, no `Domain`). The `__Host-` prefix stops a persona app on a
    sibling subdomain from setting it;
  - fields valid under the agent's own rules: a non-reserved persona name
    (`persona_valid_name`), apps from the agent's reviewed `catalog`, each
    once, and `internet` exactly `on`, `off`, `lan` or `tailscale` (the network setting, #567). Unknown or repeated fields
    are refused. The agent validates everything again;
  - for `/disable`, `/app-disable`, `/archive` and `/restore`, `confirm=yes`, which only
    their confirmation page sends;
  - for `/archive`, a `typed` field exactly equal to the persona name. It is
    sent to the agent as `confirm`, and the agent checks the match again;
  - for `/bulk-disable` and `/bulk-archive` (#478), 1 to 20 distinct `persona` fields, each valid, and
    for archive one `typed.<persona>` field per persona, each exactly equal to its persona. A wrong or
    missing one refuses the whole batch before the agent is called, and the page names the personas
    whose field is wrong without echoing what was typed. One agent request starts one job.
- Caddy's `secure_headers` sends `Referrer-Policy: no-referrer`, which makes
  browsers send `Origin: null` on form posts. The console's pages therefore
  carry `<meta name="referrer" content="same-origin">`, so the console's own
  posts carry the real `Origin`. Cross-origin links still send no referrer.
- Every displayed value is HTML-escaped. Route hosts are checked again before
  they become links. A strict Content-Security-Policy allows only the
  console's own script and style, and `connect-src` only to
  `https://*.<TLS_DOMAIN>` for the reachability check.
- Static files (#438). The server serves only `/static/console.css`,
  `/static/console.js` and `/static/logo.svg`, looked up by exact path in a fixed allowlist and read
  from the `static/` directory beside the source. Any other `/static/` path,
  including `..` and encoded traversal, is `404`. All carry the page
  headers (CSP, `nosniff`, `no-store`). The Compose overlay mounts the whole
  `admin/web/` directory read-only at `/app`, and `install.sh` hashes the
  source and the static files into `HAVEN_ADMIN_CODE_SHA`, so a deploy
  recreates the container when any of them changes.

## Pages

Every page sits in one shell (#438): a skip-to-content link first, a dark
sidebar (Haven brand, Status, Personas with one item per persona, Create
persona, Archived personas, Encryption, Secrets, Matrix, Hub, System health), a top bar with the page title and
the `admin.<TLS_DOMAIN>` host, and a content area with a page header. The
sidebar item for the current page has `aria-current="page"`: Status on `/` and
`/status`, Personas on `/personas`, Create persona on `/create`, Archived personas on
`/archives`, System health on `/system` and doctor jobs. The persona page
(`/persona?name=...`), and pages about one persona (its job, confirmation pages), mark that
persona's sub-item `aria-current="true"`.
Persona names in the sidebar come only from the agent (validated names,
HTML-escaped). A page that needs the full `list` takes them from it. Every other
page, and the role check before an admin page, asks for `list_names`, which starts
no program on the host (#713), as do the Create persona page and the archive
pages' name-in-use check. An agent from before `list_names`, during a deploy, is
asked for `list` instead. An agent failure leaves the persona items out. On screens narrower
than 48rem the sidebar is hidden behind a **Menu** link. Without JavaScript the
link goes to the `#nav` anchor, which CSS shows with `:target`; with
JavaScript it toggles the sidebar and focus moves into it. Colours, spacing and
radius are CSS custom properties, light and dark by the system setting. The
icons are inline SVG defined once in `ICONS`. No new CSP source, script or
style attribute is used.

A 404 means there is no such page. When a person opens one, Caddy sends the browser to
`https://hub.<TLS_DOMAIN>/` instead (#690); `/hub`, `/personas` and `/deploy-log` keep their own, and
requests that are not page loads get the console's 404 unchanged. So a failure to reach the
agent must never be a 404.

- **Persona page (#477).** `GET /persona?name=<name>` shows only that persona: one tile per
  routed app, linking to `https://<persona>-<app>.<TLS_DOMAIN>/` (the `haven_auth` cookie covers
  subdomains, so no second login is needed), the container state from the agent, a live check
  from the browser (a `no-cors` request: it proves only that the route answers), a note for
  apps without a browser route, the FileBrowser password controls and the change forms. It is
  reached from a name in the Personas table or the sidebar sub-list. `name` must match the
  persona name rule exactly once. A missing, repeated or malformed `name`, or a valid name the
  agent does not list, gives a 404 "not found" page, which echoes no value. If the list cannot
  be read the page is a 502. Old `/?persona=<name>` and `/personas?persona=<name>` links answer 303 to this page.
  The `haven_admin_persona` last-selected cookie is **dropped**: routing no longer needs it,
  and the console no longer sets or reads it (an existing one is ignored).
- **Restyle of the persona page and the other pages (#442).** Presentation only: routes, CSRF,
  Origin, confirmation pages, typed-name checks and agent operations are unchanged. The persona
  page shows an **Apps** card (tiles with container state and the live probe badge), a **Change**
  card (apps, internet, FileBrowser password) and a separate **Danger zone** card (Disable or
  Archive, and Delete). Danger buttons carry a warning glyph and their own label, so they differ
  from normal actions by more than colour; this card has room for further destructive actions.
  The Hermes-without-internet warning is a callout. The create form and the confirmation forms are
  cards, and the explanation on each confirmation page is a warning (disable, archive) or danger
  (delete) callout. A job is a step timeline with a state icon per step; it still refreshes while
  running and names the failed step. System health shows Latest deploy and Latest backup cards;
  doctor results are fail, warn and pass callouts. All of it is escaped as before.
- **Status (#440).** `GET /` and `GET /status` show what `status.<TLS_DOMAIN>`
  shows, in the console's own look: the overall banner, services with their
  response times, system checks, scheduled jobs with staleness, recent errors,
  collapsible log tails, the generated time and the diagnostic button. States
  and thresholds are the status service's own; the console adds none. At the
  top, four widgets from existing agent reads, each a link: **Personas**
  (enabled and disabled, from `list`, to `/personas`), **Apps** (running and
  stopped containers, from `list`, to `/personas`), **Last backup** (result and
  age, from `backup_status`, to `/system`) and **Last deploy** (result and
  commit, from `deploy_status`, to `/system`). A failed agent read shows
  "unknown" in its widget and the rest still renders. A page load makes one
  call to the status service and one per agent read, up to three of them beside
  `list` (#713); the sidebar reuses the `list` result. **Apps** shows "unknown"
  when the containers could not be read.
  - *Data source.* `GET http://status:8088/status/full` (`HAVEN_ADMIN_STATUS`,
    default `status:8088`), read server-side with a 3 second timeout and a 1 MiB
    cap, no redirects and no proxy. The status container joins `admin-net` in the
    overlay (ADR-0009, "Status page data source"). The JSON is untrusted: each
    value is type-checked, length-capped (50 rows a section, 25 errors, 10 log
    tails of 40 lines), passed through the console's masking and HTML-escaped.
    If the service is down, slow, answers another status, sends too much or sends
    something invalid, the page shows **Status unavailable** with a fixed
    reason (never the service's own text) and the widgets still render.
  - *Diagnostic.* **Download diagnostic bundle** is a console form `POST
    /diagnostic` with the exact `Origin` and the CSRF token (and no other
    field). The console posts to the status service's `/status/diagnostic` and
    returns the text as `attachment`, `Cache-Control: no-store`, with a filename
    it chooses, masked line by line again. The bundle holds the same sections
    the page shows, nothing else. If the service fails, the Status page shows the reason
    (HTTP 502). The status service's own page at `status.<TLS_DOMAIN>` is unchanged
    (#479 reduces it to an API afterwards). Old dashboard bookmarks redirect: see
    the persona page and Create page entries.
- **Personas (#477).** `GET /personas` is the table: for each persona its name (a link to its
  persona page), apps, internet setting, container state, backup coverage and last apply
  result, after a first, empty column kept for the checkboxes #478 adds. The last apply result
  is the agent's newest in-memory job, so it is empty after an agent restart. One agent `list`
  call a page.
- **Hub (#691).** The hub is no longer a console page. It is `https://hub.<TLS_DOMAIN>/`
  ([auth service](../../auth/README.md#the-hub-691)); the **Hub** menu entry keeps the address `/hub`,
  which Caddy sends there. The console answers `/hub` itself only while Caddy is still older, with 303
  to `/personas`.
- **Create a persona.** `GET /create` shows only the create form: name, apps from the
  reviewed catalog and one network setting (Internet, LAN only, Tailscale only or Off). The browser checks the name as you type (format,
  reserved and existing names). The server checks it again. A failed create shows this page
  again with the reason; a finished one links its job page to the new persona page.
  **Start with Hermes** (`/create?with=hermes`) preselects Hermes with internet on;
  ticking Hermes in the browser does the same. Hermes with internet off is
  allowed, but the console warns on the form, the result page and the
  persona page's internet button, because it then cannot reach any model
  provider or the host's Ollama (#386). `/?with=hermes` and `/personas?with=hermes`
  redirect (303) here.
- **Change a persona.** On the persona page, for an enabled persona: tick its apps and
  apply, or change the network setting.
- **Disable and re-enable (#350).** On the persona page, for an enabled persona, each
  app has **Disable** and each catalog app it lacks has **Enable**. These
  send `set_apps` with the persona's current list (read from the agent's
  `status` just before) minus or plus that one app. The last app cannot be
  disabled alone; disable the persona instead. **Disable persona** sends
  `disable_persona` (`PERSONA_APPS=`). Both disable actions open a
  confirmation page first (a `GET` that changes nothing), which says that
  data, `projects` files, identity and network are kept. A disabled persona
  shows only **Re-enable**, with the apps to start (`enable_persona`).
  Only **Delete** (below) deletes data. Restarting an app and app logs are
  not in the console yet.
- **Archive (#388, #518).** Any persona shows **Archive persona**; for a running one the confirmation
  says its apps stop first, in the same job, and a failed stop leaves it as it was. Its
  confirmation page (a `GET` that changes nothing) says what is removed and
  moved, that no persona data is deleted, and that backups still hold the
  data for up to about six months, with a link to the owner-only restore and
  backup removal steps in
  [`persona-apps/GUIDE.md`](../../persona-apps/GUIDE.md#8-archive-or-restore-a-persona).
  The owner types the persona name to confirm. The agent runs only
  `persona-archive.sh <persona>`. When the job succeeds the persona is gone
  from the Personas page and appears under Archived personas. Archive never touches
  backups; only the delete forms offer removal from them (#508).
- **Delete (#410, every delete is a secure delete since #505).** A persona's page (enabled or disabled) shows **Delete
  persona**, and each archive row shows **Delete permanently**. Each opens a confirmation page
  (`GET /delete?persona=NAME`, `GET /delete-archive?archive=NAME`; they change nothing) with the
  backup and flash-storage caveats, what the delete will do (crypto-erase for an encrypted persona or
  archive; overwrite, remove and trim for an unencrypted one) and the typed name. There is no mode choice. The
  `POST` (`/delete`, `/delete-archive`) needs the exact Origin, the CSRF token, `confirm=yes`,
  and the typed name (a `mode` field is refused), and sends `delete_persona` with no mode; the agent checks the name
  again. No password re-entry (#492). The job runs only `persona-delete.sh`, and its page repeats
  the caveats. Backups are untouched unless the box below is ticked.
- **Also remove from backups (#508).** Every delete form (a persona's confirmation page, an archive's, the bulk delete on
  Personas and the bulk delete on Archived personas) has an **unchecked** *Also remove from backups* checkbox. It says that
  removal rewrites every snapshot and prunes, which is slow on a Pi and runs after the delete, that Object Lock keeps the data
  until the lock expires, and that leaving it unticked keeps today's caveat (backups hold the data for about six months). A ticked
  box posts `remove_from_backups=yes`; the console accepts only that one value, once, and only on the four delete forms, and sends
  `remove_from_backups: true` to `delete_persona` (an unticked box sends nothing). The agent, not the console, writes the request and
  starts the one backup unit after every Pi delete in the job; the console holds no backup credential. The job page lists, per
  persona, the backup result apart from the delete: removed, **blocked by Object Lock** (with the persona guide link), busy, failed,
  or not requested. A backup problem never marks the delete failed, and the job refreshes until the backup phase ends.
- **Bulk disable and archive (#478).** The Personas table is a plain `GET` form to `/bulk`: a
  checkbox in each valid row, a script-revealed select-all, and **Disable**, **Archive** and
  **Delete** (#410, with one typed name per persona and no mode choice,
  posted to `/bulk-delete`). `GET /bulk?action=disable|archive|delete&persona=...` changes
  nothing: it refuses a hostile, duplicate, empty or over-20 selection, re-checks each name against
  the agent's `list`, drops unknown personas (and, for archive, enabled ones; for disable, already
  disabled ones) with a note, and asks for one typed name per persona on archive and delete. No password
  re-entry (owner decision, #492). The script in `static/console.js` only counts the selection and
  enables the buttons.
- **Bulk rehydrate and delete of archives (#506).** The Archived personas page is a plain `GET` form to
  `/archives-bulk` with a checkbox per archive, a script-revealed select-all and **Rehydrate** and
  **Delete permanently** buttons. `GET /archives-bulk?action=rehydrate|delete&archive=...` changes nothing: it
  refuses a hostile, duplicate, empty or over-20 selection, re-checks each name against `list_archives`
  and leaves out unknown archives. Rehydrate also leaves out, with the reason, an archive whose persona
  name is in use and every selected archive of a persona that has two; it has one confirm button and no
  typed name (`POST /bulk-restore` sends `restore_persona` with `archives`). Delete has one typed field per
  archive and no mode (`POST /bulk-delete-archives` sends `delete_persona` with `archives` and
  `confirm_archives`); one mistyped field refuses the whole batch, and the agent checks again. Both are one
  job and show one result per archive. Origin and CSRF as for every `POST`; no password re-entry (#492).
- **Archived personas (#445).** The sidebar item opens `/archives`: one row per
  archive from `list_archives` with the persona, archived time (UTC), size and an
  encrypted badge, or a designed empty state. **Rehydrate** links to a
  confirmation page (`GET /restore?archive=NAME`, which changes nothing) and its
  `POST /restore` becomes the job `restore_persona`, which runs only
  `persona-restore.sh ARCHIVE_NAME`. The persona returns **disabled**; its job
  page links to it, where **Re-enable** starts its apps. Rehydrate is disabled,
  with the reason, when a persona of that name exists. The console refuses a
  name that is not in the agent's list, and the agent refuses it again. Restore
  deletes nothing, so the owner decided it needs no password re-entry. **Delete
  permanently** links to the delete confirmation page (#410).
- **Encryption (#490).** The sidebar item opens `/encryption`: host readiness from
  the read `encryption_status` (fixed words: `python3-cryptography`, the two boot units, the ext4
  `encrypt` feature, the device key and the marker), then one row per persona with its state
  (`encrypted`, `unencrypted`, `locked`, `inconsistent` or `none`) and whether a
  `<persona>_data.plaintext` leftover exists. `tune2fs -O encrypt` and the OTP key are owner-only
  host steps: the page shows their state and the written instructions with a link to #389, and has
  **no button for either**. The page itself has no form. **Turn on encryption for new personas**
  (`GET /encryption-enable`, then `POST` with the typed phrase `encrypt new personas`) appears only when every
  machine-checkable item passes and the marker is absent; its confirmation page lists the two owner checks the
  host cannot verify. **Encrypt** (`/encrypt?persona=NAME`) appears only for an `unencrypted` persona while the
  marker exists and warns that its apps stop during the copy. **Remove plaintext copy**
  (`/remove-plaintext?persona=NAME`) appears only for an `encrypted` persona with a leftover and repeats the
  flash-cell caveat. Each POST needs the Origin and CSRF checks and a typed phrase or name, and becomes an agent
  job under the apply lock. There is **no turn-off**. The console refuses and the agent refuses again.
- **Job view.** Each change becomes one agent job (provision, reconcile, then
  routes and Caddy reload) at `/job?id=<id>`. The page refreshes while the
  job runs, shows each step's state and redacted output, names the step that
  failed, and links the persona's apps once the job succeeds. If provision or
  reconcile fails, the agent leaves the previous declaration in place. Jobs
  live in the agent's memory, so a job is gone after an agent restart.
- **System health** at `/system`. It shows the latest deploy (commit, time and
  result of the last deployment unit) and the latest backup result and time,
  and a **Run doctor** button. There is no backup start button and no deploy
  log. Doctor runs as an agent job, one at a time: a second request while one
  runs is refused with the agent's `busy` message. The job page groups doctor's
  lines as failures, warnings and passes, then "What to do". The agent masks
  secret-shaped values, the console masks them again, and every string is
  HTML-escaped. Doctor output never reaches the audit log. The run uses
  `--no-cloud`, so it skips the R2 checks.
- **Matrix (#632, ADR-0015).** `GET /matrix` lists, under **Agents**, one line for every Hermes profile of every persona with its account, state, chat and
  whether it is paired, then **Accounts**, **Groups**, **Server** and **Add a phone**: a QR code and link for Element X with the server name and the owner's user ID,
  and no password (`qr_code.py` draws it with the standard library only). A persona page with Hermes has **Connect to Matrix**. Connect, disconnect and remove each need a ticked box,
  because the persona's Hermes restarts; remove also needs the account name typed. Each is a job; a removal the server has not
  confirmed shows as **unfinished**. **Show code** is a `POST` that answers with the one-time code and a Copy button. A new code ends the
  pairing, so a paired profile offers only **Pair again**, with a ticked box. It is never in a URL, a job or a log; reload and Back do not show it again. The console keeps at
  most 256 used form tokens in memory so that a resent form makes no new code (which would unpair the device).
  A connected profile that reports no model key has a warning and the repair; the connect form says when the
  persona's OpenRouter key is shared with a profile, and the job says which happened.
  An account of a persona whose Hermes is off is still listed, with only Disconnect and Remove.
- **Matrix accounts, groups and server (#646).** **Accounts** lists every account and adds one; **Manage** opens a person's
  account (rename, reset password, devices, disable or enable, mark as yours, remove with the typed name). Persona accounts
  have no buttons, and yours cannot be disabled or removed. A password is shown once, in the answer to a `POST` with a
  one-use form token. **Groups** lists every room with its members and whether it is encrypted, and makes a group from the
  active people's accounts. A group made here can gain and lose members (not its admin; none once every admin has left);
  one made in an app can only be deleted; an agent's chat has no buttons. Deleting needs the name, or the room ID, typed.
  **Server** shows state, version, storage and the fixed settings, and restarts the server while Matrix is on and its
  directory unlocked, even when it does not answer. The reads behind the page fail apart. While Matrix is off, locked, not
  answering or not set up, nothing else can be changed. The first account of a new install is still made on the host.
- **Matrix on other pages (#632).** The delete, archive and rehydrate confirmations say what happens to Matrix accounts, without
  any read. Their jobs show what the scripts report, and a part the server has not confirmed reads **NOT finished**. Status shows
  **Matrix still open** (`matrix_cleanups`) only when something is, or the record cannot be read.
- **Users (#687, ADR-0016 "Managing users").** `GET /users` is for admins: invite, reset sign-in, change role, disable,
  enable, remove, link a Matrix account and set a persona limit. Every change is confirmed on `GET /users/confirm`, which
  takes the person's name from the agent; removal also needs it typed. A setup link, and a new Matrix password, are shown
  once, in the answer to a `POST` with a one-use form token. While the agent says nothing can be changed, the page has no
  form. Standard users have no page or menu entry. The console never holds the login server's token. `GET /matrix-link` shows
  the signed-in person a changed Matrix account proposed for them, and `POST /matrix-link-answer` accepts or declines it.

## Tests

```bash
python3 -B admin/web/test_haven_admin_web.py
```

- **Secrets (#571, #595, ADR-0014).** The page is grouped into sections by kind of secret, each with a heading, help text, where it is
  used and what rotating it does: **Model keys (Hermes)**, **Tracked keys**, and **Other** (only if a key belongs to no section). A
  section is one entry in `SECTIONS` in `haven_admin_web.py`, the single place to add the next kind; a section with no keys is
  hidden unless it is marked `always`. The sidebar item opens `GET /secrets`: the management key form (the value typed
  twice in a password field, posted to `/secret-set`, never shown again), a table of persona keys (name, provider,
  where used, last and next rotation, last result) with **Rotate now** and a schedule form (`/secret-rotate`,
  `/secret-policy`), **Manage this key** for a Hermes persona whose key is hand-entered, and a form for tracked keys
  (`/key-reminder`, `/key-reminder-remove`: a name, a use and a date, never a key; key-shaped text is refused). **Cloudflare
  keys** (#622) always lists the DNS key, the R2 backup key and the management token; **Rotate now** there (`/cloudflare-rotate`)
  needs its box ticked. A repeating reminder has a **Checked** button (`/key-reminder-done`). **Key health** (#651) is at the top: counts and
  every problem, linking to the key's row in its section. **Test all keys** (`/test-keys`) asks each provider, as a job. A
  missing or odd key list shows as unavailable. **Compare keys: Check now** (`/secrets?check=1`, #625)
  compares the persona keys, and **Rotate everything** (`/rotate-all`) has its own confirmation page with a typed phrase. The Status
  page gets one combined **Keys to renew** section, with each key's section named, from `secrets_list`: expired, renew now (7 days), renew soon (30), OK, no date set
  and stale, soonest first; a failed read says so. The console holds a pasted value in memory only while it forwards it (a compromised console could capture it at paste time), has no reveal, puts none in a URL, a log,
  a job or a response, and the status service gets no key data.
