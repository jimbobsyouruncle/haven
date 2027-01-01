# ADR-0016 — Multi-user login, roles and persona ownership

**Status:** Proposed. Approved, with the defaults below, when the owner merges it. Nothing here is implemented.
Epics: [#514](https://github.com/jimbobsyouruncle/haven/issues/514) (sign-in) and
[#679](https://github.com/jimbobsyouruncle/haven/issues/679) (roles).
**Already decided by the owner on 2026-12-30:** the two roles and what each may do, an open source login service, Kanidm as
that service, and that admins manage other people's personas but open them only with that person's permission, for at most 24 hours.
**Amends, when each part is built:** [ADR-0008](0008-persona-runtime-isolation.md) (one owner login for every persona),
[ADR-0009](0009-web-admin-console.md) (owner-only console, password re-entry, no accounts or roles for Haven) and
[ADR-0015](0015-matrix-chat.md) (every persona answers to one Matrix account). Until then those texts describe what runs.
**Settles:** the open choice in [HAVEN-ID-006](../DECISIONS.md).

## Context

Haven has one username and password. A valid `haven_auth` cookie holds only an expiry time, so Haven cannot tell people
apart, and any session opens every persona's apps. The console adds a second session, but the root agent does whatever the
console asks.

On 2026-12-30 the owner asked for multi-user login:

- An **admin** sees all admin features and all personas, whoever they belong to, and manages users.
- **Admins manage other users' personas but cannot access them** unless the user grants it in their own portal, for at most 24 hours.
- A **standard user** can only create and manage their own personas, and the Matrix accounts of those personas and their profiles.
- Sign-in supports FIDO security keys, passkeys and one-time codes, through an open source service where possible.

## Decision

### Login service

Kanidm runs as one container at `https://id.<TLS_DOMAIN>`, on the home network and Tailscale only.

- **Kanidm proves who someone is. Haven decides what they may open.** Haven's auth service signs people in through OpenID
  Connect and keeps its own sessions. No app or persona talks to Kanidm, except
  [apps that need it for their own sign-in](#amendment-2026-12-31--single-sign-on-for-apps-with-their-own-login), and the service can be replaced later.
- **The hostname is permanent.** Passkeys belong to `id.<TLS_DOMAIN>`. Changing it breaks all of them. Persona apps
  are on sibling hostnames, so a browser does not let them use these passkeys.
- **Every person needs a passkey or security key, or a password plus a one-time code.** Kanidm enforces this for the whole
  group. Its sign-in token does not say which method was used, so Haven cannot check it again.
- **Invite only.** No open sign-up, social login, LDAP, email or SMS.
- **Containment.** Pinned image, unprivileged user, read-only root, no capabilities, no published port, and an internal network
  shared only with Caddy and the auth service. Kanidm insists on TLS, so Caddy reaches it over TLS and checks its
  certificate. Personas cannot reach it.
- **API token.** One service token manages people and groups. It stays in the root-only store of
  [ADR-0014](0014-secret-manager.md), and only a root tool uses it. The console and the agent never hold it.
- **Upgrades.** Kanidm releases every 3 months, supports each release for 4, and cannot skip one. Haven takes
  every release, backs up first, and refuses an upgrade that skips one.

### Sessions

- A session is a random ID in the `haven_auth` cookie. The auth service holds the person, role and limits for it, and Kanidm's refresh
  token. The browser never gets a Kanidm token.
- **The role is read from Kanidm's groups** and checked again at least once a minute while the session is used. If Kanidm
  refuses, the session ends. If Kanidm cannot be reached, sessions already open continue for at most 15 minutes.
- **Disabling a user or changing their role in the console** also ends their Haven sessions at once.
- **The console asks for a fresh sign-in**, which replaces the password re-entry of ADR-0009. Its 30-minute idle and
  8-hour limits, host-only cookie, `Origin` and CSRF checks stay.
- **A request with two `haven_auth` cookies is refused.** A page in one persona's app can set a cookie for the whole
  domain. With several users, it could otherwise plant its owner's session in an admin's browser.
- **One sign-in still covers all of a person's personas.** Separate sign-ins for each persona stay parked
  ([#424](https://github.com/jimbobsyouruncle/haven/issues/424)). The same-origin guard of ADR-0008 stays, and now also protects one
  user from another.

### Roles

Two groups in Kanidm, `haven_admins` and `haven_users`. Anyone in neither is refused.

| | Admin | Standard user |
| --- | --- | --- |
| Manage personas | All, whoever owns them | Their own |
| Open a persona's apps | Their own. Another person's only while a [grant](#admin-access-to-another-persons-persona) lasts | Their own |
| Matrix accounts of Hermes profiles | All, except pairing, which only the persona's owner can do | Those of their own personas |
| Matrix server, people's accounts, groups | Yes | No |
| Users | Invite, change role, reset sign-in, disable, remove | No. They manage their own passkeys and codes in Kanidm |
| Secrets, encryption, backups, deploys, doctor, logs, status | Yes | No |
| Open WebUI and Ollama | Yes | No |

### Admin access to another person's persona

An admin can list, create, configure, disable, archive, restore and delete anyone's persona. Opening its apps, and so its chats and
files, needs the owner's permission. This keeps the rule in [ARCHITECTURE.md](../ARCHITECTURE.md) that administration does not
imply reading private data.

- **Only the persona's owner can grant it**, on that persona's page in the console. It covers that one persona and every admin.
- **It lasts 24 hours at most.** The owner can choose less and can end it early. It is never renewed by itself.
- **The auth service checks the end time on every request**, so a grant ends even if nothing else runs. A live connection opened under a
  grant must close within 5 minutes of its end.
- **It is visible.** The page shows the owner that a grant is on and until when, and which admin opened the persona. The audit log keeps both.
- **It covers opening apps only.** It does not allow pairing with the persona over Matrix.

Several management actions would otherwise be a way around this, so they have rules of their own:

| Action | Rule |
| --- | --- |
| Reveal, set or reset an app password | The owner only, or an admin while a grant lasts |
| Pair a Matrix account with a persona | The persona's owner only |
| Move a persona to another person | Its owner must accept first. If the owner is gone, an admin can archive or delete it, not take it over |
| Give an owner to a persona that has none | Allowed for an admin, and recorded in the audit log. Needed after a lost login database |
| Change which Matrix account a person is linked to | That person must accept first |
| Reset a person's sign-in or Matrix password | Allowed, because people do lose their keys. An admin could use it to sign in as that person, so their next sign-in shows who reset it and when, until they dismiss it |

**What this cannot stop.** The last row leaves a trace but does not prevent misuse. Root on Jarvis can read a running persona's data. The rule
holds against the console and the web, not against whoever runs the Pi.

### Persona ownership

- Every persona has exactly one owner, stored in its root-owned declaration as Kanidm's permanent user ID. Names can change
  and be reused, so they are never used for access.
- All personas and archives that exist when this is built become the owner's.
- The owner stays with a persona through disable, archive, restore and backup. Moving one to another person follows the [rules above](#admin-access-to-another-persons-persona).
- **With a missing or unreadable owner**, nobody can open the persona and only admins can manage it. A hostname or operation that has no
  rule is admin-only.

### Where access is checked

1. **At the proxy.** For every request, the auth service maps the hostname to a persona, its owner and any grant, and answers yes or no. The map comes
   from a file that root writes and the auth service can only read. Shared services are admin-only.
2. **In the root agent.** Every operation has a rule for each role, and the agent applies it itself.

**The agent does not trust the console about who is asking.** The auth service signs a short statement with the user ID, role and
an expiry of at most 60 seconds. The console passes it on. The agent checks it with a public key, so it holds no new
secret. Caddy drops any copy a browser sends. The root command line needs no statement.

A flaw in the console then cannot give a standard user more access. Someone who fully controls the console can still act as
any person who is using it at that moment, including an admin.

### Operations a standard user may run

Each is limited to their own personas and archives. Everything else in the ADR-0009 list is admin-only, and so is any later
operation until this table names it.

| Operations | Extra limit |
| --- | --- |
| `list`, `catalog`, `status`, `job`, `list_archives` | Filtered. Another person's persona, archive or job answers "not found" |
| `create_persona`, `restore_persona` | At most 3 personas that are not archived, changeable for each user by an admin |
| `set_apps`, `enable_persona`, `disable_persona` | |
| `set_internet` | Internet or Off. "LAN only" and "Tailscale only" reach the owner's other devices, so an admin must set those |
| `app_credential_reveal`, `app_credential_set`, `app_credential_reset` | |
| `archive_persona`, `delete_persona` | Without `remove_from_backups`, which rewrites every snapshot |
| New: grant and end admin access | The persona's owner only |
| `matrix_profiles`, `matrix_cleanups`, `matrix_profile_connect`, `matrix_profile_code`, `matrix_profile_disconnect`, `matrix_profile_remove` | Only once an admin has linked the user to their own Matrix account |

- **A taken persona name is refused**, so a standard user can learn that a name exists, but not whose it is.
- **Model costs.** Haven makes OpenRouter keys on the owner's account for new personas, as today. A standard user's persona gets the
  usual monthly limit, and only an admin can raise it.
- **The audit log** records the user ID with each action.

### Matrix

- Each person can have one Matrix account of their own, linked by an admin. It keeps its own password, because Matrix apps
  cannot use the Haven sign-in.
- **A persona obeys its owner's Matrix account**, in place of one account for all of Haven. Existing personas keep the account they obey now.
- Moving a persona to another person, once its owner accepts, ends the old pairing. The new owner needs a new one-time code. The old owner is removed from
  the room, and keeps what their phone has already stored.
- An admin can disconnect or remove a persona's Matrix account but cannot pair with it.

### Managing users

A **Users** page for admins, through new agent operations that run one root tool:

| Action | Rule |
| --- | --- |
| Invite | Name and role. Returns a one-time setup link once, valid for at most 24 hours, never logged |
| Reset sign-in | A new setup link. Ends the person's sessions |
| Change role, disable, enable | Takes effect at once |
| Remove | Typed name. Refused while the person owns a persona or an archive |

The last enabled admin cannot be disabled, demoted or removed.

### Recovery

- The owner enrols at least two passkeys or security keys.
- A root command on Jarvis makes a new setup link for an admin without needing a sign-in.
- If Kanidm does not work at all, a root command on Jarvis switches back to today's password login. That login is for the
  owner only, and standard users are locked out while it is on.
- The login database is in the nightly backup, with a tested restore. If it is lost for good, everyone enrols again and gets a new
  user ID. Nobody can open the personas until an admin assigns them.

## Order

**Until every part of #679 is deployed, only admins can sign in.** This keeps a standard user from meeting a hostname or an operation
that is not checked yet. The last step of #679 lifts that rule.

1. #514: Kanidm and its root tool, then backup, doctor and upgrades, then Haven's sign-in through it.
2. #679: persona owner, then checks at the proxy, then roles in the agent and console, then the Users page.

## What was tested

On 2026-12-30, with Kanidm 1.12.4 on an x86 cloud machine and a simulated security key:

- One service token created people and groups, made setup links, and disabled and enabled an account.
- With two factors required, a password alone could not be saved.
- Sign-in through OpenID Connect worked with a passkey and with a password plus a one-time code. The token held a stable user ID, the groups
  and the sign-in time.
- Asking for a fresh sign-in with `max_age=0` worked.
- After an account was disabled, its refresh token was refused and it could not sign in.
- Memory use settled at about 130 MB.

**Not tested:** the Pi (an ARM64 image is published), a real security key or phone, Caddy in front, backup and restore, and an upgrade.
The first child of #514 must show that Kanidm runs on ARM64 behind Caddy before the rest is built. If it fails, the work stops and
this ADR is revised.

## Risks the owner accepts by merging

- **An upgrade every quarter.** A release that is not taken loses security fixes after 4 months.
- **Root on Jarvis can read every user's data**, and an admin who resets someone's sign-in could sign in as them, though not unnoticed.
- **If Kanidm is down**, nobody can start a session without the switch on Jarvis.
- **Some authenticator apps will not work.** Kanidm's one-time codes use SHA-256, which some apps ignore and then show wrong codes.
- **An open live connection can outlast its session.** Haven restarts a disabled user's persona apps to close them.
- **More people run agents on one Pi.** Personas are separated as in ADR-0008 and [ADR-0013](0013-rootless-container-runtime.md),
  but share the kernel, memory and home internet address.
- **Tailnet access.** Someone away from home must be let into the tailnet, where Tailscale's rules decide what else they reach.

## Options considered

| Option | Result |
| --- | --- |
| **Kanidm (chosen)** | Every sign-in method asked for, an API for the Users page, one small container |
| authentik | Complete, with its own admin pages, but asks for 2 CPU cores and 2 GB of memory, and needs PostgreSQL |
| Authelia | Lightest, but users live in a file or a separate LDAP server, and a passkey counts as one factor |
| Pocket ID | Passkeys only, no one-time codes |
| Passkeys added to `auth/app.py` | Haven would maintain its own login security code |

Not included: sharing a persona between users, more roles, Open WebUI for standard users, and signing in to Matrix with the Haven
login. Each needs a new owner decision.

## Rollback

Before #679, the switch on Jarvis brings back the password login and nothing else changes. After it, the same switch works, but
standard users cannot sign in. Persona data is never changed by either epic. Owners stay in the declarations and are ignored.

## Amendment 2026-12-31 — single sign-on for apps with their own login

On 2026-12-31 the owner asked that Haven's apps may reach Kanidm for single sign-on, "only when needed"; that an app without a login
gets no access, because the Haven sign-in and Caddy already protect it; and that any app with its own login uses single sign-on if
possible. Approved when the owner merges this text. Nothing here is implemented yet.

It replaces "No app or persona talks to Kanidm" with this order. An app uses the first that fits:

1. **No login of its own.** The Haven sign-in in front of it is enough. No access to Kanidm.
2. **It accepts an identity that Haven signed.** The auth service signs a short statement of who is asking, Caddy passes it on, and the app
   checks it with a public key. No access to Kanidm and no secret in the app. An app that would believe an unsigned header does not
   qualify, because other apps on its network could fake one.
3. **It can only sign in through OpenID Connect.** Then, and only then, it gets access to Kanidm.
4. **None of these.** It keeps its own login behind the Haven sign-in.

| App | Today | Becomes |
| --- | --- | --- |
| Persona Hermes, status pages, sample app | No login of their own | 1. No change |
| Admin console | Uses the Haven sign-in | No change. #683 covers its fresh sign-in |
| Persona file browser (FileBrowser) | Own `admin` password | 2, in [#695](https://github.com/jimbobsyouruncle/haven/issues/695) |
| Open WebUI | Own accounts | 3, in [#693](https://github.com/jimbobsyouruncle/haven/issues/693). Admins only, as above |
| Persona Agent Canvas | A key for its server, entered once per browser | 1, since 2027-01-01. Canvas supplies the key itself ([ADR-0008](0008-persona-runtime-isolation.md#amendment-2027-01-01--canvas-opens-without-a-key-prompt)) |
| Matrix | Own passwords | 4 for now. Element X needs an extra login service for it, which [ADR-0015](0015-matrix-chat.md) left out at first |

A new app, or a move to 3, is added to this table in a PR that the owner merges.

### Rules for every app

- **The Haven sign-in in front stays**, and decides on every request. An app's own session never opens it by itself, so persona ownership,
  the 24-hour limit of a grant, and disabling a person all still apply. Inside a persona's app, an admin with a grant can do what the owner can.
- **The app's own password sign-in is turned off** once single sign-on works. The switch on Jarvis that brings back Haven's password
  login brings these back too.
- **An existing account and its data are kept**, or the PR says what is lost before the owner merges it.

### Rules for a signed identity (2)

- It names the person, the one app and persona it is for, and expires within 60 seconds. It is signed with a key that is not the one
  used for the console, so an app cannot reuse it to act as an admin in the console or the agent.
- Caddy drops any copy a browser sends, and sends it to no other app.

### Rules for access to Kanidm (3)

- **A client for each app**, and for each persona if it is a persona app, with PKCE and one exact redirect address. An app without PKCE does not
  get access. Its scopes go only to the groups that may use the app.
- **Its secret** is in the root-only store of [ADR-0014](0014-secret-manager.md) and given to that app only.
- **It reaches only `https://id.<TLS_DOMAIN>`, through Caddy.** It never joins Kanidm's internal network, and never holds the service token. The
  admin APIs stay closed. Persona networks stay refused; a persona app that needs access gets an opening for its own reserved
  address only, never for the persona's agents.
- **The browser gets no Kanidm token.** The app may keep the tokens from its own sign-ins, and they are not valid for Haven.

**Not tested:** Kanidm with Open WebUI, and FileBrowser with a signed identity. FileBrowser's support was read in the source of the pinned version.
It could also use Kanidm directly, but that version does not send PKCE. Each issue starts by proving its sign-in. If that fails, the
work stops and comes back to the owner.

## Amendment 2027-01-01 — the file browser has no password

The owner approved this design on 2027-01-01 for [#695](https://github.com/jimbobsyouruncle/haven/issues/695), after the proof with
the pinned FileBrowser image. It is built in several PRs; until the last one the persona launcher, the console and the existing
password records are as before. For the file browser it replaces "the switch on Jarvis brings these back too" above.

- **No file browser password at all**, also under the switch back to Haven's password login. The auth service signs the same statement
  for that login, so the files open with no other step. None is shown, set or stored.
- **The statement** is a second signed identity (rules above), with its own key. It names the person, and the persona as a group,
  and lives 60 seconds at most. The key is kept over restarts, root and the auth service can read it, and without it no file browser opens.
- **Caddy gives the file browser the statement and nothing else that signs anybody in**: no cookie, no `Authorization`, no `jwt` or
  `auth` in the address, and no cookie back. Its event stream ends after 4 minutes, like what an admin opens on a grant.
- **The old database is kept.** Each person is an ordinary account in it, never its admin. Old share links, API tokens, preferences and
  history are no longer available through Haven, and no new shares can be made.
- **Old sessions and tokens stay valid inside the persona's own network** until they expire or are removed with the database. That
  network's containers already mount the same files.
- **The old password is replaced** by a random one that nobody holds, and the readable copies are removed, for every persona and
  unencrypted archive. An encrypted archive is cleaned when it is restored. Backups made before keep their copies until they expire.
