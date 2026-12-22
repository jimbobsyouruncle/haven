# ADR-0014 — Secret manager in the admin console

**Status:** Proposed, 2026-12-22. The direction is the owner's decision of 2026-12-22: rotate
credentials in the existing env files, restart the affected container when needed, and build the
secret manager into the admin console instead of adding a vault product or a key broker. Everything
else here is a proposal until the owner merges it. Nothing is implemented, deployed or verified.
**Amends:** [ADR-0002](0002-persona-credentials.md), which left automatic rotation and credential
migration unapproved, and [ADR-0009](0009-web-admin-console.md), whose operation allowlist grows.
**Related:** [ADR-0008](0008-persona-runtime-isolation.md), [ADR-0011](0011-persona-encryption-at-rest.md),
[#375](https://github.com/jimbobsyouruncle/haven/issues/375) (earlier write-up, parked in
[#450](https://github.com/jimbobsyouruncle/haven/issues/450)),
[#562](https://github.com/jimbobsyouruncle/haven/issues/562).

## Context

Provider keys are pasted by hand into each persona's Hermes and into the stack env file. Nobody
rotates them, and a new persona cannot reach a model until the owner makes a key for it. The owner
wants one management key per provider that creates and rotates the others, and a new persona that
gets its own key automatically.

## Options considered

| Option | Result |
| --- | --- |
| **Console secret manager writing env files (chosen)** | Reuses the console, the host agent and the hardware-bound key wrapping. Apps are unchanged. A rotation restarts the app |
| Broker that adds the key to each model call | Keeps the key away from the agent, but adds a service every model call depends on and a firewall opening. The owner rejected it as too complicated |
| OpenBao or HashiCorp Vault | Another server to run and unlock. Provider rotation, env files and restarts would still be Haven code |
| Infisical | Rotates OpenRouter and Cloudflare keys itself, but its documented minimum memory does not fit beside Ollama on the Pi |
| Delinea Secret Server, CyberArk Conjur | Delinea needs Windows Server and SQL Server. Conjur has no comparable built-in rotation |
| LastPass as the runtime source | Its command-line tool needs a full account login and has no scoped machine credential. It stays the owner's own safe for the management keys |

## Decision

### Components

- **Store.** `/etc/haven/secrets/`, `root:root` `0700`, one `0600` file per secret. Values are
  encrypted with AES-256-GCM under a key derived from the Pi's OTP device key, as in ADR-0011 but
  with its own HKDF info string. The associated data binds the format version and secret name. The
  store is outside every container mount, every persona directory and the backup set.
- **Tool.** One root-run script, `scripts/haven-secrets.py`, owns the store, the provider calls and
  the env file writes. The admin agent runs it with fixed arguments and passes a typed value on
  standard input only. A daily systemd timer runs the same tool for due rotations.
- **Console.** A Secrets page lists each secret's name, provider, where it is used, last rotation,
  next rotation and last result. The owner can paste a value, rotate now and set the schedule.
  **There is no reveal**: a stored value is never sent back to the console.

### Kinds of secret

| Kind | Examples | Rotation |
| --- | --- | --- |
| Management key | OpenRouter management key | Pasted by the owner. Never written to an env file |
| Managed key | One OpenRouter key per persona | Created, capped, rotated and deleted by Haven |
| Pasted key | RunPod key, which has no documented creation API | Haven reminds the owner, tests the pasted value and installs it |

The first version manages OpenRouter only, plus pasted keys. **Cloudflare is deferred**: a token
that can create tokens can grant more than Haven needs, so putting one on the Pi is a separate owner
decision.

Out of scope: the restic repository password (losing it loses every backup), the auth cookie secret,
deploy and SSH keys, GitHub Actions secrets, and the shared Hermes that #562 retires.

### Where values are written

Destinations are a fixed table in the tool: a persona app's env file with a named variable, or a
named variable in the stack env file. A request can never supply a path or a variable name.

A persona's env file is in a directory the persona can write, so root must not trust it. The tool
opens each path component without following symlinks, requires a regular file with one link and the
persona's owner, changes only the managed variable, keeps every other line, and replaces the file
atomically with the same owner and mode `0600`. If the managed value was changed outside Haven, for
example in the Hermes WebUI, the tool stops for that secret and the console asks whether to take over.

### Rotation

1. Take the persona apply lock. If it is held, try again at the next run.
2. Create the new key at the provider, with the persona's monthly limit and an expiry date 30 days
   after the next planned rotation. Record it as pending before writing any env file.
3. Test the new key against the provider. If that fails, delete it and change nothing.
4. Write the env file and restart only the app that uses it.
5. Check that the app is running. If it is not, put the old value back, restart, and delete the new key.
6. Delete the old key at the provider and clear the pending record.

An interrupted run is finished or undone from the pending record on the next run. The old key works
until step 6. The default schedule is every 90 days at a quiet hour, settable per secret, with an off
switch. The restart ends whatever the agent is doing, so the hour must avoid its scheduled jobs.
Doctor warns about a failed or overdue rotation and about a key close to expiry.

A narrow restart subcommand is added to the persona launcher. ADR-0009 lists `restart_app`, but the
agent does not have it yet. The restart verifies the persona firewall before the app starts, as `up`
does today.

### Persona lifecycle

| Event | Key |
| --- | --- |
| Create with Hermes and internet on | Create a key with a monthly limit and install it. If the provider is unreachable the persona is still created and the console shows the key as missing |
| Archive | Disable the key |
| Rehydrate | Enable the key, or create a new one if it is gone |
| Delete | Delete the key. A provider failure never blocks the delete; it is reported and retried |
| Restore from backup | Rotate, because the restored env file may hold a deleted key |

Existing personas keep their hand-entered keys until the owner chooses **Manage this key**. Haven
cannot delete the old hand-made key unless the owner does so at the provider.

### New operations in the ADR-0009 allowlist

| Operation | Kind | Effect |
| --- | --- | --- |
| `secrets_list` | read | Names, states and dates only |
| `secret_set` | secret | Stores and tests a pasted value. The value is never returned, logged, audited or put in a job or argument |
| `secret_rotate` | write | Runs the rotation above for one secret |
| `secret_policy_set` | write | Sets the interval, hour, monthly limit or off switch, within fixed bounds |

They use the existing admin session, exact `Origin` and CSRF checks. The tool calls only fixed
provider hosts over verified HTTPS and never sends anything but key-management requests.

## Risks the owner accepts by merging

- **The agent can read its own key.** The value is in its env file, so a malicious prompt could leak
  it. The monthly limit bounds the cost and rotation bounds the time. This is unchanged from today.
- **The OpenRouter management key is on the Pi.** Root on the Pi could use it to create or change any
  key on the account, including limits. Capping automatic top-up at OpenRouter bounds the loss.
- **Control of the console** can replace, rotate or stop rotating keys, but not read them.
- **Env files stay in backups**, inside restic's encryption. Rotated keys in old snapshots are dead.
- **A new Pi cannot open the store.** The owner pastes the management keys again, so they must also
  be kept in the owner's password manager.

## Delivery

At most four issues, each its own PR, filed once this ADR is merged:

1. Store, tool and OpenRouter provider, with offline tests against a fake provider.
2. Launcher restart subcommand and rotation with rollback, for one persona.
3. Console page, agent operations and persona lifecycle hooks.
4. Timer, doctor checks, and pasted keys for the stack env file (RunPod).

Agent Canvas as a persona app (#564) keeps its provider settings differently from Hermes. How it
receives a managed key is decided there.

## Acceptance

- Offline tests cover: a symlinked, hard-linked or wrongly owned env file is refused; other lines are
  unchanged; a failure or kill at every rotation step leaves one working key; no value appears in
  output, logs, jobs, arguments or audit lines; unknown secrets, fields and destinations are refused.
- One rotation of a test persona on Jarvis: Hermes answers with the new key, the old key is refused by
  the provider, and other personas are not restarted.
- Open WebUI's RunPod function takes its key from the environment only as a default, so a saved setting
  may win. Issue 4 must prove that a changed env value reaches it before calling that rotation supported.

## Rollback

Turn rotation off in the console. Env files keep working keys, and hand entry in the Hermes WebUI
works as it does today. Set new keys before the managed ones reach their expiry date.
