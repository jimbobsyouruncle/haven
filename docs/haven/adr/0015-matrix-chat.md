# ADR-0015 — Encrypted Matrix chat with personas

**Status:** Approved by the owner's merge of [#633](https://github.com/jimbobsyouruncle/haven/pull/633) on 2026-12-27. Nothing
was implemented then. Epic: [#628](https://github.com/jimbobsyouruncle/haven/issues/628).
**Amended 2026-12-27** (owner request: "I want attachments on"; in effect with the owner's merge): attachments are on; see
[Attachments](#attachments). The first version left them off.
**Amended 2026-12-27** (owner decision after the first tests of [#630](https://github.com/jimbobsyouruncle/haven/issues/630); in
effect with the owner's merge): a one-time code replaces the comparison on both sides, the server checks uploads by content only,
and the Element X test moves to the first throwaway persona on the Pi; see [What the first tests showed](#what-the-first-tests-showed).
**Amended 2026-12-29** (owner decision; in effect with the owner's merge): the console may restart a server that does not
answer; see [Managing the server from the console](#managing-the-server-from-the-console). That section is built.
**Amended 2026-12-28** (owner decision; in effect with the owner's merge): a persona's Matrix keys also stay out of the nightly
backup; see [Backups](#backups).
**Amended 2026-12-28** (owner decisions for [#629](https://github.com/jimbobsyouruncle/haven/issues/629)): how the server starts,
its key, and what stays readable; see [Running the server](#running-the-server).
**Amended 2026-12-28** (owner request: "a matrix section added to the admin webui that enables full management of the matrix
server"; in effect with the owner's merge): accounts and groups in the console; see [Managing the server](#managing-the-server-from-the-console).
**Amended 2026-12-29** (owner request: "add a matrix account for any persona hermes profile but not by default"; in effect with the
owner's merge): accounts belong to Hermes profiles, not personas; see [Accounts for Hermes profiles](#accounts-for-hermes-profiles).
**Amended 2026-12-28** (owner decisions for [#631](https://github.com/jimbobsyouruncle/haven/issues/631) after its first test; in
effect with the owner's merge): the path to the server, limits on persona accounts and restarts; see
[How profiles connect](#how-profiles-connect).
**Amended 2026-12-29** (owner request approved that day: connect from the console, with a QR code to add a phone; in effect with the owner's
merge): see [QR code](#qr-code).
**Amends:** [ADR-0008](0008-persona-runtime-isolation.md): no Matrix Authentication Service at first, and one narrow
network path from a connected persona to the Matrix server.
**To be amended by [ADR-0016](0016-multi-user-login.md)** (2026-12-30) when its epics are built: a persona answers to its own owner's Matrix account.
Until then this text describes what runs.
**Related:** [ADR-0009](0009-web-admin-console.md#matrix), [ADR-0011](0011-persona-encryption-at-rest.md),
[ADR-0014](0014-secret-manager.md).

## Context

On 2026-12-27 the owner asked for a shared Matrix service with end-to-end encryption, where the server can never
read messages and deleting a persona deletes its Matrix messages. It is for the home network and Tailscale.

ADR-0008 already approves one shared, non-federated Synapse server, with a separate bot account, credentials and
device keys for each persona. It does not cover deletion, backups or the network path. The Hermes commit Haven
pins has a Matrix adapter, but read at source it does not meet the owner's rule (see [Hermes](#hermes)).

## Decision

### Server

- One shared **Synapse** container on a pinned image, with its own unprivileged identity. Off until the owner enables it.
- The server name is **`daemonhub.dev`** (the value of `TLS_DOMAIN`), so accounts look like `@name:daemonhub.dev`.
  **It cannot be changed later** without starting again. The server itself answers at `matrix.<TLS_DOMAIN>`.
- Federation, open registration, guests, URL previews and usage reports are off. Haven creates every account.
- A small Synapse module, kept in this repository, refuses unencrypted messages, rooms without encryption, and
  uploads that are recognisably not encrypted (see [Attachments](#attachments)). Synapse's own setting only makes encryption the default, so it is not enough.
- SQLite, in one directory encrypted with its own fscrypt key. Synapse recommends PostgreSQL for most servers. One
  owner and a few personas do not justify a second database container; Synapse has a tool to move later.

### Running the server

*Added 2026-12-28. The owner approved these five points before the first pull request of #629.*

- **A root service** unlocks the encrypted directory and starts Synapse at boot. A root command turns Matrix on and off and
  creates accounts. If the directory is locked or not encrypted, Matrix does not start, and the rest of Haven still does.
- **Its own key store.** The directory's key is a root-only file wrapped with the device key, apart from the persona keys.
- **Some text stays readable by the server:** room names and topics, display names and other profile fields, account data and
  device-to-device messages. The module refuses what it can: pictures, the reason given for a join, leave, invite, removal or
  ban, and state events a chat room does not need. Matrix spaces therefore do not work. If Element X needs a refused type, the list grows.
- **The registration secret is temporary.** It exists only while an account is created, which restarts Synapse twice.
- **`matrix.<TLS_DOMAIN>` is same-site with the other Haven pages.** Caddy strips the Haven cookie there and passes only the
  client and media paths, so a harmful page elsewhere on the domain gains no session.

### Access and sign-in

- Caddy serves `matrix.<TLS_DOMAIN>` and `/.well-known/matrix/client` on the main domain to the same home and
  Tailscale addresses as the rest of Haven. Nothing is public. The `/_synapse` admin paths are refused there.
- **These routes do not use the Haven sign-in page**, because Matrix apps cannot complete it. Synapse's own password
  and rate limits protect them. The owner's Matrix password must be long and not used elsewhere.
- No Matrix Authentication Service at first. Element X still accepts a password without it, but Element has said that
  it intends to require the newer sign-in. Adding the service then needs an amendment.

### Hermes

The adapter in `NousResearch/hermes-agent` at `3d0a61ac94e1181985177fdd975c4efeb478e9b7` has these gaps, even with
encryption set to `required`. They were found by reading the source and then reproduced on 2026-12-27:

| Gap | Haven's patch |
| --- | --- |
| Sends plain text when the server says a room is unencrypted, and uploads a file unencrypted when that query fails | Never send a message or file without encryption |
| Shares message keys with unverified devices, so a hijacked server could add a device and read new messages | Share only with the owner's devices, and only those signed by the owner's pinned identity. Nobody else in the room gets keys |
| No check was found that an incoming message was encrypted, so a hijacked server could pose as the owner | Ignore every message that did not arrive encrypted from a signed device |

The owner's Matrix identity is confirmed once, with a **one-time code**. Haven shows the code when a persona is connected, on a
channel the owner already trusts (the console or the command line). The owner sends it in the encrypted room, and the persona
pins the identity that signed the sending device. The code is random, expires after 10 minutes, works once and allows few
attempts. Until it is accepted, the persona answers nothing else. If the identity changes later, the chat stops with a clear
error, and only connecting again pins a new one. A persona answers only the owner, only in its approved room. Reactions are not
encrypted, so they never approve an action. The Matrix libraries go in an optional image layer; other personas keep
today's image content.

### Attachments

Files are encrypted on the sending device. The key travels inside the encrypted message, so the server cannot open them.

- **Haven patches the adapter's uploads.** Today it encrypts the file but gives the server its real name and type. The
  patch sends neither, and refuses to upload a file it could not encrypt.
- **The server module refuses** content it recognises as an ordinary image, document or archive. Synapse does not give a module
  the declared type or name. This is a safety net against mistakes: other plain content, such as a text file, is accepted. The
  encryption is done by Element X and the patched adapter, not enforced here. Profile and room pictures are refused too.
- **The persona keeps a file list.** Synapse cannot tell which room an encrypted file belongs to, but the persona decrypts
  the message that names it. The patch records the server ID of every file and thumbnail in its room before it decides
  whether to open it. The list holds no names or keys and stays in the persona's data. Haven checks each entry's form and
  that the owner or that persona uploaded it before it deletes anything.
- **Unused files expire.** Synapse deletes a file that nobody has opened for 90 days. This catches a file the persona never
  saw, for example one sent while it was off. Such a file cannot be deleted with the persona and stays, encrypted, until
  it expires. The console says so. Opening an old file in the chat after it expires fails.
- **Size limit:** 50 MB per file. The adapter's own default is 100 MB, so Haven sets both to the same value.
- **Hermes keeps its own decrypted copy** in the persona's encrypted data. It is backed up and deleted with the persona,
  like its other files, and the persona's model provider may receive what it reads.

### Persona accounts and network

- Each connected Hermes profile has its own bot account, device, recovery key and private room. Its token and keys stay in
  its persona's encrypted directory. An unencrypted persona cannot connect, because its keys could not be crypto-erased.
- The firewall opens one address and port from each connected persona: an internal listener on Haven's proxy that leads only to
  the Matrix server (see [How profiles connect](#how-profiles-connect)). Personas still cannot
  reach each other, and the server cannot open a connection to a persona. All four network settings keep their meaning.
- A new server admin credential stays in the root-only store of ADR-0014. No persona, console or job sees it.
- Chatting gives no control over Haven. ADR-0009 still requires a separate decision for that.

### Managing the server from the console

*Added 2026-12-28 at the owner's request; in effect with the owner's merge. Built in [#632](https://github.com/jimbobsyouruncle/haven/issues/632) (Agents)
and [#646](https://github.com/jimbobsyouruncle/haven/issues/646) (Server, Accounts, Groups).*

The console gets a **Matrix** section with four parts. The operations are in
[ADR-0009](0009-web-admin-console.md#matrix-server-operations).

| Part | What the owner can do |
| --- | --- |
| **Server** | See whether it runs, its version, its storage use, and the fixed settings; restart it, also when it does not answer (owner decision of 2026-12-29; never while Matrix is off or locked) |
| **Accounts** | List, add, rename, reset the password, see and sign out devices, disable and enable, remove for good, and mark which account is the owner's |
| **Groups** | List every room; create a group; add and remove members of groups made here; delete a group and its messages |
| **Agents** | One line for each Hermes profile of every persona, with add, disconnect and remove for each one's account, and unfinished cleanups ([#632](https://github.com/jimbobsyouruncle/haven/issues/632)) |

- **One root tool** does the work. It talks to Synapse's admin API from inside the container, so `/_synapse` stays closed in Caddy
  and no network path is added. The admin token arrives on standard input. The console and the agent never hold it.
- **One service account**, `@haven-admin`, is the server admin credential described under
  [Persona accounts and network](#persona-accounts-and-network). #631 uses the same one; whichever is built first creates it. It
  has no encryption keys, is hidden in the console, and cannot be changed there.
- **Adding an account no longer restarts the server**, except the first time, when the service account itself is made with the
  temporary registration secret.
- **A name that exists is refused.** Synapse's own call would silently replace that account's password. The names of
  personas and of the service account are refused too. A removed account's name can never be used again.
- **Passwords** are generated, or typed with at least 16 characters. They are shown once, in the response only.
- **A password reset signs out every device.** The person then needs their recovery key to read old messages. Haven cannot
  recover it, and the page says so.
- **The owner's account** cannot be disabled or removed, because every persona answers only to it.
- **Persona accounts and rooms are read-only here.** Only the Personas part and deleting or archiving the persona change them.
- **Groups made here** are encrypted and private. New members see no earlier messages. The service account creates the group, gives
  one chosen person control, and leaves. To change members it rejoins for a moment, which everyone in the group can see.
  The server's rate limits are lifted for this one account, so a change to a large group cannot stop half way.
  They use room version 11: in version 12 the creator keeps permanent control and could not come back after leaving.
- **Groups made in an app** are listed and can be deleted. Their members are managed in the app.
- **People search stays off**, so accounts do not appear in each other's search. Someone who knows a full name can still
  look it up and see its display name.

**Left out:** turning Matrix on or off, which redeploys all of Haven and stays a root command; settings such as the upload limit,
which stay in the reviewed files; reading messages, which the server cannot do; pictures and Matrix spaces, which the module refuses;
and federation, open sign-up and guests.

**What the owner accepts by merging.** Whoever controls a signed-in console could add an account, put it in a group made here and
read messages sent from then on. Members would see it join. They could also reset a password, delete groups or lock people out.
They could not read earlier messages or command a persona, because personas accept only the owner's pinned identity.

**Checked on 2026-12-28**, on an x86 computer against Synapse 1.167.1 with Haven's template and server module: adding accounts without
a restart, the silent password replacement, reset, disable, removal, listing, group creation, adding and removing members, and
deletion. Rejoining failed in a version 12 group and worked in version 11. **Not tested:** Element X, real encrypted
messages in such a group, and the Pi.

### Accounts for Hermes profiles

*Added 2026-12-29 at the owner's request; in effect with the owner's merge. Nothing here is built.*

A persona's Hermes always has a `default` profile and can have others, each with its own instructions, memory and chats. Elsewhere
in this ADR, a persona's Matrix account, room, keys, pin and file list mean those of one profile.

- **None by default.** Creating a persona or a profile creates no account. The owner adds one for a chosen profile in the console's
  Matrix section or with the root command. A persona can have none, one or several, and `default` needs none.
- **The owner picks the account name.** Haven suggests the persona's name for `default` and `persona-profile` for others. A root-only
  record ties each account to its persona and profile. The name must be free, and may be a persona's name only for a profile of that persona.
- **One room for each account.** Two profiles never share a room, so the upstream problem of only one profile answering in a shared room
  ([hermes-agent#141435](https://github.com/NousResearch/hermes-agent/issues/141435)) does not arise.
- **The code is asked for, not pushed.** Adding an account runs as a job, because the first one in a persona rebuilds its Hermes with the
  Matrix libraries. When it is done, the owner presses a button to see that account's one-time code. It is shown once, in that response only.
- **Disconnect** signs the account out and locks it. The chat stays, and connecting again needs a new code. The
  recovery key stays too, in the profile's key store (owner, 2026-12-29): with it, Hermes signs the new device as the account's
  own, so apps need not warn about an unverified one. It is not in the backup, and only the same account gets it. **Remove** also
  purges its room, uploads, listed files and keys. The name can be used again, unlike one removed under Accounts.
- **Persona actions cover every account it has.** Delete cleans up all of them, and archive locks all.
- **A profile that was deleted or renamed in Hermes** shows as missing, with Remove as the only action. If its file list is gone, the owner's
  files in that room stay, encrypted, until they expire.
- **Profile names come from the persona**, so Haven treats them as untrusted: fixed characters, a limit on the number, and no links followed.
- **The firewall rule** opens with a persona's first account and closes with its last.

**Profiles are not a security boundary.** All profiles of a persona run as one user and share its files. Each can read the others' chats and
Matrix keys. Separate accounts keep conversations apart, not secrets. Use another persona for that.

**Tested on 2026-12-28**, on an x86 computer with the pinned Hermes, Haven's guard and a real Synapse 1.167.1: three profiles of one
persona chatted at the same time, each only in its own room, and `default` could be left without an account. A named profile
without an account never used another's. A persona with only `default` did take a login key from the process environment, so the
guard must read each profile's own files instead. With that change it refused. **Not tested:** the Pi, Element X, memory use with several
accounts, and the network path.

### QR code

*Added 2026-12-29 (owner request, approved that day). The owner had the QR code of the one-time code removed the same day.*

The console draws one QR code itself; nothing is sent to another service to make it.

- **Add a phone** holds `https://mobile.element.io/element/?account_provider=<server name>&login_hint=mxid:<owner's user ID>`
  ([Element's link format](https://docs.element.io/latest/element-server-suite-pro/administration/mobile-client-provisioning/)),
  and no password, token or code. Element X fills in the server. With password sign-in only its iOS app fills in the user name.
  **Privacy:** on a phone without the app, the link opens Element's website, which then sees the server name and the user name.
- **The one-time code** has no QR code: Element X accepts no link that fills in a message (its iOS and Android source, read
  2026-12-29), so scanning only gave text to copy. The page shows the code with a Copy button. The owner sends it by hand in the persona's chat: that
  message, from a verified device, proves to the persona that the chat server is not posing as the owner. Haven must not send it
  for them.

### How profiles connect

*Added 2026-12-28 after the owner approved these decisions for #631; in effect with the owner's merge. The
command that connects a profile is not built yet.*

- **Path to the server.** Haven's proxy gets one internal listener for personas, never published on the host, home network or
  Tailscale. It passes Matrix client and media requests and refuses the admin, login, sign-up and password ones. It is plain
  HTTP inside the Pi; message contents are encrypted end to end, but a persona's login key passes in the clear there. A firewall
  rule opens it only for connected personas.
- **Limits on persona accounts.** The server refuses to let one create a room or invite anyone, and lets it join only rooms that
  Haven invites it to. It also cannot change a room's name, topic or settings, or remove anyone. Haven marks these accounts
  with Synapse's `bot` user type when it creates them; nothing may clear that mark.
- **Login and recovery keys** stay in files in the profile's key store, which the backup leaves out. The guard reads them only there,
  never from the environment, `.env` or `config.yaml`, and refuses a store that belongs to another profile name.
- **Restarts.** Adding or disconnecting an account can restart the persona's Hermes and interrupt its running chats and tasks.
  Haven says so and asks first.
- **A model key** (owner decision, 2026-12-29). Connecting a named profile that has neither an OpenRouter key nor a
  model provider of its own gives it the persona's key, whose monthly limit it then shares
  ([ADR-0014](0014-secret-manager.md#where-values-are-written)). Profiles of one persona already share its files, so
  this widens no boundary. Disconnect and remove leave the key: the profile is also used without Matrix, and it may
  have been typed by hand. Whether a profile has a key is read from its own files, which the persona can change.
- **At most four accounts per persona,** until memory use is measured on the Pi.
- **Rooms Haven did not create** are reported and never purged.

**What the owner accepts:**

- A hijacked persona could attack Haven's proxy through this listener. The alternative, joining the persona to the server's network,
  would expose the server's admin interface to it.
- Two hijacked personas working together could pass each other small hidden messages through the server. Synapse 1.167.1 has
  no setting that stops this without breaking encryption. Other personas ignore such messages.

### Deletion

Deleting a persona does this, in order:

1. Stop the persona, and record its account, rooms and file list in a root-only cleanup list.
2. On the server: end its logins, purge its rooms, delete its uploads and the files on its list, and deactivate its account.
3. Delete its data as today, which destroys its message keys (ADR-0011).

If the server cannot be reached, step 3 still runs. The cleanup stays on the list, is retried, and shows as
unfinished until the server confirms it. Archiving locks the account; restoring unlocks it.

- **A damaged account record stops the action.** If Haven cannot read its own list of accounts, it cannot tell what to clean up, so
  delete, archive and restore refuse before changing anything.
- **An archived persona keeps its accounts.** A new persona with the same name does not get them. If the server is down while
  archiving, the archive finishes and says that the lock is pending; Haven retries it.

### Backups

**Matrix data is not backed up.** A deleted chat then has no copy in R2. If the Pi is lost, the Matrix history is lost,
and the server, accounts and connections are set up again. Hermes keeps its own record of each conversation in the
persona's data, which is backed up and removed as today.

**A persona's Matrix keys are not backed up either.** The nightly backup takes a persona's whole directory today, so it must
leave out the persona's Matrix key store (`crypto.db` and its companion files), access token and recovery key. Otherwise a
deleted persona's keys could stay in old backups.

- These live in their own files, apart from the persona's other settings, so that nothing else is left out.
- The exclusion is in place and tested before the first persona is connected (#631), the throwaway one included.
- A backup without them counts as complete. After a restore, each persona is connected to Matrix again and gets a new device.

### Moving off `libolm`

*Added 2026-12-27 at the owner's request; in effect with the owner's merge.*

`libolm` is temporary. Haven moves to its replacement, `vodozemac`, once a Hermes release supports it. Upstream work is open
in [hermes-agent#158673](https://github.com/NousResearch/hermes-agent/pull/158673), which was not merged or reviewed when
last seen (a copy of the page from 2026-12-12). Haven does not carry that change itself.

- **The move is a Hermes update.** Haven's refusals and file rules must pass their tests on the new library first.
- **The conversion is one-way.** As proposed upstream, it rewrites the persona's key store (`crypto.db`) after copying it.
  Going back needs the earlier Hermes and that copy.
- **The copy is allowed.** "Not backed up" above does not forbid it. It stays in the persona's encrypted directory, never goes
  to R2, is removed once the chat works on the new library, and is destroyed with the persona. The exclusion
  under [Backups](#backups) must cover this copy before the move.
- **To prove in #630 before the rest is built:** `libolm` builds and loads in the ARM64 Hermes image. The pinned Hermes selects
  Python 3.14, and `python-olm` 3.2.16 has ready-made ARM64 builds only up to Python 3.12, so it is compiled from source.
  That worked on x86 with Python 3.14.6 on 2026-12-27; ARM64 is untested. If it fails, the work stops and this ADR is revised.

## What the encryption does not hide

- The server sees who talks, when, message and file sizes, room names and reactions.
- Root on the Pi can read a running persona's data, and so its conversations.
- The persona's model provider sees the conversation, as it does today.

## Risks the owner accepts by merging

- **A second login page** that the Haven sign-in does not protect, reachable from home and Tailscale devices.
- **`libolm`, for now.** The encryption library the adapter uses was deprecated by its authors on 2024-07-31 and gets no
  fixes. They do not believe its known flaws can be attacked over a network. See
  [Moving off `libolm`](#moving-off-libolm).
- **A server admin credential** on the Pi. Whoever has root could delete rooms or take over accounts, but not read
  past messages with it.
- **Copies on the owner's devices.** Haven cannot erase what a phone has stored, or the owner's encrypted key backup.
- **Traces on flash.** Purged rows can survive in flash as encrypted text. The persona's keys are gone, but the owner's
  key backup could still open that text.
- **First contact.** A server that is already hijacked while a persona is being connected could pass the code on and have its own
  identity pinned. Comparing a code on both sides would prevent that, but the adapter's library has no support for it.
- **A plain file from another app.** The server cannot recognise every unencrypted file.
- **Files a persona never saw** outlive it by up to 90 days after they were last opened, as encrypted data.
- **Files as untrusted input.** Hermes opens what the owner sends. A harmful file could act with that persona's access,
  as with a file uploaded through its web page today.
- **A patch to maintain.** Every Hermes update must keep the three refusals and the file rules. If their tests fail, the update waits.

## Options considered

| Option | Result |
| --- | --- |
| **Shared Synapse (chosen)** | One login for the owner, documented purge functions, already approved in ADR-0008 |
| One server for each persona | The cleanest deletion, but a separate login and server for every persona |
| Tuwunel or Continuwuity | Lighter. Their purge functions were not confirmed |
| Cloudflare Tunnel | Public login page, and Cloudflare would see logins and metadata |
| Tailscale Funnel | Public login page, but traffic is decrypted only on the Pi. First choice if public access is ever needed |

Public access, phone push, calls and federation each need a new owner decision. Haven alerts stay in
[#450](https://github.com/jimbobsyouruncle/haven/issues/450).

## Delivery and acceptance

[#629](https://github.com/jimbobsyouruncle/haven/issues/629) server,
[#630](https://github.com/jimbobsyouruncle/haven/issues/630) Hermes,
[#631](https://github.com/jimbobsyouruncle/haven/issues/631) persona connection and deletion,
[#632](https://github.com/jimbobsyouruncle/haven/issues/632) console,
[#645](https://github.com/jimbobsyouruncle/haven/issues/645) management tool and
[#646](https://github.com/jimbobsyouruncle/haven/issues/646) its console section. Each lists its acceptance. Only a throwaway
persona is connected until #631's deletion is proven. The first work in #629 and #630 must prove, before the rest is built:

- the module can refuse all three things without breaking key exchange, normal chat or encrypted files;
- a photo with a thumbnail and a document sent each way arrive intact, and every file is on the persona's list;
- signed-device-only key sharing works between the patched adapter and an independent Matrix client;
- Synapse runs within its memory limit on the Pi.

If one fails, the work stops and this ADR is revised. **Element X** is tested with the first throwaway persona on the Pi, before
any real persona is connected. If that fails, finished code may need rework.

### What the first tests showed

On 2026-12-27, on an x86 computer, the real adapter at the pinned commit ran against Synapse 1.167.1 and matrix-js-sdk 45.4.0 with
its Rust encryption library:

- Each gap above was reproduced, and a prototype of the patch refused each one. A photo and a document arrived intact each way.
- The server module refused plain messages, rooms without encryption, and a plain image and PDF. Chat and encrypted files still worked.
- Raising the adapter's trust threshold is not enough by itself: it accepts a replaced identity when the key store is new, and it
  shares keys with other room members. The pin and the owner-only list are both needed.
- **Not tested:** `libolm` on ARM64, Element X, and memory use on the Pi. Synapse used at most about 157 MiB on x86.

## Rollback

Disconnect the personas and turn the service off. Haven then behaves as before. The Matrix data stays encrypted on
the Pi until the owner deletes it.
