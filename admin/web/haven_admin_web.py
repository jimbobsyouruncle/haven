#!/usr/bin/env python3
"""haven-admin: the owner's web console (ADR-0009, issues #348, #349, #350 and #388).

An unprivileged, stateless HTTP service behind Caddy at admin.<TLS_DOMAIN>.
Caddy enforces the LAN/tailnet allowlist and the Haven login before any
request arrives here, and strips the haven_auth cookie. This service holds no
secrets, no Docker socket and no persona storage. Its only backend is the
haven-admin-agent Unix socket.

Pages: the status page (the status service's redacted JSON and a diagnostic download,
#440), the personas page with its switcher, the create and change forms, the
disable and archive confirmations and a job view. Every displayed value is HTML-escaped.
The only state-changing requests are the form POSTs in FORMS. Each needs the
exact console Origin and a CSRF
token matching the console's __Host- cookie, and every field is checked
against the agent's own rules before anything reaches the agent. The agent
checks them again. Python standard library only.
"""
import base64
import collections
import concurrent.futures
import datetime
import hmac
import html
import http.client
import http.server
import importlib.util
import ipaddress
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
from pathlib import Path

# The QR encoder beside this file. Loaded by path: `python -I` keeps the script's directory off sys.path.
_QR = importlib.util.spec_from_file_location("qr_code", Path(__file__).resolve().parent / "qr_code.py")
qr_code = importlib.util.module_from_spec(_QR)
_QR.loader.exec_module(qr_code)

MAX_RESPONSE = 4 * 1024 * 1024
AGENT_TIMEOUT = 300
STATUS_WORKERS = 3     # Status page reads sent beside `list`, each its own connection to the agent (#713)
# The status service (ADR-0009, status page amendment, #440): the only network peer besides Caddy.
STATUS_TARGET = ("status", 8088)
STATUS_TIMEOUT = 3
MAX_STATUS = 1024 * 1024
STATUS_HOSTPORT = re.compile(r"([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9-]{1,63})*):([1-9][0-9]{0,4})")

# The agent's own name rules; values from the agent are checked again here
# before they reach a URL.
PERSONA_NAME = re.compile(r"[a-z][a-z0-9-]{0,25}")
APP_NAME = re.compile(r"[a-z][a-z0-9-]{0,15}")
# <persona>-<UTC timestamp>, an archive directory name (#445). The agent checks it again.
ARCHIVE_NAME = re.compile(r"([a-z][a-z0-9-]{0,25})-[0-9]{8}T[0-9]{6}Z")
ROUTE_HOST = re.compile(r"[a-z][a-z0-9-]{0,62}")
DOMAIN = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
RESERVED_PERSONAS = ("backup", "canvas", "deploy", "hermes", "ollama", "webui")
MAX_APPS = 16
# Bulk disable and archive (#478): at most this many personas in one request. The agent checks again.
MAX_BULK = 20
JOB_ID = re.compile(r"[0-9a-f]{32}")
# Double-submit CSRF token. __Host- means only admin.<TLS_DOMAIN> itself can
# set it (Secure, Path=/, no Domain), so a persona app on a sibling subdomain
# cannot plant one. The Origin check is the other half.
CSRF_COOKIE = "__Host-haven_admin_csrf"
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
MAX_BODY = 4096
MATRIX_ON_DELETE = ("<p><strong>Matrix accounts of all its profiles, if any:</strong> they, their chats and uploads are removed from the "
                    "Matrix server. Your phone and other devices may keep copies. A file the persona never saw stays "
                    "on the server, encrypted, until it expires (90 days unopened). If the server cannot be reached, "
                    "the delete still happens here and Haven keeps retrying the server part.</p>")
MATRIX_ON_ARCHIVE = ("<p>Its Matrix accounts, if any, are locked and their chats kept. Rehydrating brings them back "
                     "without pairing again.</p>")
MATRIX_ON_RESTORE = ("<p>Matrix accounts, if any, are unlocked without pairing again, unless the job says to connect "
                     "one again.</p>")
ARCHIVE_GUIDE = "https://github.com/jimbobsyouruncle/haven/blob/main/persona-apps/GUIDE.md#8-archive-or-restore-a-persona"

# path -> (agent operation, form fields)
FORMS = {
    "/create": ("create_persona", frozenset({"csrf", "persona", "apps", "internet", "capabilities"})),
    "/apps": ("set_apps", frozenset({"csrf", "persona", "apps", "capabilities"})),
    "/internet": ("set_internet", frozenset({"csrf", "persona", "internet"})),
    "/enable": ("enable_persona", frozenset({"csrf", "persona", "apps", "capabilities"})),
    "/disable": ("disable_persona", frozenset({"csrf", "persona", "confirm"})),
    # One app at a time: the console derives the new app list from the
    # persona's current one and sends set_apps.
    "/app-enable": ("set_apps", frozenset({"csrf", "persona", "app"})),
    "/app-disable": ("set_apps", frozenset({"csrf", "persona", "app", "confirm"})),
    # Archive also needs the persona name typed again ("typed"), sent to the
    # agent as its "confirm" field. Only a disabled persona offers it.
    "/archive": ("archive_persona", frozenset({"csrf", "persona", "confirm", "typed"})),
    # FileBrowser's admin password (#352). The agent gets the literal app "files".
    # The answer is the page itself, never a job or a redirect.
    "/credential-reveal": ("app_credential_reveal", frozenset({"csrf", "persona"})),
    "/credential-reset": ("app_credential_reset", frozenset({"csrf", "persona"})),
    # The owner types the password (#352). The agent sets it like a reset and returns no value.
    "/credential-set": ("app_credential_set", frozenset({"csrf", "persona", "password", "again"})),
    # Restore an archive (#445). Posted only from its confirmation page. It deletes nothing,
    # so by the owner's decision it needs no password re-entry.
    "/restore": ("restore_persona", frozenset({"csrf", "archive", "confirm"})),
    # Delete a persona, or an archive (#410). Posted only from their confirmation pages. "typed" is the
    # name the owner typed again. There is no mode: every delete is a secure delete (#505). No password re-entry (owner decision, #492).
    "/delete": ("delete_persona", frozenset({"csrf", "persona", "confirm", "typed", "remove_from_backups"})),
    "/delete-archive": ("delete_persona", frozenset({"csrf", "archive", "confirm", "typed", "remove_from_backups"})),
    # A read: starts one doctor.sh run as a job. No persona, no field but the token.
    "/doctor": ("doctor", frozenset({"csrf"})),
    # Start one backup (#429). Posted only from its confirmation page (GET /backup-run). No field
    # reaches the agent: the op takes none. The answer is the System page, never a job.
    "/backup-run": ("backup_run", frozenset({"csrf", "confirm"})),
    # Persona encryption (#490). Each is posted only from its confirmation page with the phrase
    # or name typed ("typed"). By the owner's decision (#492) none needs password re-entry.
    # No path turns encryption off, runs tune2fs or touches the OTP key.
    "/encryption-enable": ("enable_persona_encryption", frozenset({"csrf", "typed"})),
    "/encrypt": ("encrypt_persona", frozenset({"csrf", "persona", "confirm", "typed"})),
    "/remove-plaintext": ("remove_persona_plaintext", frozenset({"csrf", "persona", "confirm", "typed"})),
    # Secret manager (ADR-0014, #571). The pasted value is posted in the body only, typed twice, and
    # sent to the agent once. The answer is a page that never holds it. There is no reveal.
    "/secret-set": ("secret_set", frozenset({"csrf", "secret", "value", "again"})),
    "/github-token": ("github_token_set", frozenset({"csrf", "persona", "preset", "repos", "value", "again", "take_over"})),
    "/secret-rotate": ("secret_rotate", frozenset({"csrf", "persona", "mode", "take_over", "target"})),
    "/secret-policy": ("secret_policy_set", frozenset({"csrf", "persona", "interval_days", "hour", "limit", "auto", "target"})),
    "/key-reminder": ("key_reminder_set", frozenset({"csrf", "name", "use", "date"})),
    "/key-reminder-remove": ("key_reminder_set", frozenset({"csrf", "name"})),
    "/key-reminder-done": ("key_reminder_done", frozenset({"csrf", "name"})),
    # #622: the key is dns or r2, and the box beside the button must be ticked.
    "/cloudflare-rotate": ("cloudflare_rotate", frozenset({"csrf", "key", "confirm"})),
    # Emergency: every key Haven can make itself. Posted only from its confirmation page, with the phrase typed.
    "/rotate-all": ("rotate_all_keys", frozenset({"csrf", "phrase"})),
    "/test-keys": ("secrets_test", frozenset({"csrf"})),
    # Matrix accounts for Hermes profiles (#632). "restart" is the ticked box, "typed" the account name typed
    # again. The code comes back in the answer to /matrix-code only; "once" stops a reload from making another.
    "/matrix-connect": ("matrix_profile_connect", frozenset({"csrf", "persona", "profile", "account", "restart"})),
    "/matrix-disconnect": ("matrix_profile_disconnect", frozenset({"csrf", "persona", "profile", "restart"})),
    "/matrix-remove": ("matrix_profile_remove", frozenset({"csrf", "persona", "profile", "account", "typed", "restart"})),
    "/matrix-code": ("matrix_profile_code", frozenset({"csrf", "persona", "profile", "once", "pair_again"})),
    # #646: the server's accounts. "once" keeps a reload from making or resetting a password again.
    "/matrix-account-add": ("matrix_account_create",
                            frozenset({"csrf", "once", "account", "display_name", "password", "again"})),
    "/matrix-account-reset": ("matrix_password_reset", frozenset({"csrf", "once", "account", "password", "again"})),
    "/matrix-account-update": ("matrix_account_update",
                               frozenset({"csrf", "account", "display_name", "enabled", "owner"})),
    "/matrix-device-remove": ("matrix_device_remove", frozenset({"csrf", "account", "device", "all"})),
    "/matrix-account-remove": ("matrix_account_remove", frozenset({"csrf", "account", "typed"})),
    "/matrix-restart": ("matrix_restart", frozenset({"csrf", "restart"})),
    "/matrix-group-create": ("matrix_group_create", frozenset({"csrf", "name", "admin", "member"})),
    "/matrix-group-member": ("matrix_group_members", frozenset({"csrf", "group", "add", "remove"})),
    "/matrix-group-delete": ("matrix_group_delete", frozenset({"csrf", "group", "typed"})),
    # ADR-0016 (#686), the persona's owner only. "typed" is the persona name again.
    "/grant": ("grant_access", frozenset({"csrf", "persona", "hours"})),
    "/end-access": ("end_access", frozenset({"csrf", "persona"})),
    "/accept-move": ("accept_move", frozenset({"csrf", "persona", "typed", "restart"})),
    # ADR-0016 "Managing users" (#687). Each is posted from GET /users/confirm. "user" is the permanent ID,
    # "person" the name shown. "once" keeps a reload from making a second setup link.
    "/user-invite": ("user_invite", frozenset({"csrf", "once", "person", "role", "matrix"})),
    "/user-reset": ("user_reset", frozenset({"csrf", "once", "user", "person"})),
    "/user-role": ("user_role", frozenset({"csrf", "user", "person", "role"})),
    "/user-disable": ("user_disable", frozenset({"csrf", "user", "person"})),
    "/user-enable": ("user_enable", frozenset({"csrf", "user", "person"})),
    "/user-remove": ("user_remove", frozenset({"csrf", "user", "person", "typed"})),
    "/user-link": ("user_link_matrix", frozenset({"csrf", "user", "person", "account"})),
    "/user-limit": ("set_persona_limit", frozenset({"csrf", "user", "person", "max_personas"})),
    # The signed-in person's own answer to a changed Matrix link (ADR-0016).
    "/matrix-link-answer": ("matrix_link_answer", frozenset({"csrf", "accept", "account"})),
}
USER_MANAGEMENT_PATHS = ("/user-invite", "/user-reset", "/user-role", "/user-disable", "/user-enable",
                         "/user-remove", "/user-link", "/user-limit", "/matrix-link-answer")
PERSON_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
PERSON_RESERVED = re.compile(r"(admin|idm_.*|haven.*|anonymous)")
USER_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
USER_JOB_OPS = ("user_reset", "user_role", "user_disable", "user_remove", "matrix_link_answer")
ROLES = {"admin": "Admin", "user": "Standard user", "none": "No access"}
SETUP_LINK = re.compile(r"https://id\.[a-z0-9.-]{1,253}/ui/reset\?token=[A-Za-z0-9._~-]{1,200}")
# The agent's name rules for Matrix (#632).
MATRIX_PATHS = ("/matrix-connect", "/matrix-disconnect", "/matrix-remove", "/matrix-code")
MATRIX_ADMIN_PATHS = ("/matrix-account-add", "/matrix-account-reset", "/matrix-account-update", "/matrix-device-remove",
                      "/matrix-account-remove", "/matrix-restart",
                      "/matrix-group-create", "/matrix-group-member", "/matrix-group-delete")
MATRIX_ROOM = re.compile(r"![!-~]{1,254}")
MATRIX_MAY_HAVE = " It may have happened: check the list before trying again."
MATRIX_ACCOUNT = re.compile(r"[a-z][a-z0-9._-]{0,31}")
MATRIX_PROFILE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
MATRIX_CODE = re.compile(r"[ABCDEFGHJKLMNPQRSTUVWXYZ2-9]{10}")
MATRIX_ONCE = re.compile(r"[A-Za-z0-9_-]{22}")
MATRIX_CHAT = ("syncing", "not-syncing", "not-connected", "unserved", "down", "stopped", "parked", "missing", "unknown")
# state -> (words, tone, the actions on the row)
MATRIX_STATES = {
    "none": ("No account", "muted", (("connect", "Connect"),)),
    "adding": ("Not finished", "warn", (("connect", "Finish connecting"), ("remove", "Remove"))),
    "connected": ("Connected", "ok", (("code", "Show code"), ("disconnect", "Disconnect"), ("remove", "Remove"))),
    "disconnected": ("Disconnected", "muted", (("connect", "Connect again"), ("remove", "Remove"))),
    "cleanup_pending": ("Removal not finished", "warn", (("remove", "Retry removal"),)),
    "missing": ("Profile is gone", "bad", (("remove", "Remove"),)),
}
MATRIX_UNREAD = {
    "locked": "The persona is locked. Unlock it on the Encryption page.",
    "busy": "Another change was running. Reload in a minute.",
    "timeout": "It did not answer in time. Reload to try again.",
    "record_unreadable": "Haven's record of Matrix accounts could not be read.",
    "unavailable": "Its profiles could not be read.",
}
MATRIX_JOB_TITLES = {"matrix_account_update": "Change account", "matrix_device_remove": "Sign out",
                     "matrix_account_remove": "Remove account", "matrix_group_create": "Make group",
                     "matrix_group_members": "Change group members", "matrix_group_delete": "Delete group", "matrix_restart": "Restart the Matrix server"}
MATRIX_OFF = {
    "matrix_off": "Matrix is turned off on this host.",
    "directory_locked": "The Matrix data directory is locked or not encrypted.",
    "not_answering": "The Matrix server is not answering.",
    "not_set_up": "The Matrix server has no accounts set up yet.",
    "busy": "Another Matrix change is running. Reload in a minute.",
    "owner_not_set": "No Matrix account is marked as the owner's. Mark yours under Accounts before connecting a persona.",
    "unavailable": "The Matrix server's accounts could not be read.",
}
SECRET_PATHS = ("/github-token", "/secret-set", "/secret-rotate", "/secret-policy", "/key-reminder", "/key-reminder-remove",
                "/key-reminder-done", "/cloudflare-rotate", "/rotate-all", "/test-keys")
SECRET_JOB_OPS = ("secret_rotate", "cloudflare_rotate", "rotate_all_keys", "secrets_test")
ROTATE_ALL_PHRASE = "rotate everything"
OPENROUTER_KEY = re.compile(r"sk-or-[A-Za-z0-9_-]{16,200}")
MANAGEMENT_SECRET = "openrouter-management"
RUNPOD_SECRET = "runpod-api"
GITHUB_TOKEN = re.compile(r"github_pat_[A-Za-z0-9_]{30,240}")  # fine-grained only
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.\.?$)[A-Za-z0-9._-]{1,100}")
GITHUB_KEY_NAME = re.compile(r"github-persona-[a-z][a-z0-9-]{0,25}")
GITHUB_NEW_TOKEN = "https://github.com/settings/personal-access-tokens/new"
# #572: GitHub's template URL fills in name, expiry and permissions; it cannot choose repositories.
# No preset asks for administration, workflows or secrets.
GITHUB_PRESETS = {
    "read": ("Read only", (("contents", "read"), ("issues", "read"), ("pull_requests", "read"))),
    "code": ("Code", (("contents", "write"), ("issues", "write"), ("pull_requests", "write"))),
}
RUNPOD_KEY = re.compile(r"(?!sk-|github_pat_|gh[pousr]_)[A-Za-z0-9_-]{32,200}")
REMINDER_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
REMINDER_USE = re.compile(r"[A-Za-z0-9 .,()/-]{1,80}")
REMINDER_DATE = re.compile(r"20[2-9][0-9]-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])")
# The same rule as the agent: text shaped like a key is never a name or a use.
KEY_SHAPED = re.compile(r"(?i)\b(sk-|github_pat_|gh[pousr]_|xox[a-z]-|tskey-|akia|bearer|-----begin)|"
                        r"(?=[A-Za-z0-9_+/=-]*[0-9])(?=[A-Za-z0-9_+/=-]*[A-Za-z])[A-Za-z0-9_+/=-]{20,}")
POLICY_RANGES = {"interval_days": (7, 365, "Days between rotations"), "hour": (0, 23, "Hour (UTC)"),
                 "limit": (1, 500, "Monthly limit (USD)")}
RENEW_STATES = {"expired": ("Expired", "bad"), "renew_now": ("Renew now", "bad"), "renew_soon": ("Renew soon", "warn"),
                "ok": ("OK", "ok"), "no_date": ("No date set", "warn")}
RENEW_REASONS = ("rotation failed", "rotation overdue", "renewal failed", "rejected by the provider")
RENEW_NOTES = ("never expires", "date lookup failed")
# The only addresses a "Make a new key" link may point at: the fixed ones the agent knows.
RENEW_LINKS = frozenset({
    "https://openrouter.ai/settings/management-keys", "https://openrouter.ai/settings/keys",
    "https://github.com/settings/personal-access-tokens/new", "https://console.runpod.io/user/settings",
    "https://dash.cloudflare.com/?to=/:account/api-tokens", "https://dash.cloudflare.com/?to=/:account/r2/api-tokens",
    "https://login.tailscale.com/admin/settings/keys"})
# Bulk forms (#478), posted only from the /bulk confirmation page. The persona field repeats; archive
# also sends one "typed.<persona>" field per persona. No password re-entry (owner decision, #492).
FORMS["/bulk-disable"] = ("disable_persona", frozenset({"csrf", "persona", "confirm"}))
FORMS["/bulk-archive"] = ("archive_persona", frozenset({"csrf", "persona", "confirm"}))
# Bulk delete (#410): one typed name per persona like archive. No mode (#505).
FORMS["/bulk-delete"] = ("delete_persona", frozenset({"csrf", "persona", "confirm", "remove_from_backups"}))
BULK_PATHS = ("/bulk-disable", "/bulk-archive", "/bulk-delete")
BULK_ACTIONS = {"disable": "/bulk-disable", "archive": "/bulk-archive", "delete": "/bulk-delete"}
BULK_TYPED = ("/bulk-archive", "/bulk-delete")
# Bulk rehydrate and delete of archives (#506), posted only from the /archives-bulk confirmation page. The
# archive field repeats; delete also sends one "typed.<archive>" field per archive. No mode (#505), no
# password re-entry (#492).
FORMS["/bulk-restore"] = ("restore_persona", frozenset({"csrf", "archive", "confirm"}))
FORMS["/bulk-delete-archives"] = ("delete_persona", frozenset({"csrf", "archive", "confirm", "remove_from_backups"}))
ARCHIVE_BULK_PATHS = ("/bulk-restore", "/bulk-delete-archives")
ARCHIVE_BULK_ACTIONS = {"rehydrate": "/bulk-restore", "delete": "/bulk-delete-archives"}
# The agent's two sentences every delete page and job shows (ADR-0009 "Deleting a persona or an archive").
DELETE_BACKUP_CAVEAT = ("<p><strong>Delete cannot be undone from the Pi.</strong> Unless you also remove it from backups "
                        "(the box on this page), backups still hold this data until their retention expires, about "
                        "six months. Without the box, removing it from backups is an owner step on the host: see "
                        f'<a href="{html.escape(ARCHIVE_GUIDE)}" target="_blank" rel="noopener noreferrer">Archive or '
                        "restore a persona</a> in the persona guide.</p>")
DELETE_FLASH_CAVEAT = ("<p><strong>On flash storage only crypto-erase is a guarantee.</strong> Overwriting files and "
                       "trimming the filesystem cannot reach cells that wear levelling has already moved. Only an "
                       "encrypted persona is crypto-erased (its key is destroyed), and that covers this Pi, not the "
                       "backups.</p>")
DELETE_CAVEATS = DELETE_BACKUP_CAVEAT + DELETE_FLASH_CAVEAT
# The optional "Also remove from backups" box on every delete form (#508). Unchecked by default: an absent field is "no".
BACKUP_OPTION = ('<p class="backup-option"><label><input type="checkbox" name="remove_from_backups" value="yes"> '
                 'Also remove from backups</label></p>'
                 '<p class="hint">Removal rewrites every backup snapshot without this data and then prunes, which is '
                 'slow on a Pi. It runs after the delete, and the job stays open until it ends. If the backup bucket '
                 'uses Object Lock, the data stays in the bucket until the lock expires. Leave the box unticked and '
                 'backups keep the data for about six months.</p>')
BACKUP_STATES = {"removed": ("ok", "Removed from backups"),
                 "blocked": ("bad", "Blocked by Object Lock"),
                 "busy": ("warn", "Not run: a backup or another removal was busy"),
                 "failed": ("bad", "Failed"),
                 "skipped": ("muted", "Not requested"),
                 "pending": ("muted", "Waiting for the delete"),
                 "running": ("warn", "Running (slow on a Pi)")}
BACKUP_NOTES = {
    "blocked": "The backup bucket denied the delete, as Object Lock does: the data stays in the bucket until its lock "
               "expires. The delete on the Pi stands. Finish the removal with the steps in the guide, from the "
               "trusted retention machine.",
    "busy": "Nothing was changed in the backups. The delete on the Pi stands. Remove it from backups later with the steps in the guide.",
    "failed": "The backups may still hold this data. The delete on the Pi stands. Retry from the host with the steps in the guide.",
    "skipped": "No removal from backups was requested for this one.",
}
BACKUP_REASON = re.compile(r"[a-z][a-z_]{0,47}")
# What every delete does, by the persona's or archive's encryption state (#505). Always a secure delete.
DELETE_EFFECT = {
    "encrypted": "<p>It is encrypted, so its key is destroyed first (crypto-erase) and what is left cannot be "
                 "read. The remaining files are then removed.</p>",
    "unencrypted": "<p>It is not encrypted, so every file is overwritten once, the tree is removed, and the "
                   "filesystem is trimmed. That is a best effort on flash, not a guarantee.</p>",
    None: "<p>An encrypted persona or archive is crypto-erased: its key is destroyed first. An unencrypted one has "
          "every file overwritten once, the tree removed and the filesystem trimmed, which is a best effort on "
          "flash, not a guarantee.</p>",
}
ENCRYPTION_PATHS = ("/encryption-enable", "/encrypt", "/remove-plaintext")
ENCRYPTION_OPS = ("enable_persona_encryption", "encrypt_persona", "remove_persona_plaintext")
# Their jobs have no app links: turn-on has no persona, and remove-plaintext starts nothing.
NO_APP_LINK_OPS = ("enable_persona_encryption", "remove_persona_plaintext", "accept_move") + SECRET_JOB_OPS
ENABLE_PHRASE = "encrypt new personas"
ENCRYPTION_ISSUE = "https://github.com/jimbobsyouruncle/haven/issues/389"
ENCRYPTION_STATES = ("encrypted", "unencrypted", "locked", "inconsistent", "none")
# Disable and archive actions are posted only from their confirmation page
# (GET on the same path), which says what is kept. The POST needs confirm=yes.
CONFIRM = ("/disable", "/app-disable", "/archive")
CREDENTIAL_PATHS = ("/credential-reveal", "/credential-reset", "/credential-set")
# The typed FileBrowser password: the provisioner's record shape, 24 to 64 characters.
TYPED_PASSWORD = re.compile(r"[A-Za-z0-9_-]{24,64}")
PASSWORD_RULE = "24 to 64 letters, digits, hyphens or underscores"
APPLY_OPS = ("create_persona", "set_apps", "set_internet", "disable_persona", "enable_persona")
STEP_LABELS = {
    "move": "Move to the new owner",
    "provision": "Provision identity and storage",
    "reconcile": "Start apps and apply the internet setting",
    "routes": "Write routes and reload Caddy",
    "doctor": "Run doctor.sh",
    "restore": "Move the archive's data and declaration back and check the persona",
    "delete": "Archive if needed, then delete: crypto-erase, or overwrite and remove, and check no container log is left",
    "archive": "Remove containers, route and network, then move the data into the archive",
    "marker": "Create the encryption marker",
    "encrypt": "Copy the data into an encrypted directory, check it and swap it in",
    "remove_plaintext": "Check the persona, then delete its plaintext copy",
    "rotate": "Create, test and install a new key, restart the app, then delete the old key",
    "create": "Create a key with a monthly limit and install it, then restart the app",
    "key_create": "Create the persona's key (a failure here does not undo the persona)",
    "key_disable": "Disable the persona's key at the provider",
    "key_enable": "Enable the persona's key at the provider",
    "key_delete": "Delete the persona's key at the provider",
    "token_delete": "Revoke the persona's GitHub token",
    "canvas_rotate": "Create and test a new key, put it in Canvas, then delete the old key",
    "canvas_create": "Create a key with a monthly limit and put it in Canvas",
    "canvas_key_create": "Create the persona's Canvas key (a failure here does not undo the persona)",
    "canvas_key_disable": "Disable the persona's Canvas key at the provider",
    "canvas_key_enable": "Enable the persona's Canvas key at the provider",
    "canvas_key_delete": "Delete the persona's Canvas key at the provider",
    "cloudflare_dns": "Create and test a new DNS key, load it in Caddy, then delete the old key",
    "cloudflare_r2": "Create and test a new backup key and write it; the next complete backup decides which key stays",
    "test_keys": "Ask each key's provider whether it still works (read-only)",
    "matrix_connect": "Make the account and its private chat, and restart the persona's Hermes",
    "matrix_account_update": "Change the account",
    "matrix_device_remove": "Sign the device out",
    "matrix_account_remove": "Remove the account",
    "matrix_restart": "Restart the server",
    "matrix_group_create": "Make the group",
    "matrix_group_members": "Change the members",
    "matrix_group_delete": "Delete the group",
    "matrix_disconnect": "Sign the account out, lock it and remove its login from the profile",
    "matrix_remove": "Delete the account, its chat, its files and its keys",
}
# The owner-only restore and backup removal steps.
# Shown wherever an app that needs a model provider meets internet off (#386, #564).
# Hermes and Canvas cannot reach a cloud provider or the host's Ollama through the
# persona firewall's default drop. Names come from this fixed table only.
MODEL_APPS = {"hermes": "Hermes", "canvas": "Canvas"}
# One-click starting points for the create page: /create?with=<name>. An app name
# preselects that app; a starter below preselects its apps (all must be in the catalog).
STARTERS = {"developer": ("canvas", "files"), "finance": ("hermes", "files")}
# A starter may also preselect every capability of one subject (#604).
STARTER_SUBJECTS = {"finance": "Finance"}
CAPABILITY_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
MAX_CAPABILITIES = 10


# The four network settings (#567): form value -> (agent value, label). A persona has one.
NETWORKS = {"on": (True, "Internet"), "lan": ("lan", "LAN only"),
            "tailscale": ("tailscale", "Tailscale only"), "off": (False, "Off")}


def network_of(entry):
    """The form word for a persona entry: an older agent reply only has the internet flag."""
    word = {"internet": "on", "lan": "lan", "tailscale": "tailscale", "off": "off"}.get(entry.get("network"))
    return word or ("on" if entry.get("internet") else "off")


def internet_text(apps):
    """The model-provider warning for the model apps among APPS, in table order."""
    names = [label for app, label in MODEL_APPS.items() if app in apps]
    one = len(names) == 1
    return (f"{' and '.join(names)} {'needs' if one else 'need'} a model provider {'it' if one else 'they'} can reach. "
            "Internet reaches cloud models. LAN only and Tailscale only work with a model server on that network. "
            "Off reaches no model provider.")


def internet_note(apps, hidden=False):
    """The warning callout, or an empty string when no listed app needs a model provider."""
    if not any(app in MODEL_APPS for app in apps):
        return ""
    return (f'<p class="callout warn" role="note"{" hidden" if hidden else ""} data-model-warning>'
            f'{html.escape(internet_text(apps))}</p>')


class AgentError(Exception):
    """The agent could not be reached or refused the request."""

    def __init__(self, message, status=502, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


class FormError(Exception):
    """A form value failed validation. The message never echoes the value."""


def call_agent(path, request, timeout=AGENT_TIMEOUT):
    """Send one JSON request to the agent and return its result."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(path)
            sock.sendall(json.dumps(request, separators=(",", ":")).encode() + b"\n")
            sock.shutdown(socket.SHUT_WR)
            data = b""
            while len(data) <= MAX_RESPONSE:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
    except OSError:
        raise AgentError("The admin agent is not reachable.") from None
    if len(data) > MAX_RESPONSE:
        raise AgentError("The admin agent sent too much data.")
    try:
        response = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise AgentError("The admin agent sent an invalid response.") from None
    if not isinstance(response, dict):
        raise AgentError("The admin agent sent an invalid response.")
    if not response.get("ok"):
        message = response.get("message")
        raise AgentError(message if isinstance(message, str) else "The admin agent refused the request.", 409,
                         response.get("error"))
    return response.get("result")


# Who is looking at this request (#686): set anew for each one. It chooses what is shown, never what is
# allowed: the agent judges every operation, and the auth service every app.
VIEWER = threading.local()


def is_admin():
    return getattr(VIEWER, "role", "admin") == "admin"


def claimed_role(statements):
    """The role in the auth service's statement, unchecked: Caddy alone sets that header. It stands only
    while the agent has not answered; the agent's answer replaces it."""
    try:
        claims = statements[0].split(".")[0]
        role = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["role"]
        return role if len(statements) == 1 and role in ("admin", "user") else None
    except (IndexError, ValueError, TypeError, KeyError, RecursionError):
        return None


def closed(entry):
    """True when the agent says another person owns the persona and no grant of theirs is running."""
    access = entry.get("access")
    return isinstance(access, dict) and access.get("yours") is False and not access.get("grant_until")


# Every page and form, for everyone or for admins only. A path in neither does not exist (404).
ADMIN_PAGES = ("/", "/status", "/system", "/backup-run", "/deploy-log", "/encryption", "/secrets", "/rotate-all",
               "/matrix/group", "/matrix/group-delete", "/matrix/account", "/matrix/account-remove",
               "/users", "/users/confirm", "/matrix-link") + ENCRYPTION_PATHS
USER_PAGES = ("/healthz", "/job", "/archives", "/restore", "/delete", "/delete-archive", "/matrix",
              "/matrix/connect", "/matrix/disconnect", "/matrix/remove", "/matrix/code", "/credential-set", "/bulk",
              "/archives-bulk", "/persona", "/create", "/hub", "/personas") + CONFIRM
ADMIN_POSTS = (("/diagnostic", "/doctor", "/backup-run") + ENCRYPTION_PATHS + SECRET_PATHS + MATRIX_ADMIN_PATHS
               + USER_MANAGEMENT_PATHS)
USER_POSTS = ("/create", "/apps", "/internet", "/enable", "/disable", "/app-enable", "/app-disable", "/archive",
              "/restore", "/delete", "/delete-archive", "/grant", "/end-access",
              "/accept-move") + CREDENTIAL_PATHS + MATRIX_PATHS + BULK_PATHS + ARCHIVE_BULK_PATHS


class Catalog(dict):
    """{app: browser_route}, carrying the reviewed Hermes capabilities beside it (#604)."""

    capabilities = {}


def catalog_apps(result):
    """{app: browser_route} from the agent's catalog, names checked again."""
    apps = Catalog()
    apps.capabilities = catalog_capabilities(result)
    for item in (result or {}).get("apps", []) if isinstance(result, dict) else []:
        if isinstance(item, dict) and isinstance(item.get("app"), str) and APP_NAME.fullmatch(item["app"]):
            apps[item["app"]] = bool(item.get("browser_route"))
    return apps


# --------------------------------------------------------------------------
# Form validation: the agent's own rules, applied before any write request.
# --------------------------------------------------------------------------

def catalog_capabilities(result):
    """{id: entry} from the agent's catalog, every field checked again."""
    found = {}
    for item in (result or {}).get("capabilities", []) if isinstance(result, dict) else []:
        if (isinstance(item, dict) and isinstance(item.get("id"), str) and CAPABILITY_ID.fullmatch(item["id"])
                and all(isinstance(item.get(k), str) and len(item[k]) <= 200 for k in ("label", "description", "subject"))
                and item.get("network") in ("none", "internet")):
            found[item["id"]] = item
    return dict(list(found.items())[:MAX_CAPABILITIES])


def parse_form(body, max_fields=MAX_APPS + MAX_CAPABILITIES + 8):
    """Return {name: [values]} from an urlencoded body, or raise FormError."""
    try:
        pairs = urllib.parse.parse_qsl(body.decode("ascii"), keep_blank_values=True, strict_parsing=bool(body),
                                       max_num_fields=max_fields, errors="strict")
    except (UnicodeDecodeError, ValueError):
        raise FormError("The form could not be read.") from None
    fields = {}
    for key, value in pairs:
        fields.setdefault(key, []).append(value)
    return fields


def one(fields, name):
    values = fields.get(name) or []
    if len(values) != 1:
        raise FormError("The form is missing a field or repeats one.")
    return values[0]


def valid_persona(value):
    if not PERSONA_NAME.fullmatch(value) or value in RESERVED_PERSONAS:
        raise FormError("Use a persona name of 1 to 26 lowercase letters, digits or hyphens that starts "
                        "with a letter and is not reserved.")
    return value


def valid_archive(value):
    match = ARCHIVE_NAME.fullmatch(value)
    if not match or match.group(1) in RESERVED_PERSONAS:
        raise FormError("Pick an archive from the Archived personas page.")
    return value


def valid_apps(values, catalog):
    if not values:
        raise FormError("Pick at least one app. Disabling a persona is a separate step.")
    if len(values) > MAX_APPS or len(set(values)) != len(values) or any(app not in catalog for app in values):
        raise FormError("Pick apps only from the reviewed catalog, each once.")
    return list(values)


def valid_internet(value):
    if value not in NETWORKS:
        raise FormError("Network must be Internet, LAN only, Tailscale only or Off.")
    return NETWORKS[value][0]


def changed_apps(path, app, catalog, current):
    """The app list after enabling or disabling one app; or FormError."""
    if not APP_NAME.fullmatch(app):
        raise FormError("Pick an app from the list.")
    # Apps no longer in the reviewed catalog are dropped, as on "Apply apps".
    kept = [name for name in current if name in catalog]
    if path == "/app-disable":
        if app not in current:
            raise FormError("That app is not enabled for this persona.")
        apps = [name for name in kept if name != app]
        if not apps:
            raise FormError("That is the persona's only app. Disable the persona instead.")
    else:
        if not current:
            raise FormError("This persona is disabled. Re-enable it first.")
        if app in current:
            raise FormError("That app is already enabled.")
        if app not in catalog:
            raise FormError("Pick apps only from the reviewed catalog, each once.")
        apps = kept + [app]
    return valid_apps(apps, catalog)


class BulkMismatch(FormError):
    """Typed names that do not match their personas. `wrong` lists the personas, never the typed text."""

    def __init__(self, message, wrong):
        super().__init__(message)
        self.wrong = wrong


def bulk_names(values, check=valid_persona, noun="persona"):
    """The selected personas (or archives), each validated, once, 1 to MAX_BULK of them; or FormError."""
    if not values:
        raise FormError(f"Select at least one {noun}.")
    if len(values) > MAX_BULK:
        raise FormError(f"Select at most {MAX_BULK} {noun}s at a time.")
    names = [check(value) for value in values]
    if len(set(names)) != len(names):
        raise FormError(f"Each {noun} can be selected once.")
    return names


def backups_flag(fields, request, allowed):
    """Add remove_from_backups (#508) when the box was ticked. An absent field means no; any other value is refused."""
    if "remove_from_backups" in allowed and "remove_from_backups" in fields:
        if fields["remove_from_backups"] != ["yes"]:
            raise FormError("The form has an invalid field.")
        request["remove_from_backups"] = True


def build_bulk_request(path, fields):
    """The agent request for a bulk form, every value validated; or FormError (BulkMismatch for typed names)."""
    typed_names = path in BULK_TYPED
    names = bulk_names(fields.get("persona"))
    allowed = FORMS[path][1] | ({f"typed.{name}" for name in names} if typed_names else set())
    if set(fields) - allowed:
        raise FormError("The form has an unexpected field.")
    if one(fields, "confirm") != "yes":
        raise FormError("Confirm the change on its confirmation page.")
    request = {"op": FORMS[path][0], "personas": names}
    backups_flag(fields, request, FORMS[path][1])
    if typed_names:
        # Never echo what was typed; name only the personas whose field is wrong.
        wrong = [name for name in names if fields.get(f"typed.{name}") != [name]]
        if wrong:
            done = "deleted" if path == "/bulk-delete" else "archived"
            raise BulkMismatch(f"A typed name does not match its persona, so nothing was {done}. "
                               f"Check: {', '.join(wrong)}.", wrong)
        request["confirms"] = list(names)
    return request


def build_archive_bulk_request(path, fields):
    """The agent request for a bulk rehydrate or archive delete (#506); or FormError (BulkMismatch for typed names)."""
    names = bulk_names(fields.get("archive"), valid_archive, "archive")
    typed = path == "/bulk-delete-archives"
    if set(fields) - (FORMS[path][1] | ({f"typed.{name}" for name in names} if typed else set())):
        raise FormError("The form has an unexpected field.")
    if one(fields, "confirm") != "yes":
        raise FormError("Confirm the change on its confirmation page.")
    request = {"op": FORMS[path][0], "archives": names}
    backups_flag(fields, request, FORMS[path][1])
    if typed:
        # Never echo what was typed; name only the archives whose field is wrong. One wrong field refuses all.
        wrong = [name for name in names if fields.get(f"typed.{name}") != [name]]
        if wrong:
            raise BulkMismatch("A typed name does not match its archive, so nothing was deleted. "
                               f"Check: {', '.join(wrong)}.", wrong)
        request["confirm_archives"] = list(names)
    return request


def request_names(fields):
    """The persona names of a bulk form that already passed bulk_names."""
    return list(fields.get("persona") or [])


def build_matrix_request(path, fields):
    """The agent request for one Matrix form; or FormError."""
    op, allowed = FORMS[path]
    if set(fields) - allowed:
        raise FormError("The form has an unexpected field.")
    request = {"op": op, "persona": valid_persona(one(fields, "persona")), "profile": one(fields, "profile")}
    if not MATRIX_PROFILE.fullmatch(request["profile"]):
        raise FormError("That is not a profile name Haven accepts.")
    if "restart" in allowed:
        if fields.get("restart") != ["yes"]:
            raise FormError("Tick the box to agree to the restart. Nothing was changed.")
        request["restart"] = True
    if "pair_again" in fields:
        if "pair_again" not in allowed or fields["pair_again"] != ["yes"]:
            raise FormError("The form has an unexpected field.")
        request["pair_again"] = True
    if "account" in allowed:
        account = one(fields, "account")
        if not MATRIX_ACCOUNT.fullmatch(account):
            raise FormError("Use a lowercase account name of up to 32 letters, digits, dots, hyphens and "
                            "underscores, starting with a letter.")
        if "typed" not in allowed:
            request["account"] = account
        elif one(fields, "typed") != account:
            raise FormError("The name you typed does not match. Type the account name exactly to remove it.")
        else:
            request["confirm_account"] = account
    return request


def _build_group(op, fields, request):
    """The agent request for one Groups form; or FormError."""
    def account(value):
        if not MATRIX_ACCOUNT.fullmatch(value):
            raise FormError("Choose an account from the list.")
        return value

    if op == "matrix_group_create":
        name = one(fields, "name")
        if not name.strip() or len(name) > 100 or not name.isprintable():
            raise FormError("Use a group name of up to 100 visible characters.")
        admin = account(one(fields, "admin"))
        members = [account(value) for value in dict.fromkeys(fields.get("member", [])) if value != admin]
        if len(members) > 19:
            raise FormError("A group can have at most 20 members.")
        return dict(request, name=name, admin=admin, members=members)
    request["group"] = one(fields, "group")
    if not MATRIX_ROOM.fullmatch(request["group"]):
        raise FormError("That is not a group Haven accepts.")
    if op == "matrix_group_members":
        if ("add" in fields) == ("remove" in fields):
            raise FormError("The form could not be read.")
        how = "add" if "add" in fields else "remove"
        return dict(request, **{how: account(one(fields, how))})
    typed = one(fields, "typed")
    if not typed or len(typed) > 255:
        raise FormError("Type the name to delete the group.")
    return dict(request, confirm=typed)


def build_matrix_admin(path, fields):
    """The agent request for one Server or Accounts form; or FormError. A password is never echoed."""
    op, allowed = FORMS[path]
    if set(fields) - allowed:
        raise FormError("The form has an unexpected field.")
    request = {"op": op}
    if op.startswith("matrix_group"):
        return _build_group(op, fields, request)
    if op == "matrix_restart":
        if fields.get("restart") != ["yes"]:
            raise FormError("Tick the box to agree to the restart. Nothing was changed.")
        return request
    account = request["account"] = one(fields, "account")
    if not MATRIX_ACCOUNT.fullmatch(account):
        raise FormError("Use a lowercase account name of up to 32 letters, digits, dots, hyphens and "
                        "underscores, starting with a letter.")
    if "display_name" in fields or op == "matrix_account_create":
        name = one(fields, "display_name")
        if not name.strip() or len(name) > 100 or not name.isprintable():
            raise FormError("Use a display name of up to 100 visible characters.")
        request["display_name"] = name
    if "password" in allowed:
        typed = one(fields, "password")
        if typed != one(fields, "again"):
            raise FormError("The two entries do not match. Nothing was changed.")
        if typed and (not 16 <= len(typed) <= 128 or not typed.isprintable()):
            raise FormError("Use a password of 16 to 128 characters, or leave both fields empty.")
        if typed:
            request["password"] = typed
    if op == "matrix_account_update":
        if "enabled" in fields:
            request["enabled"] = one(fields, "enabled") == "yes"
        if "owner" in fields:
            request["owner"] = True
        if len(request) != 3:
            raise FormError("The form could not be read.")
    elif op == "matrix_device_remove":
        if "all" in fields:
            request["all"] = True
        else:
            request["device"] = one(fields, "device")
    elif op == "matrix_account_remove":
        if one(fields, "typed") != account:
            raise FormError("The name you typed does not match. Type the account name exactly to remove it.")
        request["confirm"] = account
    return request


def build_user_request(path, fields):
    """The agent request for one Users form; or FormError."""
    op, allowed = FORMS[path]
    if set(fields) - allowed:
        raise FormError("The form has an unexpected field.")
    request = {"op": op}
    if op == "matrix_link_answer":
        if one(fields, "accept") not in ("yes", "no"):
            raise FormError("Choose Accept or Decline.")
        request.update(accept=one(fields, "accept") == "yes", account=one(fields, "account"))
        if not MATRIX_ACCOUNT.fullmatch(request["account"]):
            raise FormError("That is not a Matrix account.")
    elif op == "user_invite":
        request.update(person=one(fields, "person"), role=one(fields, "role"))
        if not PERSON_NAME.fullmatch(request["person"]) or PERSON_RESERVED.fullmatch(request["person"]):
            raise FormError("A name is lowercase letters, digits, - or _, starts with a letter, and is not "
                            "a built-in one.")
        if "matrix" in fields:
            request["matrix"] = one(fields, "matrix") == "yes"
    else:
        request["user"] = one(fields, "user")
        if not USER_ID.fullmatch(request["user"]):
            raise FormError("The form could not be read.")
    if "role" in allowed:
        request["role"] = one(fields, "role")
        if request["role"] not in ("admin", "user"):
            raise FormError("Choose Admin or Standard user.")
    if op == "user_remove":
        if one(fields, "typed") != one(fields, "person"):
            raise FormError("The name you typed does not match. Type it exactly to remove them.")
        request["typed"] = one(fields, "typed")
    if op == "user_link_matrix":
        request["account"] = one(fields, "account")
        if not MATRIX_ACCOUNT.fullmatch(request["account"]):
            raise FormError("Choose a Matrix account.")
    if op == "set_persona_limit":
        value = one(fields, "max_personas")
        if not re.fullmatch(r"1?[0-9]|20", value):
            raise FormError("Use a number from 0 to 20.")
        request["max_personas"] = int(value)
    return request


def users_view(result):
    """The agent's answer to `users`, each field checked again; or None."""
    if not isinstance(result, dict) or result.get("state") not in ("ok", "unavailable"):
        return None
    people = []
    for row in result.get("people") or []:
        if not isinstance(row, dict) or not USER_ID.fullmatch(str(row.get("user"))):
            continue
        account = row.get("matrix")
        people.append({
            "user": row["user"], "name": matrix_text(row.get("name")) or "unnamed",
            "role": row.get("role") if row.get("role") in ROLES else "none",
            "disabled": row.get("disabled") is not False, "ready": row.get("ready") is True,
            "owner_of_haven": row.get("owner_of_haven") is True,
            "owns": row["owns"] if type(row.get("owns")) is int else None,
            "limit": row["limit"] if type(row.get("limit")) is int else None,
            "matrix": account if isinstance(account, str) and MATRIX_ACCOUNT.fullmatch(account) else None,
            "proposed": row["proposed"] if isinstance(row.get("proposed"), str)
            and MATRIX_ACCOUNT.fullmatch(row["proposed"]) else None,
            "locked": row["locked"] if isinstance(row.get("locked"), bool) else None,
            "locked_by_haven": row.get("locked_by_haven") is True,
            "removing": row.get("removing") is True})
    matrix = result.get("matrix") if isinstance(result.get("matrix"), dict) else {}
    accounts = [name for name in matrix.get("accounts") or []
                if isinstance(name, str) and MATRIX_ACCOUNT.fullmatch(name)]
    return {"state": result["state"], "message": matrix_text(result.get("message")), "people": people,
            "truncated": result.get("truncated") is True, "assigned": result.get("assigned") is True,
            "matrix": matrix.get("on") is True, "matrix_off": matrix.get("state") == "matrix_off",
            "accounts": accounts}


def _person_card(person, view):
    name, user = person["name"], person["user"]

    def action(do, label, extra="", **more):
        return (f'<a class="button{extra}" href="{e(query_link("/users/confirm", do=do, user=user, **more))}">'
                f'{label}</a>')

    def small(do, body, button):
        return ('<form method="get" action="/users/confirm">'
                f'{hidden("do", do)}{hidden("user", user)}{body}<button type="submit">{button}</button></form>')

    if person["removing"]:      # nothing else may be done with them until it is finished
        return (f'<div class="card"><h3 class="wrap"><bdi>{e(name)}</bdi> {badge("Removal not finished", "warn")}</h3>'
                "<p>They cannot sign in. Not everything was confirmed removed from Matrix.</p>"
                f'<p>{action("remove", "Finish removal", " danger")}</p></div>')
    state = (badge("disabled", "bad") if person["disabled"] else
             badge("enabled", "ok") if person["ready"] else badge("no sign-in set up yet", "warn"))
    facts = [("Personas", "unknown" if person["owns"] is None else str(person["owns"]))]
    if person["role"] == "user" and person["limit"] is not None:
        facts.append(("Persona limit", str(person["limit"])))
    facts.append(("Matrix account", e(person["matrix"]) if person["matrix"] else
                  "marked under Matrix, Accounts" if person["owner_of_haven"] else "none linked"))
    actions = [action("reset", "Reset sign-in")]
    if not person["owner_of_haven"]:
        if person["role"] != "admin":
            actions.append(action("role", "Make admin", role="admin"))
        if person["role"] != "user":
            actions.append(action("role", "Make standard user", role="user"))
        actions.append(action("enable", "Enable") if person["disabled"] else action("disable", "Disable"))
        actions.append(action("remove", "Remove", " danger"))
    forms = []
    if person["disabled"] and person["matrix"] and person["locked"] is not True:
        words = ("Their Matrix account is <strong>not</strong> locked." if person["locked"] is False else
                 "Matrix cannot be asked whether their account is locked.")
        forms.append(f'<div class="callout warn"><p>{words}</p><p>{action("disable", "Lock it")}</p></div>')
    elif not person["disabled"] and person["locked"] and person["locked_by_haven"]:
        forms.append('<div class="callout warn"><p>Their Matrix account is still locked.</p>'
                     f'<p>{action("enable", "Unlock it")}</p></div>')
    if person["proposed"]:
        forms.append(f'<p class="hint">Waiting for them to accept the Matrix account {e(person["proposed"])}.</p>')
    if view["matrix"] and view["accounts"] and not person["owner_of_haven"]:
        options = "".join(f'<option value="{e(account)}">{e(account)}</option>' for account in view["accounts"])
        words = "Change" if person["matrix"] else "Link"
        forms.append(small("link", f'<label for="link-{user}">{words} their Matrix account</label>'
                           f'<select id="link-{user}" name="account" required>{options}</select> ', words))
    if person["role"] == "user" and person["limit"] is not None:
        forms.append(small("limit", f'<label for="limit-{user}">Personas they may have</label><input type="number" '
                           f'id="limit-{user}" name="max_personas" min="0" max="20" required '
                           f'value="{person["limit"]}"> ', "Set limit"))
    return (f'<div class="card"><h3 class="wrap"><bdi>{e(name)}</bdi> '
            f'{badge(ROLES[person["role"]], "muted")} {state}</h3>'
            + ('<p class="hint">Owner of Haven. They cannot be disabled, demoted or removed.</p>'
               if person["owner_of_haven"] else "")
            + '<dl class="facts">' + "".join(f"<dt>{label}</dt><dd>{value}</dd>" for label, value in facts)
            + f'</dl><div class="actions-row">{"".join(actions)}</div>{"".join(forms)}</div>')


def render_users(domain, view, error=None, nav=()):
    """GET /users. Every change goes through a confirmation page."""
    parts = [banner_html(error)]
    if view is not None and view["state"] != "ok":
        parts.append(f'<p class="banner" role="alert">{e(view["message"] or "Nothing can be changed now.")}</p>')
    elif view is not None:
        parts.append('<div class="callout"><p>Standard users cannot sign in to Haven yet. They can set up their '
                     'passkey or code now, with their setup link.</p></div>'
                     '<p><a href="/matrix-link">Check for a Matrix account change waiting for you</a></p>')
        offer = view["matrix"] and view["assigned"]
        box = ('<label class="check"><input type="checkbox" name="matrix" value="yes" checked> Also make their Matrix '
               'account</label>' if offer else
               '<p class="hint">No Matrix account is offered: ' + (
                   "personas have no owners yet." if not view["assigned"] else
                   "Matrix is turned off." if view["matrix_off"] else "Matrix is not answering.") + '</p>')
        parts.append(
            '<form method="get" action="/users/confirm" class="card"><h2>Invite a person</h2>'
            f'{hidden("do", "invite")}<label for="person">Name</label>'
            '<input id="person" name="person" required maxlength="32" pattern="[a-z][a-z0-9_\\-]{0,31}" '
            'autocomplete="off" autocapitalize="none" spellcheck="false">'
            '<label for="role">Role</label><select id="role" name="role"><option value="user">Standard user</option>'
            f'<option value="admin">Admin</option></select>{box}<p><button type="submit">Invite</button></p></form>')
        parts.append('<section aria-labelledby="people"><h2 id="people">People</h2>'
                     + "".join(_person_card(person, view) for person in view["people"]))
        if view["truncated"]:
            parts.append('<p class="hint">Not every person is listed.</p>')
        parts.append("</section>")
    return page(domain, "Haven admin: users", "".join(parts), heading="Users", active="users", personas=nav)


def removal_plan(result):
    """The agent's answer to `user_remove_plan`, each field checked again; or None."""
    if not isinstance(result, dict) or not isinstance(result.get("accounts"), list):
        return None
    taken = result.get("taken")
    if taken is not None and not (isinstance(taken, str) and MATRIX_ACCOUNT.fullmatch(taken)):
        return None
    accounts = []
    for row in result["accounts"]:
        row = row if isinstance(row, dict) else {}
        account, counts = row.get("account"), {key: row.get(key) for key in ("private", "shared", "files")}
        if not (isinstance(account, str) and MATRIX_ACCOUNT.fullmatch(account)
                and all(type(count) is int and count >= 0 for count in counts.values())):
            return None
        accounts.append(dict(counts, account=account))
    return {"accounts": accounts, "taken": taken}


def removal_text(plan):
    """What removing a person takes with it, and what stays (#687): only what was seen on the server."""
    kept = ("<p>Conversations with a persona are also kept by that persona itself. They go when the persona is "
            "deleted, and its backups expire later. Other people's devices may keep what they already "
            "received.</p>")
    accounts = plan["accounts"]
    if not accounts:
        return ("<p>No Matrix account is recorded as theirs, so nothing is removed on Matrix.</p>" + kept)
    erased = "".join(
        f'<p><strong>{e(row["account"])}</strong>{" (an earlier account of theirs)" if position else ""}</p><ul>'
        f'<li>uploaded files: <strong>{row["files"]}</strong></li>'
        f'<li>rooms that no other person is in, deleted: <strong>{row["private"]}</strong></li>'
        f'<li>rooms other people are in, which stay: <strong>{row["shared"]}</strong></li></ul>'
        for position, row in enumerate(accounts))
    one = len(accounts) == 1
    return (f'<p>Their Matrix {"account is" if one else "accounts are"} erased first: signed out everywhere, '
            "with password, devices, profile, picture and account data. In the rooms that stay, their messages, "
            "reactions, name and picture are removed from what the other people see. A room name or topic "
            "they set stays, now set by Haven.</p>" + erased +
            "<p>To do this, Haven's service account joins rooms other people are in for a moment and leaves "
            "again, so they may see it come and go. It has no encryption keys, so it cannot read a message "
            "sent in an encrypted room during that moment. In a room without encryption it could.</p>"
            "<p><strong>What stays in Matrix:</strong></p><ul>"
            "<li>The account name. It marks where their removed messages were, and nobody can take it again.</li>"
            "<li>Read receipts: how far in a room they had read, and when.</li>"
            "<li>In Matrix's own database only: the display name they used; that they were in those rooms; the "
            "room names and topics they set; and for up to 28 days the address and app they last used.</li>"
            "<li>Matrix's own database keeps the removed content for up to 7 days.</li>"
            "<li>In a shared room that has no administrator, their reactions, room names and invitations "
            "stay, and the name they used may still show there.</li></ul>" + kept)


def render_user_confirm(domain, do, person, fields, csrf, once, nav=(), plan=None):
    """One change, with the person's name. `person` is from the agent, except for an invite."""
    name = person["name"]
    send = hidden("csrf", csrf) + hidden("person", name) + (hidden("user", person["user"]) if do != "invite" else "")
    role, extra, body, danger = fields.get("role"), "", "", ""
    if do == "invite":
        title, button = f"Invite {name}?", "Invite"
        send += hidden("role", role) + hidden("once", once) + (hidden("matrix", "yes") if fields.get("matrix") else "")
        body = (f"<p>Role: <strong>{ROLES[role]}</strong>. You get a setup link, shown once and valid for 1 hour. "
                "Whoever has it becomes this person.</p>"
                + ("<p>Their Matrix account is made and linked too, and its password is shown once.</p>"
                   if fields.get("matrix") else "<p>No Matrix account is made.</p>"))
        if role == "admin":
            body += '<div class="callout warn"><p><strong>An admin</strong> manages every persona and person.</p></div>'
    elif do == "reset":
        title, button = f"Reset the sign-in of {name}?", "Make a new setup link"
        send += hidden("once", once)
        body = ('<div class="callout warn"><p><strong>Their passkeys, password and code are removed.</strong> '
                "They cannot sign in until they use the new setup link, shown once and valid for 1 hour. If it "
                "runs out, reset again.</p></div><p>Their sessions end at once and the apps of their personas "
                "restart. At their next sign-in they see that you did this. If this is your own name, you are "
                "signed out, and only the link lets you back in.</p>")
    elif do == "role":
        title, button = f"Make {name} {'an admin' if role == 'admin' else 'a standard user'}?", "Change role"
        send += hidden("role", role)
        body = ("<p>An admin manages every persona and person. Their sessions end at once.</p>" if role == "admin" else
                "<p>Their sessions end at once. Standard users cannot sign in to Haven yet.</p>")
    elif do == "disable":
        title, button, danger = f"Disable {name}?", "Disable", ' class="danger"'
        body = ("<p>They can no longer sign in, and their sessions end at once. The apps of their personas "
                "restart, which closes live connections into them. Their linked Matrix account is locked. "
                "Their data is kept.</p>")
    elif do == "enable":
        title, button = f"Enable {name}?", "Enable"
        body = "<p>They can sign in again. Their Matrix account is unlocked if Haven locked it.</p>"
    elif do == "remove":
        title, button, danger = f"Remove {name}?", "Remove permanently", ' class="danger"'
        body = ('<div class="callout warn"><p><strong>This is permanent.</strong> It removes their sign-in.</p>'
                "</div>" + removal_text(plan))
        extra = (f'<label for="typed">Type {e(name)} to confirm</label><input id="typed" name="typed" required '
                 'maxlength="64" autocomplete="off" autocapitalize="none" spellcheck="false">')
    elif do == "link":
        title, button = "Link this Matrix account?", "Link"
        send += hidden("account", fields["account"])
        then = (f"<p>They have {e(person['matrix'])} now. Nothing changes until {e(name)} accepts this one in "
                "their own sign-in.</p>" if person.get("matrix") else
                f"<p>Personas of {e(name)} will obey this Matrix account. Changing it later needs their "
                "acceptance.</p>")
        body = (f'<dl class="facts"><dt>Haven name</dt><dd><strong>{e(name)}</strong></dd><dt>Matrix account</dt>'
                f'<dd><strong>{e(fields["account"])}</strong></dd></dl>{then}')
    else:
        title, button = f"Change the persona limit of {name}?", "Set limit"
        send += hidden("max_personas", fields["max_personas"])
        body = f"<p>They may have at most <strong>{e(fields['max_personas'])}</strong> personas that are not archived.</p>"
    return page(domain, "Haven admin: confirm", (
        f'<h2 class="wrap">{e(title)}</h2>{body}<form method="post" action="/user-{do}" class="card">{send}{extra}'
        f'<p><button type="submit"{danger}>{button}</button></p></form><p><a href="/users">Cancel</a></p>'),
        heading="Users", active="users", personas=nav)


def render_matrix_link(domain, waiting, current, csrf, error=None, nav=()):
    """GET /matrix-link: a changed Matrix link waiting for the signed-in person."""
    if waiting:
        body = (f'<p>An admin wants to change your Matrix account.</p><dl class="facts"><dt>Now</dt><dd>'
                f'{e(current or "none")}</dd><dt>Proposed</dt><dd><strong>{e(waiting)}</strong></dd></dl>'
                "<p>If you accept, your personas obey the new account. Their Matrix pairing ends, so connect them "
                "again with a new code.</p>"
                f'<form method="post" action="/matrix-link-answer" class="card">{hidden("csrf", csrf)}'
                f'{hidden("account", waiting)}<p>'
                '<button type="submit" name="accept" value="yes">Accept</button> '
                '<button type="submit" name="accept" value="no">Decline</button></p></form>')
    else:
        body = '<p class="empty">No change is waiting for you.</p>'
    return page(domain, "Haven admin: Matrix account", banner_html(error) + body, heading="Your Matrix account",
                active="users", personas=nav)


def render_user_link(domain, name, link, matrix=None, nav=(), job=None):
    """The one page that holds a setup link and a new Matrix password: the answer to a POST, never cached."""
    def once_shown(ident, label, value):
        return (f'<h3>{label}</h3><p><code class="secret wrap" id="{ident}" data-secret>{e(value)}</code></p>'
                f'<p><button type="button" data-copy="{ident}" hidden>Copy</button></p>')

    parts = [f'<h2 class="wrap">Setup link for {e(name)}</h2>', once_shown("setup-link", "Setup link", link),
             '<p class="hint">Valid for 1 hour and shown only now. Send it to them privately.</p>']
    if matrix is not None:
        if matrix.get("password"):
            parts.append(once_shown("matrix-password", f"Password of the Matrix account {e(matrix['account'])}",
                                    matrix["password"]))
        words = ("Their Matrix account is made and linked." if matrix.get("made") and matrix.get("linked") else None)
        note = matrix_text(matrix.get("message"))[:MAX_SHOWN] if matrix.get("message") else words
        if note:
            tone = "ok" if matrix.get("linked") else "warn"
            parts.append(f'<div class="callout {tone}" role="status"><p>{e(note)}</p></div>')
    if job:
        parts.append(f'<p class="hint">The apps of their personas are restarting to close live connections. '
                     f'<a href="/job?id={job}">See the job</a> after you have copied the link.</p>')
    return page(domain, "Haven admin: setup link", (
        f'<div data-once="/users">{"".join(parts)}<p><a href="/users">Back to Users</a></p></div>'),
        heading="Users", active="users", personas=nav)


def build_request(path, fields, catalog, current=None):
    """The agent request for one form, every value validated; or FormError.

    current is the persona's app list from the agent, for the one-app forms.
    """
    if path in MATRIX_PATHS:
        return build_matrix_request(path, fields)
    op, allowed = FORMS[path]
    if set(fields) - allowed:
        raise FormError("The form has an unexpected field.")
    if "confirm" in allowed and one(fields, "confirm") != "yes":
        raise FormError("Tick the box beside Rotate now to confirm." if path == "/cloudflare-rotate" else
                        "Confirm the change on its confirmation page.")
    request = {"op": op}
    if op == "rotate_all_keys":
        if one(fields, "phrase") != ROTATE_ALL_PHRASE:
            raise FormError(f"Type {ROTATE_ALL_PHRASE} to confirm. Nothing was changed.")
        request["rotate_phrase"] = ROTATE_ALL_PHRASE
    if "persona" in allowed:
        request["persona"] = valid_persona(one(fields, "persona"))
    if "archive" in allowed:
        request["archive"] = valid_archive(one(fields, "archive"))
    if path in CREDENTIAL_PATHS:
        request["app"] = "files"
    if op == "github_token_set":
        typed = one(fields, "value")
        if typed != one(fields, "again"):
            raise FormError("The two entries do not match.")
        if not GITHUB_TOKEN.fullmatch(typed):
            raise FormError("That is not a fine-grained GitHub token. Classic tokens are refused.")
        preset = one(fields, "preset")
        if preset not in GITHUB_PRESETS:
            raise FormError("Choose the read or the code preset.")
        repos = [r for r in re.split(r"[\s,]+", one(fields, "repos")) if r]
        if not 0 < len(repos) <= 10 or not all(REPOSITORY.fullmatch(r) for r in repos):
            raise FormError("Name 1 to 10 repositories as owner/name.")
        request["preset"], request["repos"], request["value"] = preset, repos, typed
        if fields.get("take_over"):
            if one(fields, "take_over") != "yes":
                raise FormError("The form could not be read.")
            request["take_over"] = True
    elif "value" in allowed:
        # The pasted management key. Typed twice, shape-checked, never echoed, never in a URL.
        typed = one(fields, "value")
        if typed != one(fields, "again"):
            raise FormError("The two entries do not match.")
        name = one(fields, "secret")
        if name not in (MANAGEMENT_SECRET, RUNPOD_SECRET):
            raise FormError("Unknown secret.")
        pattern, label = (RUNPOD_KEY, "a RunPod") if name == RUNPOD_SECRET else (OPENROUTER_KEY, "an OpenRouter")
        if not pattern.fullmatch(typed):
            raise FormError(f"That is not {label} key.")
        request["secret"], request["value"] = name, typed
    if "key" in allowed:
        request["key"] = one(fields, "key")
        if request["key"] not in ("dns", "r2"):
            raise FormError("Choose the DNS or the R2 key.")
    if "target" in allowed and fields.get("target"):
        # #600: which app's key. Left out for Hermes.
        if one(fields, "target") != "canvas":
            raise FormError("The form could not be read.")
        request["target"] = "canvas"
    if "mode" in allowed:
        mode = one(fields, "mode")
        if mode not in ("rotate", "create"):
            raise FormError("Choose rotate or create.")
        request["mode"] = mode
        if fields.get("take_over"):
            if one(fields, "take_over") != "yes":
                raise FormError("The form could not be read.")
            request["take_over"] = True
    for name, (low, high, label) in POLICY_RANGES.items():
        if name in allowed and fields.get(name) and one(fields, name) != "":
            text = one(fields, name)
            if not re.fullmatch(r"[0-9]{1,3}", text) or not low <= int(text) <= high:
                raise FormError(f"{label}: use a whole number from {low} to {high}.")
            request[name] = int(text)
    if "auto" in allowed and fields.get("auto") and one(fields, "auto") != "":
        if one(fields, "auto") not in ("on", "off"):
            raise FormError("Automatic rotation must be on or off.")
        request["auto"] = one(fields, "auto") == "on"
    if path == "/secret-policy" and not set(request) - {"op", "persona", "target"}:
        raise FormError("Change at least one setting.")
    if "name" in allowed:
        name = one(fields, "name")
        if not REMINDER_NAME.fullmatch(name) or KEY_SHAPED.search(name):
            raise FormError("Use a lowercase name of up to 32 letters, digits and hyphens. A key is not a name.")
        request["name"] = name
    if "use" in allowed:
        use, date = one(fields, "use"), one(fields, "date")
        if not REMINDER_USE.fullmatch(use) or KEY_SHAPED.search(use):
            raise FormError("Describe where the key is used in plain words. A reminder never holds a key.")
        try:
            if not REMINDER_DATE.fullmatch(date):
                raise ValueError
            datetime.date.fromisoformat(date)
        except ValueError:
            raise FormError("Use a real date as YYYY-MM-DD.") from None
        request["use"], request["date"] = use, date
    if "password" in allowed:
        # Never echo what was typed.
        typed = one(fields, "password")
        if typed != one(fields, "again"):
            raise FormError("The two passwords do not match.")
        if not TYPED_PASSWORD.fullmatch(typed):
            raise FormError(f"Use {PASSWORD_RULE}.")
        request["password"] = typed
    if "hours" in allowed:
        hours = one(fields, "hours")
        if not re.fullmatch(r"[1-9]|1[0-9]|2[0-4]", hours):
            raise FormError("Choose a whole number of hours from 1 to 24.")
        request["hours"] = int(hours)
    if path == "/accept-move" and fields.get("restart"):
        if fields["restart"] != ["yes"]:
            raise FormError("The form has an unexpected field.")
        request["restart"] = True
    if "typed" in allowed:
        # Never echo what was typed.
        typed = one(fields, "typed")
        if path == "/encryption-enable":
            if typed != ENABLE_PHRASE:
                raise FormError("The phrase you typed does not match. Type it exactly to turn on encryption.")
            request["phrase"] = typed
        elif path == "/delete-archive":
            if typed != request["archive"]:
                raise FormError("The name you typed does not match. Type the archive's name exactly to delete it.")
            request["confirm_archive"] = request["archive"]
        else:
            if typed != request["persona"]:
                what = {"/encrypt": "encrypt it", "/remove-plaintext": "remove its plaintext copy",
                        "/delete": "delete it", "/accept-move": "move it"}.get(path, "archive it")
                raise FormError(f"The name you typed does not match. Type the persona's name exactly to {what}.")
            request["confirm"] = request["persona"]
    backups_flag(fields, request, allowed)
    if "app" in allowed:
        request["apps"] = changed_apps(path, one(fields, "app"), catalog, current or [])
    if "apps" in allowed:
        request["apps"] = valid_apps(fields.get("apps", []), catalog)
    capabilities = getattr(catalog, "capabilities", {})
    if "capabilities" in allowed and capabilities:
        chosen = fields.get("capabilities", [])
        if any(c not in capabilities for c in chosen) or len(set(chosen)) != len(chosen):
            raise FormError("Choose capabilities from the reviewed catalog.")
        # Unchecking Hermes clears the selection.
        request["capabilities"] = chosen if "hermes" in request["apps"] else []
    elif fields.get("capabilities"):
        raise FormError("Choose capabilities from the reviewed catalog.")
    if "internet" in allowed:
        request["internet"] = valid_internet(one(fields, "internet"))
    return request


# --------------------------------------------------------------------------
# Rendering. Every value from the agent, the request or the environment goes
# through e() before it reaches the page.
# --------------------------------------------------------------------------

def e(value):
    return html.escape("" if value is None else str(value), quote=True)


def url(domain, host, path="/"):
    """https://<host>.<domain><path>, or https://<domain><path> for the apex."""
    return f"https://{host}{domain}{path}"


def persona_url(domain, host):
    if not ROUTE_HOST.fullmatch(host or "") or "-" not in host:
        return None
    return url(domain, host + ".")


def state_summary(entry):
    if entry.get("error"):
        return "error", "bad"
    if not entry.get("enabled"):
        return "disabled", "muted"
    containers = entry.get("containers")
    if not isinstance(containers, dict):
        return "unknown", "warn"
    if not containers:
        return "not running", "bad"
    running = sum(1 for state in containers.values() if state == "running")
    tone = "ok" if running == len(containers) else "warn" if running else "bad"
    return f"{running}/{len(containers)} running", tone


def last_apply(entry):
    job = entry.get("last_apply")
    if not isinstance(job, dict):
        return "none since the agent started", "muted", None
    tone = {"succeeded": "ok", "running": "warn"}.get(job.get("state"), "bad")
    text = f"{job.get('op')} {job.get('state')}"
    if job.get("finished"):
        text += f" at {job['finished']}"
    job_id = job.get("id")
    return text, tone, (job_id if isinstance(job_id, str) and JOB_ID.fullmatch(job_id) else None)


def badge(text, tone):
    return f'<span class="badge {e(tone)}">{e(text)}</span>'


def dashboard_rows(personas):
    """The Personas table. Each valid row has a checkbox for the bulk form around it (#478)."""
    if not personas:
        return '<p class="empty">No personas are declared yet. <a href="/create">Create persona</a>.</p>'
    rows, selectable = [], 0
    for entry in personas:
        name = entry.get("persona")
        if entry.get("error"):
            rows.append(f'<tr><td class="select"></td><th scope="row">{e(name or "(invalid)")}</th>'
                        f'<td colspan="6">{badge("error", "bad")} {e(entry["error"])}</td></tr>')
            continue
        apps = ", ".join(entry.get("apps") or []) or "none"
        internet = network_of(entry)
        state, tone = state_summary(entry)
        apply_text, apply_tone, job_id = last_apply(entry)
        apply_cell = badge(apply_text, apply_tone)
        if job_id:
            apply_cell = f'<a href="/job?id={e(job_id)}">{apply_cell}</a>'
        valid = isinstance(name, str) and PERSONA_NAME.fullmatch(name) and name not in RESERVED_PERSONAS
        link = f'<a href="{e(persona_href(name))}">{e(name)}</a>' if name else e("(invalid)")
        box = ""
        if valid:
            selectable += 1
            box = (f'<input type="checkbox" name="persona" value="{e(name)}" '
                   f'aria-label="{e(f"Select {name}")}">')
        rows.append(
            f'<tr><td class="select">{box}</td><th scope="row">{link}</th><td data-label="Apps">{e(apps)}</td>'
            f'<td data-label="Network">{badge(NETWORKS[internet][1], "ok" if internet == "off" else "warn")}</td>'
            f'<td data-label="State">{badge(state, tone)}</td>'
            f'<td data-label="Backup">{badge(entry.get("backup", "unknown"), "ok" if entry.get("backup") == "covered" else "warn")}</td>'
            f'<td data-label="Last apply">{apply_cell}</td></tr>')
    # Shown only when script reveals it: select all is the one control that needs JavaScript.
    head = ('<th scope="col"><input type="checkbox" data-select-all hidden aria-label="Select all personas">'
            '<span class="sr">Select</span></th>')
    table = (f'<table class="personas"><thead><tr>{head}'
             '<th scope="col">Persona</th><th scope="col">Apps</th>'
             '<th scope="col">Network</th><th scope="col">State</th><th scope="col">Backup</th>'
             '<th scope="col">Last apply</th></tr></thead><tbody>' + "".join(rows) + "</tbody></table>")
    if not selectable:
        return table
    # A plain GET form to the confirmation page: it works with JavaScript off. Script only counts the
    # selection and enables the buttons.
    bar = ('<div class="bulkbar" role="group" aria-label="Actions for the selected personas">'
           '<span data-selected-count aria-live="polite">Select personas, then choose an action.</span>'
           '<button type="submit" name="action" value="disable">Disable</button>'
           '<button type="submit" name="action" value="archive">Archive</button>'
           '<button type="submit" name="action" value="delete">Delete</button></div>')
    return f'<form method="get" action="/bulk" data-bulk>{bar}{table}</form>'


def persona_names(personas):
    """Names of the personas the agent reported without an error."""
    return [p["persona"] for p in personas
            if isinstance(p.get("persona"), str) and PERSONA_NAME.fullmatch(p["persona"]) and not p.get("error")]


def persona_href(name):
    """The persona page for a name already validated by PERSONA_NAME."""
    return f"/persona?name={urllib.parse.quote(name)}"


def app_tiles(entry, domain):
    """Tiles for a persona's routed apps, and the set of apps they cover."""
    tiles = []
    routed = set()
    containers = entry.get("containers") if isinstance(entry.get("containers"), dict) else {}
    for route in entry.get("routes") or []:
        app, link = route.get("app"), persona_url(domain, route.get("host"))
        if not link or not APP_NAME.fullmatch(app or ""):
            continue
        routed.add(app)
        state = containers.get(app, "unknown")
        if closed(entry):
            tiles.append(f'<li class="tile"><strong>{e(app)}</strong><span class="meta">{e(route["host"])}.{e(domain)}'
                         '</span><span class="meta">only its owner can open it</span></li>')
            continue
        tiles.append(
            f'<li class="tile" data-probe="{e(link)}"><a href="{e(link)}" target="_blank" rel="noopener noreferrer">'
            f'<strong>{e(app)}</strong><span class="host">{e(route["host"])}.{e(domain)}</span></a>'
            f'<span class="meta">container {badge(state, "ok" if state == "running" else "warn")} '
            f'route <span class="probe badge muted">not checked</span></span></li>')
    return tiles, routed


def saved_capabilities(entry):
    return [c for c in entry.get("capabilities") or [] if isinstance(c, str) and CAPABILITY_ID.fullmatch(c)]


def capability_names(entry, catalog):
    """The labels of a persona's saved capabilities; an id the catalog no longer has is shown as is."""
    known = getattr(catalog, "capabilities", {})
    return [known[c]["label"] if c in known else c for c in saved_capabilities(entry)]


def matrix_card(entry):
    """The way to the Matrix form from a persona's page, only where there is Hermes."""
    if "hermes" not in (entry.get("apps") or []):
        return ""
    link = query_link("/matrix/connect", persona=entry["persona"])
    return ('<section class="card" aria-labelledby="p-matrix"><h2 id="p-matrix">Matrix chat</h2>'
            "<p>Chat with this persona's Hermes from a Matrix app. Nothing is connected until you ask.</p>"
            f'<p><a class="button" href="{e(link)}">Connect to Matrix</a></p></section>')


def utc(epoch):
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(epoch))


def opened_list(access):
    """Which admins opened the persona on the running grant. A record that cannot be read never says nobody."""
    if "opened" not in access:
        return ""      # an agent from before this, still running during a deploy
    found = access["opened"]
    if found == []:
        return "<p>No admin has opened it yet.</p>"
    rows = [f'<li><strong>{e(row.get("account"))}</strong> at {e(row.get("time"))}</li>'
            for row in found if isinstance(row, dict)] if isinstance(found, list) else []
    if not rows:
        return ('<p class="hint warn">Who opened it could not be read. On the host run: '
                "<code>sudo /opt/haven/scripts/kanidm.py events</code></p>")
    return f'<p>Opened by, latest time each:</p><ul class="notes">{"".join(rows)}</ul>'


def access_card(entry, csrf):
    """ADR-0016: the owner lets admins in, ends it and accepts a move. Anyone else is told who may do what.
    The agent decides each; without its word on who owns the persona there is nothing here."""
    access, name = entry.get("access"), entry.get("persona")
    if not csrf or not isinstance(access, dict) or not PERSONA_NAME.fullmatch(str(name)):
        return ""
    until = access.get("grant_until")
    until = utc(until) if type(until) is int and 0 < until < 2**33 else None
    head = '<section class="card" aria-labelledby="p-access"><h2 id="p-access">Who can open it</h2>'
    if access.get("yours") is not True:
        given = (f"<p>Its owner has given admins access until <strong>{e(until)}</strong>.</p>" if until else
                 "<p>To open them, ask its owner to give admins access from this page. A FileBrowser password is "
                 "closed to you until then.</p>")
        return (f"{head}<p><strong>Only the owner can open this persona's apps</strong>, and only the owner can "
                f"pair a phone with it. You can still manage it.</p>{given}</section>")
    fields = hidden("csrf", csrf) + hidden("persona", name)
    form = (f'<form method="post" action="/grant" class="panel">{fields}<label for="hours">Hours (1 to 24)</label>'
            '<input id="hours" name="hours" type="number" min="1" max="24" value="1" required>'
            '<button type="submit">Give admins access</button></form>')
    if until:
        form = (f"<p>{badge('access on', 'warn')} You gave admins access until <strong>{e(until)}</strong>.</p>"
                f'{opened_list(access)}<form method="post" action="/end-access" class="panel">{fields}'
                '<button type="submit">End access now</button></form>')
    move = ""
    if access.get("move_to"):
        restart = restart_box(name) if "hermes" in (entry.get("apps") or []) else ""
        move = (f'<div class="callout warn"><p><strong>An admin proposed moving {e(name)} to '
                f'{e(access["move_to"])}.</strong> Nothing changes unless you accept. If you accept, it belongs to '
                "them, with its chats and files. <strong>They will be able to read your past conversations with it, and "
                "what it remembers about you.</strong> <strong>This ends its Matrix pairing.</strong></p></div>"
                f'<form method="post" action="/accept-move" class="panel">{fields}'
                f'<label for="typed-move">Type {e(name)} to accept the move</label>'
                '<input id="typed-move" name="typed" required maxlength="26" autocomplete="off" autocapitalize="none" '
                f'spellcheck="false" pattern="{e(name)}">{restart}'
                f'<button type="submit" class="danger">Give {e(name)} to {e(access["move_to"])}</button></form>')
    return (f"{head}<p>You own this persona. Admins can manage it, but cannot open its apps without your "
            f"permission. It ends by itself and is never renewed.</p>{form}{move}</section>")


def persona_body(entry, domain, catalog=None, csrf=None):
    """One persona's app tiles, notes and change forms (the persona page body)."""
    tiles, routed = app_tiles(entry, domain)
    enabled = capability_names(entry, catalog)
    notes = [f'<li><strong>{e(app)}</strong>: no browser route. It runs in the background for this persona.</li>'
             for app in entry.get("apps") or [] if app not in routed]
    if "files" in (entry.get("apps") or []) and not closed(entry):
        notes.append("<li><strong>files</strong>: sign in as <code>admin</code>. Show or reset its password "
                     "below, after you confirm your own password. FileBrowser puts the password back to the "
                     "recorded one when it restarts, so changing it inside FileBrowser does not last.</li>")
    if enabled:
        notes.append(f"<li><strong>Hermes capabilities</strong>: {e(', '.join(enabled))}.</li>")
    if not entry.get("apps"):
        notes.append("<li>This persona is disabled: it has no apps.</li>")
    elif entry.get("identity") != "verified":
        notes.append(f'<li>Identity check: {e(entry.get("identity"))}. Routes are listed only for a verified identity.</li>')
    return (
            access_card(entry, csrf)
            + '<section class="card" aria-labelledby="p-apps"><h2 id="p-apps">Apps</h2>'
            + (f'<ul class="tiles">{"".join(tiles)}</ul>' if tiles else "")
            + (f'<ul class="notes">{"".join(notes)}</ul>' if notes else "")
            + '</section>'
            + matrix_card(entry)
            + edit_forms(entry, catalog, csrf))


def hidden(name, value):
    return f'<input type="hidden" name="{e(name)}" value="{e(value)}">'


def capability_picker(capabilities, selected):
    """The dropdown beside Hermes: a <details> with checkboxes grouped by subject. Works without JavaScript."""
    if not capabilities:
        return ""
    chosen = [c for c in selected if c in capabilities]
    groups = []
    for subject in sorted({c["subject"] for c in capabilities.values()}):
        boxes = "".join(
            f'<label class="check"><input type="checkbox" name="capabilities" value="{e(key)}"'
            f'{" checked" if key in chosen else ""}> {e(item["label"])} <span class="meta">{e(item["description"])}'
            f'{" Needs Internet." if item["network"] == "internet" else ""}</span></label>'
            for key, item in sorted(capabilities.items()) if item["subject"] == subject)
        groups.append(f"<fieldset><legend>{e(subject)}</legend>{boxes}</fieldset>")
    gone = [c for c in selected if c not in capabilities]
    dropped = (f'<p class="hint warn">No longer in the catalog, removed on apply: {e(", ".join(gone))}.</p>'
               if gone else "")
    summary = f"{len(chosen)} selected" if chosen else "none selected"
    return (f'<details class="capabilities"><summary data-capability-count>Capabilities: {e(summary)}</summary>'
            f'{"".join(groups)}<p class="hint">Only for Hermes; unchecking Hermes clears this selection. Changing it '
            "rebuilds and restarts that persona's Hermes. The first build with the Owl retirement planner downloads "
            f'several hundred MB.</p>{dropped}</details>')


def app_choices(catalog, checked, selected=()):
    items = []
    for app in sorted(catalog):
        mark = " checked" if app in checked else ""
        note = "browser route" if catalog[app] else "no browser route"
        model = " data-model-app" if app in MODEL_APPS else ""
        items.append(f'<label class="check"><input type="checkbox" name="apps" value="{e(app)}"{mark}{model}> '
                     f'{e(app)} <span class="meta">{e(note)}</span></label>')
        if app == "hermes":
            items.append(capability_picker(getattr(catalog, "capabilities", {}), selected))
    return "".join(items)


def query_link(path, **params):
    return f"{path}?{urllib.parse.urlencode(params)}"


def app_actions(name, apps, catalog, csrf):
    """Disable (through its confirmation page) or enable one app at a time."""
    items = []
    for app in apps:
        if APP_NAME.fullmatch(app):
            items.append(f'<li><strong>{e(app)}</strong> {badge("enabled", "ok")} '
                         f'<a class="button" href="{e(query_link("/app-disable", persona=name, app=app))}">'
                         f'Disable {e(app)}</a></li>')
    for app in sorted(set(catalog) - set(apps)):
        items.append(f'<li><form method="post" action="/app-enable">{hidden("csrf", csrf)}{hidden("persona", name)}'
                     f'{hidden("app", app)}<strong>{e(app)}</strong> {badge("off", "muted")} '
                     f'<button type="submit">Enable {e(app)}</button></form></li>')
    return (f'<div class="panel"><p><strong>Apps one at a time</strong></p><ul class="actions">{"".join(items)}</ul>'
            '<p class="hint">Disabling an app removes its container. Its data and the persona\'s '
            '<code>projects</code> files are kept, and enabling it again reuses them.</p></div>')


def danger_link(path, name, label):
    """A Danger zone action. It is a link to a confirmation page, marked by a warning glyph (CSS) and its label, not only by colour."""
    return (f'<a class="button danger" href="{e(query_link(path, persona=name))}">'
            f"{e(label)}</a>")


def enable_form(name, catalog, csrf, selected=()):
    """Re-enable a disabled persona with the apps the owner picks."""
    return (f'<div class="card"><h3>Re-enable {e(name)}</h3>'
            f'<form method="post" action="/enable" class="panel" data-need-app>{hidden("csrf", csrf)}'
            f'{hidden("persona", name)}<fieldset><legend>Apps to start</legend>{app_choices(catalog, (), selected)}</fieldset>'
            '<p class="hint">This persona is disabled. Its data, <code>projects</code> files, identity and '
            'network were kept, and its apps reuse them.</p>'
            '<button type="submit">Re-enable persona</button></form></div>'
            + danger_zone(
                archive_panel(name), name))


def archive_panel(name, running=False):
    """The persona page's entry to archive it. A running persona is disabled first, in the same job (#518)."""
    first = " Its apps are stopped first, in the same job." if running else ""
    return (f'<div class="panel"><p><strong>Archive {e(name)}</strong>: take it out of service and move its '
            f'data into the archive directory.{first} No persona data is deleted.</p>'
            f'{danger_link("/archive", name, "Archive persona")}</div>')


def delete_panel(name):
    """The persona page's entry to delete it, beside Archive (#410). The page it opens asks for the name."""
    return (f'<div class="panel"><p><strong>Delete {e(name)}</strong>: remove its data permanently. An enabled '
            'persona is disabled first. This cannot be undone from the Pi.'
            + (" The next page offers to remove it from backups too." if is_admin() else "") + '</p>'
            f'{danger_link("/delete", name, "Delete persona")}</div>')


def danger_zone(actions, name):
    """The persona page's separate Danger zone card. Further destructive actions get a slot here."""
    return ('<section class="card danger-zone" aria-labelledby="p-danger"><h2 id="p-danger">Danger zone</h2>'
            f'{actions}{delete_panel(name)}</section>')


def password_link(name):
    return (f'<a class="button" href="{e(query_link("/credential-set", persona=name))}">'
            'Set FileBrowser password</a>')


def render_credential_set(domain, persona, csrf, nav=()):
    """The form where the owner types FileBrowser's admin password. Nothing here holds a value."""
    body = (f'<form method="post" action="/credential-set" class="panel" autocomplete="off">'
            f'{hidden("csrf", csrf)}{hidden("persona", persona)}'
            '<label for="pw">New password for <code>admin</code></label>'
            '<input id="pw" name="password" type="password" required minlength="24" maxlength="64" '
            'pattern="[A-Za-z0-9_\\-]{24,64}" autocomplete="new-password" autocapitalize="none" spellcheck="false">'
            '<label for="pw2">Type it again</label>'
            '<input id="pw2" name="again" type="password" required minlength="24" maxlength="64" '
            'autocomplete="new-password" autocapitalize="none" spellcheck="false">'
            f'<p class="hint">{e(PASSWORD_RULE)}, so 24 or more. A passphrase of words joined by hyphens works. '
            'It is sent to FileBrowser and kept in a root-only file, so you can reveal it here later. '
            'This page never shows it.</p>'
            '<button type="submit">Set password</button></form>')
    return page(domain, "Haven admin: set FileBrowser password",
                f'<h2>{e(persona)}: set the FileBrowser admin password</h2>' + body +
                f'<p><a href="{e(persona_href(persona))}">Cancel</a></p>',
                heading="FileBrowser password", active="persona", personas=nav, selected=persona)


def credential_forms(name, csrf):
    """Reveal and reset FileBrowser's admin password; no password re-entry (#492)."""
    fields = hidden("csrf", csrf) + hidden("persona", name)
    return ('<div class="panel"><p><strong>FileBrowser admin password</strong></p>'
            f'<form method="post" action="/credential-reveal">{fields}'
            '<button type="submit">Reveal password</button></form>'
            f'<form method="post" action="/credential-reset">{fields}'
            '<button type="submit">Reset password</button></form>'
            f'<p>{password_link(name)}</p>'
            '<p class="hint">Reset sets a new random '
            'password at once and the old one stops working. The password is shown once on the next page '
            'and is not kept by this console.</p></div>')


def render_credential(domain, persona, password, reset, config_ok, nav=()):
    """The one page that holds the password. It is the response to a POST and is never cached."""
    note = ("" if config_ok else '<p class="banner" role="alert">The password was changed, but the saved '
            "FileBrowser config was not refreshed. The next apply or deployment refreshes it. Until then a "
            "restart of FileBrowser may bring the old password back.</p>")
    return page(domain, "Haven admin: FileBrowser password", (
        f'{note}<h2>{e(persona)}: FileBrowser admin password</h2>'
        f'<p>{"New password. The old one no longer works." if reset else "Current password."} '
        'Username: <code>admin</code>.</p>'
        f'<p><code class="secret" data-secret>{e(password)}</code></p>'
        '<p class="hint">Shown once. Copy it now; leaving this page removes it, and showing it again means '
        'asking for it again. After you sign in, change it in FileBrowser if you want your own; '
        'it returns to this one when FileBrowser restarts.</p>'
        f'<p><a href="{e(persona_href(persona))}">Back to {e(persona)}</a></p>'),
        heading="FileBrowser password", active="persona", personas=nav, selected=persona)


def net_radios(current):
    """The four radio buttons, one checked. A persona has exactly one network setting."""
    radios = "".join(
        f'<label class="check"><input type="radio" name="internet" value="{word}"'
        f'{" checked" if word == current else ""}> {label}</label>'
        for word, (_, label) in NETWORKS.items() if is_admin() or word in ("on", "off"))
    if not is_admin() and current not in ("on", "off"):
        radios += f'<p class="hint">An admin set "{NETWORKS[current][1]}". Only an admin can set it again.</p>'
    return radios


def edit_forms(entry, catalog, csrf):
    """Change one persona: its apps, internet setting, or enabled state."""
    name = entry.get("persona")
    if not csrf or not isinstance(name, str) or not PERSONA_NAME.fullmatch(name):
        return ""
    if not catalog:
        return '<p class="empty">The reviewed app catalog is not available, so changes are off.</p>'
    if not entry.get("apps"):
        return enable_form(name, catalog, csrf, saved_capabilities(entry))
    apps = [app for app in entry.get("apps") or [] if isinstance(app, str)]
    unknown = [app for app in apps if app not in catalog]
    internet = network_of(entry)
    warn = internet_note(apps)
    dropped = (f'<p class="hint">Not in the reviewed catalog, removed on apply: {e(", ".join(unknown))}.</p>'
               if unknown else "")
    selected = saved_capabilities(entry)
    known = getattr(catalog, "capabilities", {})
    if internet != "on" and any(known.get(c, {}).get("network") == "internet" for c in selected):
        dropped += '<p class="hint warn">A selected capability needs Internet, which this persona does not have.</p>'
    return (f'<div class="card"><h3>Change {e(name)}</h3>'
            f'<form method="post" action="/apps" class="panel" data-need-app>{hidden("csrf", csrf)}'
            f'{hidden("persona", name)}<fieldset><legend>Apps</legend>{app_choices(catalog, apps, selected)}</fieldset>'
            f'{dropped}<p class="hint">Persona data is never deleted.</p>'
            '<button type="submit">Apply apps</button></form>'
            f'<form method="post" action="/internet" class="panel">{hidden("csrf", csrf)}{hidden("persona", name)}'
            f'<fieldset><legend>Network</legend>{net_radios(internet)}</fieldset>'
            f'<p>Network is {badge(NETWORKS[internet][1], "ok" if internet == "off" else "warn")}. '
            f'Same-persona traffic and its browser routes work in every setting.</p>{warn}'
            '<button type="submit">Change network</button></form>'
            + app_actions(name, apps, catalog, csrf)
            + (credential_forms(name, csrf) if "files" in apps and not closed(entry) else "")
            + '</div>'
            + danger_zone(
                f'<div class="panel"><p><strong>Disable {e(name)}</strong>: stop all its apps. Its data is kept.</p>'
                f'{danger_link("/disable", name, "Disable persona")}</div>' + archive_panel(name, True), name))


def backup_option():
    return BACKUP_OPTION if is_admin() else '<p class="hint">Only an admin can remove it from the backups.</p>'


def render_confirm(domain, path, persona, app, csrf, nav=(), enabled=False):
    """The confirmation step for a disable or archive action, worded to say data is kept."""
    if path == "/archive":
        fields = hidden("csrf", csrf) + hidden("persona", persona) + hidden("confirm", "yes")
        back = persona_href(persona)
        return page(domain, "Haven admin: confirm", (
            f'<h2>{e(f"Archive {persona}?")}</h2><div class="callout warn">'
            + ("<p><strong>This persona is running.</strong> Its apps are stopped first, in the same job, and "
               "nothing is deleted. If that fails, it is not archived and stays as it is.</p>" if enabled else "")
            + MATRIX_ON_ARCHIVE + "<p>The persona's stopped containers, browser route, network and firewall rules are removed, and "
            "its Unix user and group too when they are exactly what provisioning created. Its data directory "
            "and declaration move into a new root-only directory, <code>persona-archive/"
            f"{e(persona)}-&lt;UTC time&gt;/</code> in the Haven data directory. The persona disappears from "
            "this console.</p>"
            "<p><strong>No persona data is deleted.</strong> You can bring it back from <strong>Archived personas</strong>.</p>"
            "<p><strong>Backups still hold this persona's data</strong> until their retention expires, about "
            "six months. Removing it from backups is also an owner step on the host. See "
            f'<a href="{e(ARCHIVE_GUIDE)}" target="_blank" rel="noopener noreferrer">Archive or restore a '
            "persona</a> in the persona guide.</p></div>"
            +
            f'<form method="post" action="/archive" class="card">{fields}'
            '<label for="typed">Type the persona name to confirm</label>'
            '<input id="typed" name="typed" required maxlength="26" autocomplete="off" autocapitalize="none" '
            f'spellcheck="false" pattern="{e(persona)}">'
            f'<p><button type="submit" class="danger">Archive {e(persona)}</button> <a href="{e(back)}">Cancel</a></p></form>'),
            heading="Confirm", active="persona", personas=nav, selected=persona)
    if path == "/disable":
        title = f"Disable {persona}?"
        text = ("All of this persona's apps stop and their containers are removed. Its data, including the "
                "files in <code>projects</code>, its identity and its network are kept. You can re-enable "
                "it from this console.")
        button = "Disable persona"
    else:
        title = f"Disable {app} for {persona}?"
        text = (f"The {e(app)} container is removed and its browser route goes away. Its data directory and the "
                "persona's <code>projects</code> files are kept, and enabling the app again reuses them.")
        button = f"Disable {app}"
    fields = hidden("csrf", csrf) + hidden("persona", persona) + (hidden("app", app) if app else "")
    back = persona_href(persona)
    return page(domain, "Haven admin: confirm", f'<h2>{e(title)}</h2><div class="callout warn"><p>{text}</p>'
                f'<p><strong>Nothing is deleted.</strong></p></div>'
                f'<form method="post" action="{e(path)}" class="card">{fields}{hidden("confirm", "yes")}'
                f'<button type="submit">{e(button)}</button> <a href="{e(back)}">Cancel</a></form>',
                heading="Confirm", active="persona", personas=nav, selected=persona)


def render_delete_confirm(domain, persona, enabled, csrf, nav=(), state=None):
    """GET /delete: confirm deleting one persona (enabled or disabled). Nothing changes until the POST."""
    fields = hidden("csrf", csrf) + hidden("persona", persona) + hidden("confirm", "yes")
    first = ("<p><strong>This persona is running.</strong> Its apps are stopped first, in the same job. If that "
             "fails, nothing is deleted.</p>" if enabled else "")
    return page(domain, "Haven admin: confirm", (
        f'<h2>{e(f"Delete {persona} permanently?")}</h2><div class="callout bad">{first}'
        "<p>Its containers, browser route, network, firewall rules and Unix user are removed, and its data "
        "directory and declaration are deleted. It disappears from this console and cannot be rehydrated.</p>"
        f"{DELETE_EFFECT.get(state, DELETE_EFFECT[None])}"
        f"{MATRIX_ON_DELETE}{DELETE_CAVEATS}</div>"
        f'<form method="post" action="/delete" class="card">{fields}'
        '<label for="typed">Type the persona name to confirm</label>'
        '<input id="typed" name="typed" required maxlength="26" autocomplete="off" autocapitalize="none" '
        f'spellcheck="false" pattern="{e(persona)}">{backup_option()}'
        f'<p><button type="submit" class="danger">Delete {e(persona)}</button> <a href="{e(persona_href(persona))}">Cancel</a></p></form>'),
        heading="Confirm", active="persona", personas=nav, selected=persona)


def render_delete_archive_confirm(domain, archive, encrypted, csrf, nav=()):
    """GET /delete-archive: confirm deleting one archive. Nothing changes until the POST."""
    fields = hidden("csrf", csrf) + hidden("archive", archive) + hidden("confirm", "yes")
    kind = DELETE_EFFECT["encrypted" if encrypted else "unencrypted"]
    return page(domain, "Haven admin: confirm", (
        f'<h2>{e(f"Delete the archive {archive} permanently?")}</h2><div class="callout bad">'
        f"<p>The archive's data, declaration and summary are deleted. It cannot be rehydrated afterwards.</p>{kind}"
        f"{MATRIX_ON_DELETE}{DELETE_CAVEATS}</div>"
        f'<form method="post" action="/delete-archive" class="card">{fields}'
        '<label for="typed">Type the archive name to confirm</label>'
        f'<input id="typed" name="typed" required maxlength="40" autocomplete="off" autocapitalize="none" '
        f'spellcheck="false" pattern="{e(archive)}">{backup_option()}'
        f'<p><button type="submit" class="danger">Delete {e(archive)}</button> <a href="/archives">Cancel</a></p></form>'),
        heading="Confirm", active="archives", personas=nav)


def create_form(personas, catalog, csrf, preselect=None):
    if not csrf:
        return ""
    if not catalog:
        return '<p class="empty">The reviewed app catalog is not available, so a persona cannot be created now.</p>'
    taken = " ".join(p["persona"] for p in personas
                     if isinstance(p.get("persona"), str) and PERSONA_NAME.fullmatch(p["persona"]))
    # With a model app preselected the server picks internet on and shows the warning,
    # so this works without JavaScript. console.js does the same when a box is ticked.
    if preselect in catalog:
        chosen = (preselect,)
    elif preselect in STARTERS and all(app in catalog for app in STARTERS[preselect]):
        chosen = STARTERS[preselect]
    else:
        chosen = ()
    known = getattr(catalog, "capabilities", {})
    preselected = [key for key, item in sorted(known.items())
                   if chosen and item["subject"] == STARTER_SUBJECTS.get(preselect)]
    model_on = any(app in MODEL_APPS for app in chosen)
    model_apps = [app for app in MODEL_APPS if app in catalog]
    start = ""
    if "hermes" in catalog:
        start += ('<p class="hint"><a href="/create?with=hermes">Start with Hermes</a> '
                  '(internet defaults to on).</p>')
    if all(app in catalog for app in STARTERS["developer"]):
        start += ('<p class="hint"><a href="/create?with=developer">Start as a developer</a> '
                  '(Canvas and files; internet defaults to on).</p>')
    if (all(app in catalog for app in STARTERS["finance"])
            and any(item["subject"] == STARTER_SUBJECTS["finance"] for item in known.values())):
        start += ('<p class="hint"><a href="/create?with=finance">Start as a finance planner</a> '
                  '(Hermes, files and both Finance capabilities; internet defaults to on).</p>')
    rule = "1 to 26 lowercase letters, digits or hyphens, starting with a letter."
    return (f'<form method="post" action="/create" class="card" data-create data-need-app '
            f'data-reserved="{e(" ".join(RESERVED_PERSONAS))}" data-taken="{e(taken)}">{hidden("csrf", csrf)}'
            '<label for="new-persona">Name</label>'
            '<input id="new-persona" name="persona" required maxlength="26" pattern="[a-z][a-z0-9\\-]{0,25}" '
            'autocomplete="off" autocapitalize="none" spellcheck="false" aria-describedby="new-persona-hint">'
            f'<p id="new-persona-hint" class="hint" aria-live="polite" data-rule="{e(rule)}">{e(rule)}</p>'
            f'<fieldset><legend>Apps</legend>{app_choices(catalog, chosen, preselected)}</fieldset>{start}'
            '<fieldset><legend>Network</legend>'
            + net_radios("on" if model_on else "off")
            + (internet_note(chosen) if model_on else internet_note(model_apps, hidden=True))
            + (f'<noscript><p class="hint warn">If you pick {html.escape(" or ".join(MODEL_APPS[a] for a in model_apps))}: '
               f'{html.escape(internet_text(model_apps))}</p></noscript>' if model_apps else "")
            + '</fieldset>'
            '<button type="submit">Create persona</button></form>')


# Inline SVG icons, defined once (#438). Each is the inner markup of a 24x24
# stroke icon; ICONS values are trusted constants and never carry user input.
ICONS = {
    "dashboard": '<rect x="3" y="3" width="7" height="9"/><rect x="14" y="3" width="7" height="5"/>'
                 '<rect x="14" y="12" width="7" height="9"/><rect x="3" y="16" width="7" height="5"/>',
    "personas": '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c0-3.6 2.9-6 6.5-6s6.5 2.4 6.5 6"/>'
                '<path d="M16 4.6a3.5 3.5 0 0 1 0 6.8M18 14.4c2 .8 3.5 2.6 3.5 5.6"/>',
    "persona": '<circle cx="12" cy="8" r="4"/><path d="M4.5 21c0-4 3.4-6.5 7.5-6.5s7.5 2.5 7.5 6.5"/>',
    "create": '<circle cx="12" cy="12" r="9"/><path d="M12 8v8M8 12h8"/>',
    "shared": '<circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/>'
              '<path d="m8.2 10.8 7.6-3.6M8.2 13.2l7.6 3.6"/>',
    "health": '<path d="M3 12h4l2.5-6 4 12 2.5-6H21"/>',
    "menu": '<path d="M4 6h16M4 12h16M4 18h16"/>',
    "close": '<path d="M6 6l12 12M18 6 6 18"/>',
    "chevron": '<path d="m9 6 6 6-6 6"/>',
    "globe": '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18"/>',
    "archive": '<rect x="3" y="4" width="18" height="4"/><path d="M5 8v11h14V8M10 12h4"/>',
    "check": '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
    "x": '<circle cx="12" cy="12" r="9"/><path d="m9 9 6 6M15 9l-6 6"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "dot": '<circle cx="12" cy="12" r="3"/>',
    "alert": '<path d="M12 3 2.5 20h19z"/><path d="M12 10v4M12 17v.5"/>',
    "trash": '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v6M14 11v6"/>',
    "lock": '<rect x="5" y="11" width="14" height="9" rx="1"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
    "key": '<circle cx="8" cy="15" r="4"/><path d="m11 12 9-9M16 7l3 3M14 9l2 2"/>',
    "chat": '<path d="M4 5h16v11H9l-5 4z"/>',
}


def icon(name):
    return ('<svg class="icon" viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" focusable="false">'
            f'{ICONS[name]}</svg>')


def sidebar(personas, active, selected):
    """The dark sidebar. Persona names come only from the agent's list, validated and escaped."""
    def item(key, href, label, icon_name, extra=""):
        current = ' aria-current="page"' if key == active else ""
        return f'<li><a class="nav-link{extra}" href="{href}"{current}>{icon(icon_name)}<span>{e(label)}</span></a></li>'

    def sub(name):
        chosen = name == selected
        current = ' aria-current="true"' if chosen and active == "persona" else ""
        return (f'<li><a class="nav-link sub{" is-selected" if chosen else ""}" '
                f'href="{e(persona_href(name))}"{current}>{icon("persona")}<span>{e(name)}</span></a></li>')

    subs = "".join(sub(name) for name in personas)
    return (
        '<nav id="nav" class="sidebar" aria-label="Console">'
        f'<div class="side-head"><a class="brand" href="/"><span>Haven</span></a>'
        f'<a class="nav-close" href="#content" data-nav-close>{icon("close")}<span class="sr">Close menu</span></a></div>'
        '<ul class="nav-list">'
        + (item("status", "/status", "Status", "dashboard") if is_admin() else "")
        + item("personas", "/personas", "Personas", "personas")
        + (f'<li><ul class="nav-sub" aria-label="Personas">{subs}</ul></li>' if subs else "")
        + item("create", "/create", "Create persona", "create")
        + item("archives", "/archives", "Archived personas", "archive")
        + (item("encryption", "/encryption", "Encryption", "lock")
           + item("secrets", "/secrets", "Secrets", "key") if is_admin() else "")
        + item("matrix", "/matrix", "Matrix", "chat")
        + (item("users", "/users", "Users", "persona") if is_admin() else "")
        + item("hub", "/hub", "Hub", "shared")
        + (item("system", "/system", "System health", "health") if is_admin() else "")
        + item("signout", "/auth/admin-signout", "Sign out", "lock")   # auth service (#683)
        + "</ul></nav>")


def page(domain, title, body, refresh=False, heading=None, active="personas", personas=(), selected=None):
    # The meta referrer policy overrides Caddy's no-referrer header for this
    # page only, so the browser sends the real Origin on the console's own
    # POSTs (no-referrer makes it "null"). Cross-origin links still send none.
    # `active` is the sidebar item shown as the current page: status, personas, system
    # persona (the persona named by `selected`), create, archives, encryption or system.
    heading = heading or "Personas"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="same-origin">
{f'<meta http-equiv="refresh" content="{e(2 if refresh is True else refresh)}">' if refresh else ""}
<title>{e(title)}</title>
<link rel="icon" type="image/svg+xml" href="/static/logo.svg">
<link rel="stylesheet" href="/static/console.css">
<script src="/static/console.js" defer></script>
</head>
<body>
<a class="skip" href="#content">Skip to content</a>
<div class="shell">
{sidebar(personas, active, selected)}
<div class="main-col">
<header class="topbar"><a class="menu-link" href="#nav" data-nav-toggle aria-controls="nav">{icon("menu")}<span>Menu</span></a>
<span class="topbar-title">{e(heading)}</span><span class="host">{icon("globe")}admin.{e(domain)}</span></header>
<main id="content" tabindex="-1">
<div class="page-header"><h1>{e(heading)}</h1></div>
{body}
</main>
</div>
</div>
</body>
</html>
"""


def human_size(count):
    size = float(count)
    for unit in ("bytes", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{int(size)} bytes" if unit == "bytes" else f"{size:.1f} {unit}"
        size /= 1024


def archive_entries(result):
    """The archives the agent reported, each field checked again; anything else is dropped."""
    out = []
    for item in (result or {}).get("archives", []) if isinstance(result, dict) else []:
        if not isinstance(item, dict):
            continue
        name, persona, when, size = (item.get(k) for k in ("archive", "persona", "archived", "size"))
        match = ARCHIVE_NAME.fullmatch(name) if isinstance(name, str) else None
        if not match or match.group(1) != persona or persona in RESERVED_PERSONAS or type(size) is not int \
                or not isinstance(when, str) or not re.fullmatch(r"[0-9T:Z-]{20}", when):
            continue
        out.append({"archive": name, "persona": persona, "archived": when.replace("T", " ").rstrip("Z") + " UTC",
                    "size": size, "encrypted": item.get("encrypted") is True})
    return out


def render_archives(domain, archives, in_use, csrf, error=None, nav=()):
    """The Archived personas page: one row per archive, Rehydrate and Delete permanently."""
    banner = f'<p class="banner" role="alert">{e(error)}</p>' if error else ""
    if not archives:
        body = ('<p class="empty">No archived personas. Archive a disabled persona from its page and it '
                'appears here, ready to rehydrate.</p>')
    else:
        rows = []
        for item in archives:
            name = item["archive"]
            taken = item["persona"] in in_use
            if taken:
                rehydrate = (f'<button type="button" disabled aria-describedby="why-{e(name)}">Rehydrate</button>'
                             f'<span class="hint" id="why-{e(name)}">A persona named {e(item["persona"])} '
                             "already exists.</span>")
            else:
                rehydrate = f'<a class="button" href="/restore?archive={e(urllib.parse.quote(name))}">Rehydrate</a>'
            box = (f'<input type="checkbox" name="archive" value="{e(name)}" '
                   f'aria-label="{e(f"Select {name}")}">')
            rows.append(
                f'<tr><td class="select">{box}</td><th scope="row">{e(item["persona"])}</th><td data-label="Archived">{e(item["archived"])}</td>'
                f'<td data-label="Size">{e(human_size(item["size"]))}</td>'
                f'<td data-label="Encrypted">{badge("encrypted", "ok") if item["encrypted"] else badge("not encrypted", "muted")}</td>'
                f'<td data-label="Actions">{rehydrate} '
                f'<a class="button danger" href="/delete-archive?archive={e(urllib.parse.quote(name))}">Delete permanently</a></td></tr>')
        # A plain GET form to the confirmation page (#506): it works with JavaScript off. Script only
        # counts the selection, enables the buttons and shows select all.
        head = ('<th scope="col"><input type="checkbox" data-select-all hidden aria-label="Select all archives">'
                '<span class="sr">Select</span></th>')
        bar = ('<div class="bulkbar" role="group" aria-label="Actions for the selected archives">'
               '<span data-selected-count aria-live="polite">Select archives, then choose an action.</span>'
               '<button type="submit" name="action" value="rehydrate">Rehydrate</button>'
               '<button type="submit" name="action" value="delete">Delete permanently</button></div>')
        body = (f'<form method="get" action="/archives-bulk" data-bulk>{bar}'
                f'<table class="personas"><thead><tr>{head}<th scope="col">Persona</th><th scope="col">Archived</th>'
                '<th scope="col">Size</th><th scope="col">Encrypted</th><th scope="col">Actions</th></tr></thead>'
                f'<tbody>{"".join(rows)}</tbody></table></form>')
    return page(domain, "Haven admin: archived personas", (
        f'{banner}<p>An archive holds a persona\'s data and declaration, moved out of service and kept. '
        "Rehydrating brings it back <strong>disabled</strong>; re-enable it from its page to start its apps. "
        f"Backups also hold archived data until their retention expires.</p>{body}"),
        heading="Archived personas", active="archives", personas=nav)


def render_restore_confirm(domain, archive, csrf, nav=()):
    persona = ARCHIVE_NAME.fullmatch(archive).group(1)
    fields = hidden("csrf", csrf) + hidden("archive", archive) + hidden("confirm", "yes")
    return page(domain, "Haven admin: confirm", (
        f'<h2>{e(f"Rehydrate {persona}?")}</h2><div class="callout">'
        f"<p>The archive <code>{e(archive)}</code> is renamed back into place, with its owners and modes kept, "
        "and its declaration returns. Provisioning then checks the persona.</p>"
        f"<p>{e(persona)} comes back <strong>disabled</strong>: no app runs until you re-enable it from its page. "
        "<strong>Nothing is deleted</strong>, and a failure leaves the archive where it is so you can retry.</p>"
        f"{MATRIX_ON_RESTORE}</div>"
        f'<form method="post" action="/restore" class="card">{fields}'
        f'<button type="submit">Rehydrate {e(persona)}</button> <a href="/archives">Cancel</a></form>'),
        heading="Confirm", active="archives", personas=nav)


def render_archive_bulk(domain, action, kept, notes, csrf, nav=(), error=None, wrong=()):
    """GET /archives-bulk: the confirmation for a bulk rehydrate or delete of archives (#506).

    `kept` are the archive entries still eligible. Rehydrate has one button and no typed name. Delete has
    one typed field per archive and no mode: every delete is a secure delete (#505).
    """
    names = [entry["archive"] for entry in kept]
    parts = [banner_html(error)]
    if notes:
        parts.append('<ul class="notes">' + "".join(f"<li>{e(note)}</li>" for note in notes) + "</ul>")
    if not names:
        parts.append('<p class="empty">No selected archive can take this action.</p>'
                     '<p><a href="/archives">Back to Archived personas</a></p>')
        return page(domain, "Haven admin: confirm", "".join(parts), heading="Confirm", active="archives", personas=nav)
    count = f"{len(names)} archive{'s' if len(names) != 1 else ''}"
    fields = hidden("csrf", csrf) + hidden("confirm", "yes") + "".join(hidden("archive", name) for name in names)
    if action == "rehydrate":
        items = "".join(f"<li>{e(entry['archive'])}</li>" for entry in kept)
        parts.append(
            f'<h2>{e(f"Rehydrate {count}?")}</h2><ul>{items}</ul><div class="callout">'
            "<p>Each archive is renamed back into place, with its owners and modes kept, and its declaration "
            "returns. Provisioning then checks the persona.</p>"
            "<p>Each persona comes back <strong>disabled</strong>: no app runs until you re-enable it from its page. "
            "<strong>Nothing is deleted</strong>, and a failure leaves that archive where it is so you can retry.</p>"
            "<p>The batch runs as one job, one archive after another. An archive that fails does not stop the "
            f"others, and the job page shows each result.</p>{MATRIX_ON_RESTORE}</div>"
            f'<form method="post" action="/bulk-restore" class="panel">{fields}'
            f'<button type="submit">{e(f"Rehydrate {count}")}</button> <a href="/archives">Cancel</a></form>')
        return page(domain, "Haven admin: confirm", "".join(parts), heading="Confirm", active="archives", personas=nav)
    inputs, items = [], []
    for entry in kept:
        name = entry["archive"]
        bad = name in wrong
        items.append(f"<li>{e(name)}: {e('encrypted, so it is crypto-erased' if entry['encrypted'] else 'not encrypted, so it is overwritten and removed')}</li>")
        inputs.append(
            f'<p><label for="typed-{e(name)}">{e(f"Type {name} to delete it")}</label>'
            f'<input id="typed-{e(name)}" name="typed.{e(name)}" required maxlength="{len(name)}" autocomplete="off" '
            f'autocapitalize="none" spellcheck="false" pattern="{e(name)}"'
            f'{" aria-invalid=" + chr(34) + "true" + chr(34) if bad else ""}>'
            f'{"<span class=" + chr(34) + "hint bad" + chr(34) + ">This name does not match.</span>" if bad else ""}</p>')
    parts.append(
        f'<h2>{e(f"Delete {count} permanently?")}</h2><div class="callout bad"><ul>{"".join(items)}</ul>'
        "<p>Each archive's data, declaration and summary are deleted. None of them can be rehydrated afterwards.</p>"
        f"{DELETE_EFFECT[None]}{MATRIX_ON_DELETE}{DELETE_CAVEATS}"
        "<p>The batch runs as one job, one archive after another. The whole batch is refused unless every "
        "name matches. An archive that fails does not stop the others.</p></div>"
        f'<form method="post" action="/bulk-delete-archives" class="panel">{fields}{"".join(inputs)}{backup_option()}'
        f'<p><button type="submit" class="danger">{e(f"Delete {count}")}</button> <a href="/archives">Cancel</a></p></form>')
    return page(domain, "Haven admin: confirm", "".join(parts), heading="Confirm", active="archives", personas=nav)


def encryption_view(result):
    """The agent's encryption_status, every value checked again. None if it is not usable."""
    if not isinstance(result, dict) or not isinstance(result.get("host"), dict):
        return None
    host = result["host"]
    marker = host.get("marker")
    view = {"host": {key: host.get(key) if isinstance(host.get(key), bool) else None
                     for key in ("cryptography", "boot_units", "filesystem", "device_key")},
            "marker": marker if marker in ("present", "absent", "invalid") else None, "personas": []}
    view["ready"] = result.get("ready") is True and all(v is True for v in view["host"].values())
    for item in result.get("personas") if isinstance(result.get("personas"), list) else []:
        if not isinstance(item, dict):
            continue
        name = item.get("persona")
        if not isinstance(name, str) or not PERSONA_NAME.fullmatch(name) or name in RESERVED_PERSONAS:
            continue
        state = item.get("state")
        view["personas"].append({"persona": name, "state": state if state in ENCRYPTION_STATES else "inconsistent",
                                 "plaintext": item.get("plaintext") is True})
    return view


def readiness_row(label, value, ok_text, fix):
    if value is True:
        return f"<tr><th scope=\"row\">{e(label)}</th><td>{badge('done', 'ok')}</td><td>{e(ok_text)}</td></tr>"
    state = badge("not done", "bad") if value is False else badge("unknown", "warn")
    return f"<tr><th scope=\"row\">{e(label)}</th><td>{state}</td><td>{fix}</td></tr>"


STATE_TONES_ENCRYPTION = {"encrypted": "ok", "unencrypted": "muted", "locked": "warn", "inconsistent": "bad", "none": "muted"}
STATE_HINTS = {
    "locked": "Its key is not loaded. A host restart or the boot unit loads it; run Doctor from System health.",
    "inconsistent": "Its key file and data directory disagree. An owner step on the host; no button here.",
    "none": "It has no data directory yet.",
}


def render_encryption(domain, view, csrf, error=None, nav=()):
    """The Encryption page: host readiness, the two owner-only steps, and each persona's state."""
    banner = banner_html(error)
    if view is None:
        return page(domain, "Haven admin: encryption", banner + '<p class="empty">Encryption state unavailable.</p>',
                    heading="Encryption", active="encryption", personas=nav)
    host, marker = view["host"], view["marker"]
    guide = f'<a href="{e(ENCRYPTION_ISSUE)}" target="_blank" rel="noopener noreferrer">#389</a>'
    rows = "".join((
        readiness_row("python3-cryptography", host["cryptography"], "Importable.",
                      "Not importable. Run <code>./install.sh</code> as root; it installs the package."),
        readiness_row("Boot units", host["boot_units"], "Both enabled.",
                      "Not both enabled. Run <code>./install.sh</code> as root."),
        readiness_row("Data filesystem", host["filesystem"], "ext4 with the encrypt feature.",
                      "Not ext4 with the encrypt feature. <strong>Owner step on the host:</strong> enable it with "
                      f"<code>tune2fs -O encrypt</code> on the unmounted data filesystem, as written on {guide}. "
                      "This console never runs it and has no button for it."),
        readiness_row("Device key", host["device_key"], "Programmed.",
                      "Not programmed or not readable. <strong>Owner step on the host:</strong> program the Pi 5 "
                      f"OTP key, as written on {guide}. It cannot be undone. This console never runs it and has no "
                      "button for it."),
    ))
    marker_text = {"present": badge("present", "ok"), "absent": badge("absent", "muted"),
                   "invalid": badge("invalid", "bad"), None: badge("unknown", "warn")}[marker]
    rows += (f'<tr><th scope="row">Host marker</th><td>{marker_text}</td><td>'
             + {"present": "New personas are encrypted.", "absent": "New personas cannot be created until encryption is turned on.",
                "invalid": "The marker is not a plain root-owned file. An owner step on the host; no button here.",
                None: "Unknown."}[marker] + "</td></tr>")
    if marker == "absent" and view["ready"]:
        action = ('<p><a class="button" href="/encryption-enable">Turn on encryption for new personas</a></p>'
                  '<p class="hint">It asks for confirmation first.</p>')
    elif marker == "absent":
        action = '<p class="hint">Not ready. Finish every item above first; then the turn-on step appears here.</p>'
    elif marker == "present":
        action = ('<p>Encryption is on for new personas.</p><p class="hint">There is no turn-off here: removing the '
                  "marker while encrypted personas exist would leave them locked after a reboot.</p>")
    else:
        action = ""
    entries = []
    for item in view["personas"]:
        name, state = item["persona"], item["state"]
        actions = []
        if state == "unencrypted" and marker == "present":
            actions.append(f'<a class="button" href="{e(query_link("/encrypt", persona=name))}">Encrypt</a>')
        if state == "encrypted" and item["plaintext"]:
            actions.append(f'<a class="button" href="{e(query_link("/remove-plaintext", persona=name))}">'
                           "Remove plaintext copy</a>")
        hint = STATE_HINTS.get(state, "")
        if state == "unencrypted" and marker != "present":
            hint = "Turn on encryption first."
        hint_html = (" " if actions else "") + f'<span class="hint">{e(hint)}</span>' if hint else ""
        entries.append(
            f'<tr><th scope="row"><a href="{e(persona_href(name))}">{e(name)}</a></th>'
            f'<td data-label="State">{badge(state, STATE_TONES_ENCRYPTION[state])}</td>'
            f'<td data-label="Plaintext copy">{badge("left over", "warn") if item["plaintext"] else badge("none", "muted")}</td>'
            f'<td data-label="Actions">{" ".join(actions)}{hint_html}</td></tr>')
    table = ('<p class="empty">No personas are declared yet.</p>' if not entries else
             '<table class="personas"><thead><tr><th scope="col">Persona</th><th scope="col">State</th>'
             '<th scope="col">Plaintext copy</th><th scope="col">Actions</th></tr></thead>'
             f'<tbody>{"".join(entries)}</tbody></table>')
    return page(domain, "Haven admin: encryption", (
        f'{banner}<p>Persona data can be encrypted at rest, one persona at a time '
        f'(<a href="{e(ENCRYPTION_ISSUE)}" target="_blank" rel="noopener noreferrer">#389</a>). '
        "This page does every step that can be undone safely. Enabling the filesystem feature and programming the "
        "device key are owner steps on the host.</p>"
        '<section aria-labelledby="host"><h2 id="host">Host readiness</h2>'
        '<table class="personas"><thead><tr><th scope="col">Item</th><th scope="col">State</th>'
        f'<th scope="col">Detail</th></tr></thead><tbody>{rows}</tbody></table>{action}</section>'
        f'<section aria-labelledby="personas"><h2 id="personas">Personas</h2>{table}</section>'),
        heading="Encryption", active="encryption", personas=nav)


def render_encryption_confirm(domain, path, persona, csrf, nav=()):
    """The confirmation page for turn-on, encrypt or remove-plaintext. Nothing changes until its POST."""
    if path == "/encryption-enable":
        fields = hidden("csrf", csrf)
        guide = f'<a href="{e(ENCRYPTION_ISSUE)}" target="_blank" rel="noopener noreferrer">#389</a>'
        return page(domain, "Haven admin: confirm", (
            "<h2>Turn on encryption for new personas?</h2>"
            "<p>This creates the root-owned host marker. Every persona created afterwards gets its own encryption "
            "key, and provisioning fails rather than create a plaintext persona. Existing personas stay as they are "
            "until you encrypt each one.</p>"
            "<p><strong>There is no turn-off here.</strong> Removing the marker while encrypted personas exist would "
            "leave them locked after a reboot.</p>"
            f"<p>The host cannot verify two owner checks (listed on {guide}). Confirm that you have done both:</p>"
            "<ul><li>the scratch Pi 5 test of the block size on the 16 KiB page kernel;</li>"
            "<li>the backup checks on real hardware.</li></ul>"
            f'<form method="post" action="/encryption-enable" class="panel">{fields}'
            '<label for="typed">Type <code>encrypt new personas</code> to confirm</label>'
            '<input id="typed" name="typed" required maxlength="40" autocomplete="off" autocapitalize="none" '
            'spellcheck="false" pattern="encrypt new personas">'
            '<p><button type="submit">Turn on encryption</button> <a href="/encryption">Cancel</a></p></form>'),
            heading="Confirm", active="encryption", personas=nav)
    fields = hidden("csrf", csrf) + hidden("persona", persona) + hidden("confirm", "yes")
    if path == "/encrypt":
        title, button = f"Encrypt {persona}?", f"Encrypt {persona}"
        text = (f"<p><strong>{e(persona)}'s apps stop while its data is copied</strong> into a new encrypted "
                "directory with its own key. The copy is compared with the original and then swapped in, and the "
                "apps are started again. How long that takes depends on the size of its data. Keep this page open "
                "or return to it from the job link.</p>"
                "<p>The old plaintext directory is kept as <code>&lt;persona&gt;_data.plaintext</code>. Nothing is "
                "deleted. Remove it from this page after you have checked the persona.</p>"
                "<p>The copy needs about as much free space as the persona's data. A failed run removes only its own "
                "partial copy and leaves the persona as it was, and running it again resumes.</p>")
    else:
        title, button = f"Remove the plaintext copy of {persona}?", f"Delete the plaintext copy of {persona}"
        text = (f"<p>This <strong>permanently deletes</strong> {e(persona)}'s old unencrypted data directory "
                "(<code>&lt;persona&gt;_data.plaintext</code>). It runs only while the persona is encrypted with its "
                "key present and its provisioning check passes.</p>"
                "<p>Every file is overwritten once, the tree is removed, and the filesystem is trimmed. "
                "<strong>On flash storage that is not a guarantee, only a crypto-erase is,</strong> and this data was "
                "written before the migration, so it may survive in flash cells. Backups also hold the persona's data until their retention expires.</p>"
                "<p>Check the persona's apps first. The encrypted directory is the only copy afterwards.</p>")
    label = "Type the persona name to confirm"
    return page(domain, "Haven admin: confirm", (
        f"<h2>{e(title)}</h2>{text}"
        f'<form method="post" action="{e(path)}" class="panel">{fields}'
        f'<label for="typed">{label}</label>'
        '<input id="typed" name="typed" required maxlength="26" autocomplete="off" autocapitalize="none" '
        f'spellcheck="false" pattern="{e(persona)}">'
        f'<p><button type="submit">{e(button)}</button> <a href="/encryption">Cancel</a></p></form>'),
        heading="Confirm", active="encryption", personas=nav)


def encryption_job_note(op, state, persona):
    """Text for a finished (or running) encryption job. The persona is a validated name or None."""
    name = e(persona or "the persona")
    if op == "enable_persona_encryption":
        if state == "succeeded":
            return "<p>Encryption is on for new personas. Existing personas are unchanged until you encrypt them.</p>"
        return "<p>The marker was not created. Fix the cause and try again from the Encryption page.</p>"
    if op == "encrypt_persona":
        if state == "running":
            return f"<p><strong>{name}'s apps stop during the copy</strong> and start again when it is done.</p>"
        if state == "succeeded":
            return (f"<p>{name} is encrypted and its apps are reconciled. Open them below and check they work. The "
                    "old plaintext copy is kept: remove it from the Encryption page when you are satisfied.</p>")
        return ("<p>Nothing was replaced, or both directories were kept. Fix the cause and encrypt again: a rerun "
                f"repeats the checks and resumes. {name}'s apps may be stopped until it succeeds or you re-apply it.</p>")
    if state == "succeeded":
        return (f"<p>The plaintext copy of {name} was overwritten, removed and trimmed. On flash storage that is not a "
                "guarantee, only a crypto-erase is: data written before the migration may still survive in flash cells.</p>")
    return "<p>The plaintext copy stays unless the delete finished. Fix the cause and try again from the Encryption page.</p>"


def banner_html(error):
    return f'<p class="banner" role="alert">{e(error)}</p>' if error else ""


def listed(personas):
    """The agent's list entries that are dicts, each once."""
    return [p for p in personas if isinstance(p, dict)] if isinstance(personas, list) else []


def render_bulk(domain, action, kept, notes, csrf, nav=(), error=None, wrong=()):
    """GET /bulk: the confirmation for a bulk disable, archive or delete. `kept` are the listed entries still eligible."""
    names = [entry["persona"] for entry in kept]
    parts = [banner_html(error)]
    if notes:
        parts.append('<ul class="notes">' + "".join(f"<li>{e(note)}</li>" for note in notes) + "</ul>")
    if not names:
        parts.append('<p class="empty">No selected persona can take this action.</p>'
                     '<p><a href="/personas">Back to Personas</a></p>')
        return page(domain, "Haven admin: confirm", "".join(parts), heading="Confirm", active="personas", personas=nav)
    count = f"{len(names)} persona{'s' if len(names) != 1 else ''}"
    fields = hidden("csrf", csrf) + hidden("confirm", "yes") + "".join(hidden("persona", name) for name in names)
    if action == "disable":
        parts.append(f'<h2>{e(f"Disable {count}?")}</h2><ul>{"".join(f"<li>{e(n)}</li>" for n in names)}</ul>'
                     "<p>All of each persona's apps stop and their containers are removed. Each persona's data, "
                     "including the files in <code>projects</code>, its identity and its network are kept. You can "
                     "re-enable each from this console.</p><p><strong>Nothing is deleted.</strong> The batch runs as "
                     "one job, one persona after another, and the job page shows each persona's result.</p>"
                     f'<form method="post" action="/bulk-disable" class="panel">{fields}'
                     f'<button type="submit">{e(f"Disable {count}")}</button> <a href="/personas">Cancel</a></form>')
    else:
        verb = "delete" if action == "delete" else "archive"
        inputs = []
        for name in names:
            bad = name in wrong
            inputs.append(
                f'<p><label for="typed-{e(name)}">{e(f"Type {name} to {verb} it")}</label>'
                f'<input id="typed-{e(name)}" name="typed.{e(name)}" required maxlength="26" autocomplete="off" '
                f'autocapitalize="none" spellcheck="false" pattern="{e(name)}"'
                f'{" aria-invalid=" + chr(34) + "true" + chr(34) if bad else ""}>'
                f'{"<span class=" + chr(34) + "hint bad" + chr(34) + ">This name does not match.</span>" if bad else ""}</p>')
        if action == "delete":
            running = [entry["persona"] for entry in kept if entry.get("enabled")]
            first = (f"<p><strong>Running personas are stopped first</strong> ({e(', '.join(running))}), in the "
                     "same job. If that fails for one, nothing of that persona is deleted.</p>" if running else "")
            parts.append(
                f'<h2>{e(f"Delete {count} permanently?")}</h2><ul>{"".join(f"<li>{e(n)}</li>" for n in names)}</ul>{first}'
                "<p>For each persona the containers, browser route, network, firewall rules and Unix user are removed, "
                "and its data directory and declaration are deleted. None of them can be rehydrated.</p>"
                f"{DELETE_EFFECT[None]}{MATRIX_ON_DELETE}{DELETE_CAVEATS}"
                "<p>The batch runs as one job, one persona after another. The whole batch is refused unless every "
                "name matches. A persona that fails does not stop the others.</p>"
                f'<form method="post" action="/bulk-delete" class="panel">{fields}{"".join(inputs)}{backup_option()}'
                f'<p><button type="submit">{e(f"Delete {count}")}</button> <a href="/personas">Cancel</a></p></form>')
            return page(domain, "Haven admin: confirm", "".join(parts), heading="Confirm", active="personas", personas=nav)
        running = [entry["persona"] for entry in kept if entry.get("enabled")]
        first = (f"<p><strong>Running personas are stopped first</strong> ({e(', '.join(running))}), in the "
                 "same job, and nothing is deleted. If that fails for one, that persona is not archived and stays "
                 "as it is.</p>" if running else "")
        parts.append(
            f'<h2>{e(f"Archive {count}?")}</h2>{first}'
            "<p>For each persona the stopped containers, browser route, network and firewall rules are removed, and "
            "its Unix user and group too when they are exactly what provisioning created. Its data directory "
            "and declaration move into a new root-only directory, <code>persona-archive/&lt;persona&gt;-&lt;UTC "
            "time&gt;/</code> in the Haven data directory. The persona disappears from this console.</p>"
            "<p><strong>No persona data is deleted.</strong> You can bring each back from <strong>Archived "
            "personas</strong>.</p>"
            "<p><strong>Backups still hold each persona's data</strong> until their retention expires, about six "
            "months. Removing it from backups is an owner step on the host. See "
            f'<a href="{e(ARCHIVE_GUIDE)}" target="_blank" rel="noopener noreferrer">Archive or restore a '
            "persona</a> in the persona guide.</p>"
            "<p>The batch runs as one job, one persona after another. The whole batch is refused unless every "
            "name matches. A persona that fails does not stop the others.</p>"
            f'<form method="post" action="/bulk-archive" class="panel">{fields}{"".join(inputs)}'
            f'<p><button type="submit">{e(f"Archive {count}")}</button> <a href="/personas">Cancel</a></p></form>')
    return page(domain, "Haven admin: confirm", "".join(parts), heading="Confirm", active="personas", personas=nav)


def render_personas(domain, personas, error=None):
    """GET /personas: the table. Each name opens that persona's page."""
    return page(domain, "Haven admin: personas", f"{banner_html(error)}{dashboard_rows(personas)}",
                heading="Personas", active="personas", personas=persona_names(personas))


def render_persona(domain, name, personas, error=None, catalog=None, csrf=None, status=200):
    """GET /persona?name=...: only that persona. `name` is None when the request named none validly."""
    nav = persona_names(personas)
    entry = next((p for p in personas if p.get("persona") == name), None) if name else None
    if entry is None:
        # Never echo the requested name: it may be hostile, or no longer exist.
        text = "That persona was not found. It may have been archived." if name else "Name a persona to open."
        body = (f'{banner_html(error)}<p class="empty">{e(text)}</p>'
                '<p><a href="/personas">Back to Personas</a></p>')
        return page(domain, "Haven admin: persona not found", body, heading="Persona not found",
                    active="personas", personas=nav)
    if entry.get("error"):
        body = (f'{banner_html(error)}<p>{badge("error", "bad")} {e(entry["error"])}</p>'
                '<p><a href="/personas">Back to Personas</a></p>')
    else:
        body = banner_html(error) + persona_body(entry, domain, catalog, csrf)
    return page(domain, f"Haven admin: {name}", body, heading=name, active="persona", personas=nav, selected=name)


NO_ENCRYPTION_NOTICE = ("Persona encryption is not turned on for this host, so a persona cannot be created yet. "
                        "Every new persona is encrypted (ADR-0011).")


def render_create(domain, personas, error=None, catalog=None, csrf=None, preselect=None, encryption_on=False):
    """GET /create: the create form, or a notice with a link while encryption is not on (#504)."""
    body = (create_form(personas, catalog, csrf, preselect) if encryption_on else
            f'<p class="empty">{e(NO_ENCRYPTION_NOTICE)} <a href="/encryption">Finish the host steps on the '
            "Encryption page</a>, then create the persona.</p>")
    return page(domain, "Haven admin: create persona",
                f"{banner_html(error)}{body}",
                heading="Create persona", active="create", personas=persona_names(personas))


def key_name(name):
    return isinstance(name, str) and bool(PERSONA_KEY_NAME.fullmatch(name) or CANVAS_KEY_NAME.fullmatch(name)
                                          or name in CLOUDFLARE_NAMES)


def step_label(name):
    """A step's label. A bulk job's steps are named <persona>/<step> (#478)."""
    if isinstance(name, str) and "/" in name:
        persona, _, step = name.partition("/")
        if PERSONA_NAME.fullmatch(persona) or ARCHIVE_NAME.fullmatch(persona) or key_name(persona):
            return f"{persona}: {STEP_LABELS.get(step, step)}"
    return STEP_LABELS.get(name, name)


# A persona script's Matrix result: state -> the sentence. "pending" never reads as finished.
MATRIX_NOTES = {
    "done": "The server confirmed that the accounts and their chats are removed ({n}).",
    "pending": "NOT finished: the accounts ({n}) are not yet removed from the Matrix server.",
    "locked": "Accounts locked, chats kept ({n}).",
    "lock_pending": "NOT locked yet on the Matrix server ({n}).",
    "unlocked": "Accounts unlocked ({n}).",
    "unlock_pending": "NOT unlocked yet on the Matrix server ({n}).",
}
MATRIX_NOTE_COUNTS = (
    ("unread", " The file list of {n} could not be read: those files stay on the server, encrypted, until they expire."),
    ("refused_files", " {n} listed file(s) were not deleted: they are not the account's or yours."),
    ("other_rooms", " {n} room(s) Haven did not make were left, not purged."),
)


def render_matrix_notes(job):
    """What a delete, archive or rehydrate job did with Matrix accounts. Anything odd says nothing."""
    parts = []
    for step in job.get("steps") or []:
        note = step.get("matrix") if isinstance(step, dict) else None
        if not isinstance(note, dict):
            continue

        def count(key):
            value = note.get(key)
            return value if type(value) is int and 0 <= value <= 999999 else 0

        state = note.get("state")
        state = state if isinstance(state, str) and state in MATRIX_NOTES else None
        again = note.get("connect_again")
        again = [n for n in again[:60] if isinstance(n, str) and MATRIX_ACCOUNT.fullmatch(n)] \
            if isinstance(again, list) else []
        text, still_open = "", state is not None and state.endswith("pending")
        # "unlocked (0)" is what a rehydrate prints when the server has none of them any more.
        if state and (count("accounts") or still_open):
            text = MATRIX_NOTES[state].format(n=count("accounts"))
            text += "".join(words.format(n=count(key)) for key, words in MATRIX_NOTE_COUNTS if count(key))
            if still_open:
                text += " Haven retries every 15 minutes while Matrix is on; the Status page shows what is open."
        if again:
            text += f" The server no longer has {', '.join(again)}: connect again on the Matrix page."
        name = step.get("name")
        name = name.split("/")[0] if isinstance(name, str) and "/" in name else ""
        name = name if PERSONA_NAME.fullmatch(name) or ARCHIVE_NAME.fullmatch(name) else ""
        if text:
            label = f"Matrix, {name}" if name else "Matrix"
            tone = ' class="callout warn"' if still_open or again else ""
            parts.append(f"<div{tone}><p><strong>{e(label)}:</strong> {e(text.strip())}</p></div>")
    return "".join(parts)


def render_results(job):
    """The per-persona results of a bulk job, or nothing."""
    # A bulk job has one result per persona, or per archive (#506); each name is checked again.
    results = [(r.get("persona") or r.get("archive") or r.get("key"), r) for r in job.get("results") or [] if isinstance(r, dict)]
    results = [(n, r) for n, r in results if isinstance(n, str) and (PERSONA_NAME.fullmatch(n) or ARCHIVE_NAME.fullmatch(n) or key_name(n))]
    if not results:
        return ""
    rows = "".join(f'<tr><th scope="row">{e(n)}</th><td data-label="Result">'
                   f'{badge(r.get("state"), {"succeeded": "ok", "pending": "muted"}.get(r.get("state"), "bad"))}</td></tr>'
                   for n, r in results)
    return ('<table class="personas"><thead><tr><th scope="col">Name</th><th scope="col">Result</th></tr></thead>'
            f'<tbody>{rows}</tbody></table>')


def render_backups(job):
    """The per-persona result of "Also remove from backups" (#508), or nothing. It never changes the delete's state."""
    rows = []
    items = job.get("backup")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        name, state = item.get("persona"), item.get("state")
        if not isinstance(name, str) or not PERSONA_NAME.fullmatch(name) or not isinstance(state, str) or state not in BACKUP_STATES:
            continue
        tone, label = BACKUP_STATES[state]
        reason = item.get("reason")
        code = f' <code>{e(reason)}</code>' if isinstance(reason, str) and BACKUP_REASON.fullmatch(reason) and state != "removed" else ""
        note = BACKUP_NOTES.get(state)
        guide = (f' <a href="{e(ARCHIVE_GUIDE)}" target="_blank" rel="noopener noreferrer">Persona guide</a>'
                 if state in ("blocked", "busy", "failed") else "")
        rows.append(f'<tr><th scope="row">{e(name)}</th><td data-label="Backups">{badge(label, tone)}{code}'
                    f'{f"<br>{e(note)}{guide}" if note else ""}</td></tr>')
    if not rows:
        return ""
    return ('<h3>Backups</h3><table class="personas"><thead><tr><th scope="col">Persona</th>'
            f'<th scope="col">Removal from backups</th></tr></thead><tbody>{"".join(rows)}</tbody></table>')


def render_job(domain, job, entry=None, error=None, nav=()):
    """One job: each step's state and redacted output, and app links once done."""
    if not isinstance(job, dict):
        return page(domain, "Haven admin: job", f'<p class="banner" role="alert">{e(error or "Unknown job.")}</p>'
                    '<p><a href="/personas">Back to the console</a></p>', heading="Job", personas=nav)
    if str(job.get("op")).startswith("matrix_"):
        return render_matrix_job(domain, job, nav)
    state = job.get("state")
    persona = job.get("persona") if isinstance(job.get("persona"), str) and PERSONA_NAME.fullmatch(job["persona"]) else None
    tone = {"succeeded": "ok", "running": "warn"}.get(state, "bad")
    steps = [s for s in job.get("steps") or [] if isinstance(s, dict)]
    # A key step that failed after a successful persona change is a note, not a failed job (ADR-0014).
    failed = next((s for s in steps if s.get("state") == "failed"), None) if state != "succeeded" else None
    parts = [f'<h2>{e(job.get("op"))} {e(persona or "")} {badge(state, tone)}</h2>']
    if failed is not None:
        label = step_label(failed.get("name"))
        parts.append(f'<p class="banner" role="alert">Failed at step: {e(label)}. {e(job.get("message"))}</p>')
    elif job.get("message"):
        parts.append(f'<p>{e(job["message"])}</p>')
    if state == "running":
        parts.append('<p class="hint">This page refreshes every 2 seconds until the job ends.</p>')
    parts.append(render_results(job))
    parts.append(render_matrix_notes(job))
    items = []
    for step in steps:
        step_state = step.get("state")
        step_tone = {"succeeded": "ok", "running": "warn", "pending": "muted", "skipped": "muted"}.get(step_state, "bad")
        output = [line for line in step.get("output") or [] if isinstance(line, str)]
        detail = (f'<details{" open" if step_state == "failed" else ""}><summary>Output</summary>'
                  f'<pre>{e(chr(10).join(output))}</pre></details>' if output else "")
        glyph = {"succeeded": "check", "running": "clock", "pending": "dot", "skipped": "dot"}.get(step_state, "x")
        items.append(f'<li class="step {step_tone}"><span class="step-icon {step_tone}">{icon(glyph)}</span>'
                     f'<div><strong>{e(step_label(step.get("name")))}</strong> '
                     f'{badge(step_state, step_tone)}{detail}</div></li>')
    parts.append(f'<ol class="steps timeline" aria-label="Steps">{"".join(items)}</ol>')
    if job.get("op") == "doctor":
        parts.append(render_doctor(job.get("result")))
        parts.append('<p><a href="/system">Back to system health</a></p>')
        return page(domain, "Haven admin: job", "".join(parts), refresh=state == "running", heading="Job",
                    active="system", personas=nav)
    archived = job.get("op") == "archive_persona"
    deleted = job.get("op") == "delete_persona"
    encryption = job.get("op") in ENCRYPTION_OPS
    if encryption and state in ("running", "succeeded", "failed"):
        parts.append(encryption_job_note(job["op"], state, persona))
    if state in ("succeeded", "failed") and job.get("op") in APPLY_OPS:
        parts.append('<p class="hint">The declaration is saved only after provision and reconcile succeed. '
                     'A failure before that leaves the previous working state in place.</p>')
    if job.get("op") == "rotate_all_keys":
        if job.get("backup_started") is True:
            parts.append('<p>A backup was started. The old backup key works until that backup is complete; Haven then deletes '
                         'it at its next hourly check, or puts it back if the backup fails.</p>')
        elif job.get("backup_started") is False:
            parts.append('<p class="banner" role="alert">The backup did not start, so <strong>the old backup key still '
                         'works</strong>. <a href="/backup-run">Start a backup</a> to finish its rotation.</p>')
        parts.append(ROTATE_BY_HAND)
    bulk = bool(job.get("results")) and job.get("op") != "rotate_all_keys"
    backups = render_backups(job) if deleted else ""
    if deleted and state in ("succeeded", "failed"):
        parts.append('<p>' + ("Deleted. Nothing is left on the Pi to rehydrate." if state == "succeeded" else
                              "Something failed. Read the output above: a failed delete leaves the archive it made "
                              "(or the one you picked) in place, and running the delete again resumes it.") + '</p>'
                     # When removal from backups was asked for, its own result replaces the standing caveat.
                     f'{backups}{DELETE_FLASH_CAVEAT if backups else DELETE_CAVEATS}')
    elif backups:
        parts.append(backups)
    elif bulk and job.get("op") == "restore_persona" and state in ("succeeded", "failed"):
        parts.append('<p>Each rehydrated persona is back and <strong>disabled</strong>: open its page and choose '
                     '<strong>Re-enable</strong> to start its apps. An archive that failed was left in place; fix the '
                     'cause and rehydrate it again: the restore resumes where it stopped.</p>')
    elif bulk and state in ("succeeded", "failed"):
        # One result per persona is listed above. Say what the batch did and did not do.
        if archived:
            parts.append('<p>Each archived persona\'s data is in its own <code>persona-archive/&lt;persona&gt;-&lt;UTC '
                         'time&gt;/</code> directory in the Haven data directory. No persona data was deleted. '
                         'A persona that failed can be archived again: the archive resumes where it stopped.</p>'
                         '<p class="hint">Backups still hold their data until their retention expires, about six '
                         f'months. <a href="/archives">Rehydrate</a> from Archived personas, or <a href="{e(ARCHIVE_GUIDE)}" '
                         'target="_blank" rel="noopener noreferrer">remove them from backups</a> as an owner step on the host.</p>')
        else:
            parts.append('<p>Each disabled persona keeps its data. Re-enable it from its page. A persona that '
                         'failed may need another try: open its page to see its state.</p>')
    elif archived and state in ("succeeded", "failed"):
        if state == "succeeded":
            parts.append(f'<p>{e(persona)} is archived. Its data is in <code>persona-archive/{e(persona)}-&lt;UTC '
                         'time&gt;/</code> in the Haven data directory. No persona data was deleted.</p>')
        else:
            parts.append('<p>Fix the cause and archive the persona again: the archive resumes where it stopped.</p>')
        parts.append('<p class="hint">Backups still hold its data until their retention expires, about six '
                     f'months. <a href="/archives">Rehydrate it</a> from Archived personas, or <a href="{e(ARCHIVE_GUIDE)}" '
                     'target="_blank" rel="noopener noreferrer">remove it from backups</a> as an owner step on the host.</p>')
    elif job.get("op") == "restore_persona" and state in ("succeeded", "failed"):
        if state == "succeeded" and persona:
            parts.append(f'<p>{e(persona)} is back and <strong>disabled</strong>. Open its page and choose '
                         f'<strong>Re-enable</strong> to start its apps.</p>'
                         f'<p><a class="button" href="{e(persona_href(persona))}">Open {e(persona)}</a></p>')
        else:
            parts.append('<p>The archive was left in place. Fix the cause and rehydrate it again: the restore '
                         'resumes where it stopped.</p>')
    elif job.get("op") == "accept_move" and state in ("succeeded", "failed"):
        parts.append(f"<p>{e(persona)} has its new owner. Its Matrix pairing has ended.</p>" if state == "succeeded" else
                     "<p>Open the persona page to see who owns it, then try again.</p>")
    elif state == "succeeded" and job.get("op") == "disable_persona" and not bulk:
        parts.append(f'<p>{e(persona)} is disabled. Its data is kept. Re-enable it from the console.</p>')
    elif state == "succeeded" and isinstance(entry, dict) and job.get("op") not in NO_APP_LINK_OPS and not bulk:
        tiles, _ = app_tiles(entry, domain)
        if not entry.get("internet") and internet_note(entry.get("apps") or []):
            parts.append(internet_note(entry.get("apps") or []))
        if "files" in (entry.get("apps") or []) and job.get("op") in APPLY_OPS and persona and not closed(entry):
            parts.append('<p><strong>FileBrowser:</strong> choose its admin password now. '
                         f'{password_link(persona)}</p>')
        parts.append(f'<h3>Open {e(persona)}</h3>' + (f'<ul class="tiles">{"".join(tiles)}</ul>' if tiles else
                     '<p class="empty">This persona has no browser routes.</p>'))
    elif error:
        parts.append(f'<p class="banner" role="alert">{e(error)}</p>')
    back = persona_href(persona) if persona and not (archived and state == "succeeded") and not deleted else "/personas"
    label = f"Open the {persona} page" if back.startswith("/persona?") else "Back to the console"
    if job.get("op") == "create_persona" and state != "succeeded":
        back, label = "/create", "Back to Create persona"  # a failed create has no persona page yet
    if job.get("op") == "restore_persona":
        back, label = "/archives", "Back to the console"
    if deleted and not persona or job.get("op") == "accept_move" and state == "succeeded":
        back, label = "/personas", "Back to the console"
    if bulk and job.get("archives"):
        back, label = "/archives", "Back to Archived personas"
    if encryption:
        back, label = "/encryption", "Back to Encryption"
    if job.get("op") in USER_JOB_OPS:
        back, label = "/users", "Back to Users"
    if job.get("op") in SECRET_JOB_OPS:
        back, label = "/secrets", "Back to Secrets"
    parts.append(f'<p><a href="{e(back)}">{e(label)}</a></p>')
    if encryption:
        return page(domain, "Haven admin: job", "".join(parts), refresh=state == "running", heading="Job",
                    active="encryption", personas=nav)
    if job.get("op") in SECRET_JOB_OPS:
        return page(domain, "Haven admin: job", "".join(parts), refresh=state == "running", heading="Job",
                    active="secrets", personas=nav)
    if job.get("op") in USER_JOB_OPS:
        return page(domain, "Haven admin: job", "".join(parts), refresh=state == "running", heading="Job",
                    active="users", personas=nav)
    # A persona's job belongs to that persona's sidebar item while it is listed.
    listed = persona in nav
    return page(domain, "Haven admin: job", "".join(parts), refresh=state == "running", heading="Job",
                active="persona" if listed else "personas", personas=nav, selected=persona if listed else None)


# --------------------------------------------------------------------------
# Matrix accounts for Hermes profiles (ADR-0015, #632)
# --------------------------------------------------------------------------

def matrix_view(result):
    """(personas, truncated) from matrix_profiles, every name and word checked again, or None."""
    if not isinstance(result, dict) or not isinstance(result.get("personas"), list):
        return None
    personas = []
    for item in result["personas"]:
        name = item.get("persona") if isinstance(item, dict) else None
        if not isinstance(name, str) or not PERSONA_NAME.fullmatch(name) or name in RESERVED_PERSONAS:
            continue
        rows = []
        for row in item.get("profiles") or []:
            if not isinstance(row, dict):
                continue
            profile, account, state = row.get("profile"), row.get("account"), row.get("state")
            if (isinstance(profile, str) and MATRIX_PROFILE.fullmatch(profile) and state in MATRIX_STATES
                    and (account is None or isinstance(account, str) and MATRIX_ACCOUNT.fullmatch(account))):
                suggested = row.get("suggested")
                rows.append({"profile": profile, "account": account, "state": state,
                             "chat": row.get("chat") if row.get("chat") in MATRIX_CHAT else None,
                             "pinned": row.get("pinned") is True, "no_key": row.get("model") == "none", "off": item.get("hermes") is False,
                             "suggested": suggested if isinstance(suggested, str)
                             and MATRIX_ACCOUNT.fullmatch(suggested) else ""})
        state = item.get("state")
        personas.append({"persona": name, "state": state if state == "ok" or state in MATRIX_UNREAD else "unavailable",
                         "profiles": rows, "truncated": item.get("truncated") is True})
    return personas, result.get("truncated") is True


def phone_view(result):
    """(state, server, user ID) of the owner's account, checked again."""
    result = result if isinstance(result, dict) else {}
    server, user = result.get("server"), result.get("user_id")
    if result.get("state") == "ok" and isinstance(server, str) and DOMAIN.fullmatch(server) and isinstance(user, str):
        name, _, domain = user.partition(":")
        if domain == server and name.startswith("@") and MATRIX_ACCOUNT.fullmatch(name[1:]):
            return "ok", server, user
    state = result.get("state")
    return (state if state in MATRIX_OFF else "unavailable"), None, None


def phone_link(server, user):
    """Element's documented provisioning link. It names the server and the user, and holds no password."""
    return "https://mobile.element.io/element/?" + urllib.parse.urlencode(
        {"account_provider": server, "login_hint": f"mxid:{user}"}, quote_via=urllib.parse.quote)


def matrix_link(action, persona, profile):
    return query_link(f"/matrix/{action}", persona=persona, profile=profile)


def render_phone(state, server, user):
    if state != "ok":
        return ""
    link = phone_link(server, user)
    return ('<section class="card" aria-labelledby="m-phone"><h2 id="m-phone">Add a phone</h2>'
            "<p>Install Element X, then scan this with the phone's camera, or open the link on the phone.</p>"
            f'{qr_code.svg(link, "QR code of the Add a phone link below")}'
            f'<p><a class="wrap" href="{e(link)}" target="_blank" rel="noopener noreferrer">{e(link)}</a></p>'
            f"<p>Server: <code>{e(server)}</code>. Your user name: <code>{e(user)}</code>. Element X fills in the "
            "server. On iPhone and iPad it also fills in the user name; on Android, type it.</p>"
            '<ul class="notes"><li>The link does not contain your password.</li>'
            "<li>Without the app installed, the link opens Element's website, which then sees the server address "
            "and your user name.</li>"
            "<li>The phone must be on your home network or on Tailscale.</li></ul></section>")


def matrix_actions(row):
    """The buttons for a row. With Hermes off an account can only be disconnected or removed."""
    actions = MATRIX_STATES[row["state"]][2]
    return [a for a in actions if a[0] in ("disconnect", "remove")] if row["off"] else actions


def matrix_row(persona, row):
    words, tone, _ = MATRIX_STATES[row["state"]]
    actions = matrix_actions(row)
    if persona in getattr(VIEWER, "others", ()):
        actions = [a for a in actions if a[0] != "code"]      # pairing is the owner's alone
    chat, pairing = "", ""
    if row["state"] == "connected":
        chat = badge(row["chat"] or "unknown", "ok" if row["chat"] == "syncing" else "warn")
        pairing = (badge("paired", "ok") + ' <span class="hint">No code is needed again.</span>' if row["pinned"]
                   else badge("not paired", "warn"))
        if row["no_key"]:      # the persona's own report; "unknown" says nothing
            chat += (" " + badge("no model key", "warn") + ' <span class="hint">Its chats fail. '
                     + (("Give the persona a key on the Secrets page." if is_admin() else "Ask an admin for a key.")
                        if row["profile"] == "default" else
                        "Disconnect, then Connect again, to give it the persona's OpenRouter key.") + "</span>")
    buttons = " ".join(
        f'<a class="button{" danger" if action == "remove" else ""}" href="{e(matrix_link(action, persona, row["profile"]))}">'
        f'{e("Pair again" if action == "code" and row["pinned"] else label)}</a>' for action, label in actions)
    return (f'<tr><th scope="row">{e(persona)}</th><td data-label="Profile" class="wrap">{e(row["profile"])}{" (Hermes is off)" if row["off"] else ""}</td>'
            f'<td data-label="Account" class="wrap">{e(row["account"] or "-")}</td>'
            f'<td data-label="State">{badge(words, tone)}</td><td data-label="Chat">{chat or "-"}</td>'
            f'<td data-label="Paired">{pairing or "-"}</td><td data-label="Actions"><div class="actions-row">{buttons}</div></td></tr>')


def matrix_text(value):
    """A name someone chose: bounded, without control or direction characters. Escape it too."""
    return "".join(c for c in value if c.isprintable())[:100] if isinstance(value, str) else ""


def _matrix_password_fields(prefix):
    attrs = 'type="password" maxlength="128" autocomplete="new-password" autocapitalize="none" spellcheck="false"'
    return (f'<label for="{prefix}pw">Password</label><input id="{prefix}pw" name="password" {attrs}>'
            f'<label for="{prefix}pw2">Type it again</label><input id="{prefix}pw2" name="again" {attrs}>'
            '<p class="hint">Leave both empty to have one made. A typed one needs 16 characters or more. '
            "It is shown or set once: Haven does not keep it.</p>")


def _render_matrix_admin(accounts, status, csrf, once, groups=""):
    """The Accounts, Groups and Server parts of GET /matrix. Without a working read there is nothing to change."""
    accounts = accounts if isinstance(accounts, dict) else {}
    status = status if isinstance(status, dict) else {}
    token = hidden("csrf", csrf)
    parts = ['<section aria-labelledby="m-accounts"><h2 id="m-accounts">Accounts</h2>']
    if accounts.get("state") != "ok":
        parts.append('<p class="empty">No account can be changed now: see the message at the top.</p></section>')
    else:
        rows = []
        for row in accounts.get("accounts") or []:
            name, kind, state = matrix_text(row.get("name")), row.get("kind"), row.get("state")
            words = {"owner": "Owner", "person": "Person"}.get(kind, "Agent")
            if state == "removed":
                manage = "-"
            elif kind in ("owner", "person") and MATRIX_ACCOUNT.fullmatch(name):
                manage = f'<a class="button" href="{e(query_link("/matrix/account", name=name))}">Manage</a>'
            else:
                manage = '<span class="hint">Under Agents</span>' if kind == "persona" else "-"
            tone = {"active": "ok", "disabled": "warn"}.get(state, "muted")
            rows.append(f'<tr><th scope="row" class="wrap">{e(name)}</th><td data-label="Display name" class="wrap">'
                        f'<bdi>{e(matrix_text(row.get("display_name")) or "-")}</bdi></td><td data-label="Kind">{words}</td>'
                        f'<td data-label="State">{badge(state if state in ("active", "disabled") else "removed", tone)}</td>'
                        f'<td data-label="Actions">{manage}</td></tr>')
        heads = "".join(f'<th scope="col">{h}</th>' for h in ("Account", "Display name", "Kind", "State", "Actions"))
        parts.append(f'<table class="personas matrix"><thead><tr>{heads}</tr></thead><tbody>{"".join(rows)}</tbody></table>')
        if accounts.get("truncated"):
            parts.append('<p class="hint">Not every account is listed.</p>')
        parts.append(
            '<form method="post" action="/matrix-account-add" class="card"><h3>Add an account</h3>'
            f'{token}{hidden("once", once)}<label for="new-name">Account name</label>'
            '<input id="new-name" name="account" required maxlength="32" pattern="[a-z][a-z0-9._\\-]{0,31}" '
            'autocomplete="off" autocapitalize="none" spellcheck="false">'
            '<label for="new-display">Display name</label>'
            '<input id="new-display" name="display_name" required maxlength="100" autocomplete="off">'
            f'{_matrix_password_fields("new-")}<p><button type="submit">Add account</button></p></form></section>')

    parts.append(groups)
    parts.append('<section aria-labelledby="m-server"><h2 id="m-server">Server</h2>')
    if status.get("state") != "ok":
        parts.append("<p class=\"banner\" role=\"alert\">The server's state could not be read.</p></section>")
        return "".join(parts)
    enabled, directory, container = status.get("enabled"), status.get("directory"), status.get("container")
    running = (enabled is True and directory == "encrypted" and container == "healthy"
               and accounts.get("state") != "not_answering")      # a stopped server can carry its last health
    storage, settings = status.get("storage"), status.get("settings")
    facts = [("State", badge("running", "ok") if running else
              badge("turned off" if not enabled else "locked" if directory != "encrypted" else "not answering", "bad")),
             ("Server name", e(matrix_text(status.get("server_name")) or "-")),
             ("Version", e(matrix_text(status.get("version")) or "-"))]
    if isinstance(storage, dict):
        facts.append(("Storage", e(", ".join(f"{label} {human_size(storage.get(key) or 0)}" for label, key in
                                             (("database", "database_bytes"), ("uploads", "media_bytes"),
                                              ("free on the disk", "free_bytes"))))))
    if isinstance(settings, dict):
        facts.append(("Largest upload", e(matrix_text(settings.get("max_upload")) or "-")))
        facts.append(("Uploads expire after", e(matrix_text(settings.get("media_expires_after")) or "-")))
        for key, label in (("federation", "Talks to other servers"), ("registration", "Open sign-up"),
                           ("guests", "Guests"), ("url_previews", "Link previews"), ("people_search", "People search")):
            facts.append((label, {True: "on", False: "off"}.get(settings.get(key), "-")))
    parts.append('<dl class="card facts">' + "".join(f"<dt>{label}</dt><dd>{value}</dd>" for label, value in facts)
                 + "</dl><p class=\"hint\">These settings are fixed. Turning Matrix on or off is done on the host.</p>")
    # Owner decision of 2026-12-29: also offered when the server does not answer. Never off or locked.
    if enabled is True and directory == "encrypted":
        parts.append(f'<form method="post" action="/matrix-restart" class="card">{token}<label class="check">'
                     '<input type="checkbox" name="restart" value="yes" required> I understand that chats stop for '
                     'about a minute while the server restarts.</label><p><button type="submit">Restart the server'
                     "</button></p></form>")
    return "".join(parts) + "</section>"


def _room_words(row, people):
    """(title, what it is, members as list items) for one room, everything escaped."""
    title = f'<bdi class="wrap">{e(matrix_text(row.get("name")))}</bdi>' if matrix_text(row.get("name")) else "No name"
    members = [m for m in row.get("members") or [] if isinstance(m, dict)]
    items = "".join(f'<li><bdi class="wrap">{e(matrix_text(m.get("name")))}</bdi>{" (admin)" if m.get("admin") else ""}'
                    f'{" (invited)" if m.get("invited") else ""}</li>' for m in members)
    if type(row.get("member_count")) is int and row["member_count"] > len(members):
        items += "<li>and more</li>"
    what = {"haven": "Group made here", "app": "Group made in an app"}.get(row.get("kind"))
    if what is None:
        agents = [people[m["name"]] for m in members if people.get(m.get("name"), {}).get("persona")]
        who = ", ".join(f'{a["persona"]} / {a.get("profile") or "?"}' for a in agents)
        what = f"Chat with the agent {e(who)}" if who else "Chat with an agent"
    elif not members:      # the server then forgets its name and who made it
        what = "Empty room"
    badges = badge("encrypted", "ok") if row.get("encrypted") else badge("not encrypted", "warn")
    if row.get("deleting"):
        badges += " " + badge("being deleted", "warn")
    elif row.get("delete_failed"):
        badges += " " + badge("deletion failed: delete it again", "bad")
    return title, f"{what} {badges}", f"<ul>{items}</ul>" if items else '<p class="hint">Everyone has left.</p>'


def _people(accounts):
    return {row.get("name"): row for row in (accounts or {}).get("accounts") or []}


def _choices(people, leave_out=()):
    return [name for name, row in people.items() if row.get("kind") in ("owner", "person") and row.get("state") == "active"
            and MATRIX_ACCOUNT.fullmatch(str(name)) and name not in leave_out]


def _render_groups(found, accounts, csrf):
    """The Groups part of GET /matrix: every room, and the form for a new group."""
    parts = ['<section aria-labelledby="m-groups"><h2 id="m-groups">Groups</h2>']
    found = found if isinstance(found, dict) else {}
    if found.get("state") != "ok":
        if isinstance(accounts, dict) and accounts.get("state") == found.get("state") != "busy":
            return f'{parts[0]}<p class="empty">Not shown: see the message at the top.</p></section>'
        why = MATRIX_OFF.get(found.get("state")) if found.get("state") != "unavailable" else None
        return f'{parts[0]}<p class="banner" role="alert">{e(why or "The groups could not be read.")}</p></section>'
    people = _people(accounts if isinstance(accounts, dict) and accounts.get("state") == "ok" else None)
    parts.append("<p>Every room on the server. Haven and the server cannot read the messages in an encrypted room.</p>")
    for row in found.get("groups") or []:
        title, what, members = _room_words(row, people)
        room = str(row.get("group"))
        if row.get("kind") in ("haven", "app") and MATRIX_ROOM.fullmatch(room):
            action = f'<a class="button" href="{e(query_link("/matrix/group", id=room))}">Manage</a>'
        else:
            action = '<span class="hint">Managed under Agents, where Remove deletes this chat.</span>'
        parts.append(f'<div class="card"><h3>{title}</h3><p>{what}</p>{members}'
                     f'<p class="hint wrap">{e(room)}</p><p>{action}</p></div>')
    if not found.get("groups"):
        parts.append('<p class="empty">No rooms yet.</p>')
    if found.get("truncated"):
        parts.append('<p class="hint">Not every room is listed.</p>')
    names = _choices(people)
    if names:
        options = "".join(f'<option value="{e(name)}">{e(name)}</option>' for name in names)
        boxes = "".join(f'<label class="check"><input type="checkbox" name="member" value="{e(name)}"> {e(name)}</label>'
                        for name in names)
        parts.append(f'<form method="post" action="/matrix-group-create" class="card"><h3>Make a group</h3>'
                     f'{hidden("csrf", csrf)}<label for="group-name">Group name</label><input id="group-name" name="name" '
                     'required maxlength="100" autocomplete="off"><label for="group-admin">Admin</label>'
                     f'<select id="group-admin" name="admin">{options}</select><fieldset><legend>Members (20 at most, '
                     f"with the admin)</legend>{boxes}</fieldset><p class=\"hint\">The group is private and encrypted. "
                     'Only a person can be in it.</p><p><button type="submit">Make group</button></p></form>')
    return "".join(parts) + "</section>"


def _render_group(domain, row, accounts, csrf, remove=False, nav=(), error=None):
    """GET /matrix/group and /matrix/group-delete: one group made here or in an app."""
    room, name, people = row["group"], matrix_text(row.get("name")), _people(accounts)
    title, what, members = _room_words(row, people)
    fields = hidden("csrf", csrf) + hidden("group", room)
    head = f'<h2 class="wrap">{"Delete " if remove else ""}{title}{"?" if remove else ""}</h2><p>{what}</p>'

    def form(action, body, button, extra="", box="card"):
        return (f'<form method="post" action="/matrix-group-{action}" class="{box}">{fields}{body}'
                f'<p><button type="submit"{extra}>{button}</button></p></form>')

    if row.get("kind") not in ("haven", "app"):
        parts = [head, "<p>That chat belongs to an agent. Manage it under Agents.</p>"]
    elif remove:
        wanted = "group's name" if name else "room ID"
        parts = [head, '<div class="callout warn"><p><strong>This is permanent.</strong> The group and its messages are '
                 "deleted from the server. Phones and apps may keep copies of what they received.</p></div>",
                 form("delete", f'<p>Type the {wanted}: <code class="wrap pre">{e(name or room)}</code></p>'
                      '<label for="typed">Type it here</label><input id="typed" name="typed" required maxlength="255" '
                      'autocomplete="off" autocapitalize="none" spellcheck="false">', "Delete the group",
                      ' class="danger"')]
    else:
        parts = [head, f'<p class="hint wrap">{e(room)}</p>']
        joined = [m for m in row.get("members") or [] if isinstance(m, dict)]
        if not joined:
            parts += [members, "<p>It can only be deleted.</p>"]
        elif row["kind"] == "app":
            parts += [members, "<p>Its members are managed in the app. Here it can only be deleted.</p>"]
        elif not any(m.get("admin") and not m.get("invited") for m in joined):
            parts += [members, '<div class="callout warn"><p><strong>Every admin has left.</strong> Members can no longer '
                      "be changed. The group can only be deleted.</p></div>"]
        else:
            parts.append("<h3>Members</h3><p>A removed person keeps what they already received.</p>")
            for member in joined:
                who = matrix_text(member.get("name"))
                button = ("" if member.get("admin") or people.get(who, {}).get("kind") not in ("owner", "person") else
                          form("member", hidden("remove", who), "Remove", box=""))
                role = " (admin, cannot be removed)" if member.get("admin") else " (invited)" if member.get("invited") else ""
                parts.append(f'<div class="card"><p><bdi class="wrap">{e(who)}</bdi>{role}</p>{button}</div>')
            names = _choices(people, [m.get("name") for m in joined])
            if names:
                options = "".join(f'<option value="{e(n)}">{e(n)}</option>' for n in names)
                parts.append(form("member", '<h3>Add a member</h3><p>They can read messages from now on, not earlier '
                                  'ones.</p><label for="add">Person</label><select id="add" name="add">'
                                  f"{options}</select>", "Add"))
        parts.append(f'<p><a class="button danger" href="{e(query_link("/matrix/group-delete", id=room))}">Delete</a></p>')
    parts.append('<p><a href="/matrix">Back to Matrix</a></p>')
    return page(domain, "Haven admin: Matrix group", banner_html(error) + "".join(parts), heading="Matrix",
                active="matrix", personas=nav)


def _render_matrix_account(domain, row, devices, csrf, once, remove=False, nav=(), error=None):
    """GET /matrix/account and /matrix/account-remove: one person's account."""
    name, owner, state = row["name"], row["kind"] == "owner", row["state"]
    fields = hidden("csrf", csrf) + hidden("account", name)
    title = f'<h2 class="wrap">{"Remove " if remove else ""}{e(name)}{"?" if remove else ""}</h2>'
    back = f'<p><a href="/matrix">Back to Matrix</a></p>'

    def form(action, body, button, extra="", more="", box="card"):
        return (f'<form method="post" action="/matrix-{action}" class="{box}">{fields}{more}{body}'
                f'<p><button type="submit"{extra}>{button}</button></p></form>')

    if row["kind"] not in ("owner", "person") or state == "removed" or (remove and owner):
        why = ("The owner's account cannot be removed." if remove and owner else
               "That account was removed for good." if state == "removed" else
               "That account belongs to a persona. Manage it under Agents.")
        parts = [title, f"<p>{why}</p>", back]
    elif remove:
        parts = [title, '<div class="callout warn"><p><strong>This is permanent.</strong> It signs out every device and '
                 "removes the account. <strong>The name can never be used again.</strong></p></div>",
                 form("account-remove", '<label for="typed">Type the account name to confirm</label>'
                      '<input id="typed" name="typed" required maxlength="32" autocomplete="off" autocapitalize="none" '
                      'spellcheck="false">', "Remove permanently", ' class="danger"'), back]
    else:
        shown = matrix_text(row.get("display_name"))
        parts = [title, f'<p><bdi class="wrap">{e(shown or "-")}</bdi> {badge("owner" if owner else "person", "muted")} '
                 f'{badge(state, "ok" if state == "active" else "warn")}</p>',
                 form("account-update", '<h3>Rename</h3><label for="display">Display name</label><input id="display" '
                      f'name="display_name" required maxlength="100" autocomplete="off" value="{e(shown)}">', "Rename"),
                 form("account-reset", '<h3>Reset the password</h3><div class="callout warn"><p><strong>Every device is '
                      "signed out.</strong> To read old messages again the person needs their recovery key. Haven cannot "
                      f'recover it.</p></div>{_matrix_password_fields("reset-")}', "Reset the password",
                      more=hidden("once", once)),
                 '<h3>Devices</h3>']
        if devices.get("state") != "ok":
            parts.append('<p class="banner" role="alert">The devices could not be read.</p>')
        elif not devices.get("devices"):
            parts.append('<p class="empty">No device is signed in.</p>')
        else:
            for found in devices["devices"]:
                device, seen = found.get("device"), found.get("last_seen")
                label = matrix_text(found.get("name")) or "Unnamed device"
                when = (datetime.datetime.fromtimestamp(seen, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                        if isinstance(seen, int) else "not recorded yet")
                button = (form("device-remove", "", "Sign out", more=hidden("device", device), box="")
                          if isinstance(device, str) else "")
                parts.append(f'<div class="card"><p><bdi class="wrap">{e(label)}</bdi><br><span class="hint">'
                             f"Last used: {e(when)}</span></p>{button}</div>")
            if devices.get("truncated"):
                parts.append('<p class="hint">Not every device is listed.</p>')
            parts.append(form("device-remove", "", "Sign out every device", more=hidden("all", "yes")))
        if owner:
            parts.append('<p class="hint">This is your account: personas answer only to it, so it cannot be disabled '
                         "or removed.</p>")
        else:
            parts.append(form("account-update", "<h3>Access</h3>", "Disable" if state == "active" else "Enable",
                              more=hidden("enabled", "no" if state == "active" else "yes")))
            if state == "active":
                parts.append(form("account-update", "<h3>Owner</h3><p>Personas connected from now on answer only to the "
                                  "owner's account.</p>", "Make this the owner's account", more=hidden("owner", "yes")))
            parts.append(f'<p><a class="button danger" href="{e(query_link("/matrix/account-remove", name=name))}">'
                         "Remove</a></p>")
        parts.append(back)
    return page(domain, "Haven admin: Matrix account", banner_html(error) + "".join(parts), heading="Matrix",
                active="matrix", personas=nav)


def _render_matrix_password(domain, account, password, nav=()):
    """The one page that holds a new password: the answer to a POST, never cached."""
    again = query_link("/matrix/account", name=account)
    if password:
        body = (f'<p><code class="secret code wrap" id="matrix-password" data-secret>{e(password)}</code></p>'
                '<p><button type="button" data-copy="matrix-password" hidden>Copy</button></p>'
                '<p class="hint">Shown once. Copy it now; leaving this page removes it.</p>')
    else:
        body = "<p>The password you typed is set. It is not shown again.</p>"
    return page(domain, "Haven admin: Matrix password", (
        f'<div data-once="{e(again)}"><h2 class="wrap">Password for {e(account)}</h2>{body}'
        f'<p><a href="{e(again)}">Back to {e(account)}</a> <a href="/matrix">Back to Matrix</a></p></div>'),
        heading="Matrix", active="matrix", personas=nav)


def render_matrix(domain, view, phone, error=None, nav=(), admin=""):
    """GET /matrix: every persona's Hermes profiles, the accounts, the server and the phone's QR code.
    `phone` is None for a standard user: the server and accounts are an admin's."""
    state, server, user = phone or ("ok", "", "")
    parts = [banner_html(error)]
    if state != "ok":
        parts.append(f'<p class="banner" role="alert">{e(MATRIX_OFF[state])}</p>')
    parts.append('<section aria-labelledby="m-agents"><h2 id="m-agents">Agents</h2>'
                 '<p>Each line is one Hermes profile. Connect the ones you want to chat with: each gets its own account '
                 'and chat, up to four per persona.</p>')
    personas, truncated = view if view is not None else ([], False)
    rows = []
    for item in personas:
        if item["state"] != "ok":
            rows.append(f'<tr><th scope="row">{e(item["persona"])}</th><td colspan="6" data-label="Profiles">{badge(item["state"], "warn")} '
                        f'{e(MATRIX_UNREAD[item["state"]])}</td></tr>')
            continue
        rows += [matrix_row(item["persona"], row) for row in item["profiles"]]
        if item["truncated"] or not item["profiles"]:
            note = "Not every profile is listed." if item["truncated"] else "No agent yet. Start Hermes once."
            rows.append(f'<tr><th scope="row">{e(item["persona"])}</th><td colspan="6" data-label="Profiles">{e(note)}</td></tr>')
    if rows:
        heads = "".join(f'<th scope="col">{h}</th>' for h in
                        ("Persona", "Profile", "Account", "State", "Chat", "Paired", "Actions"))
        parts.append(f'<table class="personas matrix"><thead><tr>{heads}</tr></thead><tbody>{"".join(rows)}</tbody></table>')
    elif view is not None:
        parts.append('<p class="empty">No agent yet. No persona has Hermes.</p>')
    if truncated:
        parts.append('<p class="hint">Not every persona is listed.</p>')
    parts.append('<p class="hint">"Chat" and "Paired" are what the persona itself reports.</p>'
                 '<div class="callout warn"><p>Profiles of one persona can read each other\'s chats and Matrix keys: they '
                 "share its files. Use another persona to keep secrets apart.</p></div></section>")
    parts.append(admin + render_phone(state, server, user) if phone else "")
    return page(domain, "Haven admin: Matrix", "".join(parts), heading="Matrix", active="matrix", personas=nav)


def restart_box(persona):
    return (f'<label class="check"><input type="checkbox" name="restart" value="yes" required> I understand that '
            f"{e(persona)}'s Hermes restarts, which interrupts its running chats and tasks.</label>")


def render_matrix_form(domain, action, persona, row, others, csrf, nav=(), error=None):
    """GET /matrix/connect, disconnect and remove: one profile, and the box that agrees to the restart."""
    profile, account = row["profile"], row["account"]
    fields = hidden("csrf", csrf) + hidden("persona", persona) + hidden("profile", profile)
    name = f'<code class="wrap">{e(account)}</code>'
    if action == "connect":
        title, button, extra = f"Connect {persona} to Matrix", "Connect", ""
        fields += ('<label for="account">Account name</label>'
                   f'<input id="account" name="account" required maxlength="32" pattern="[a-z][a-z0-9._\\-]{{0,31}}" '
                   f'autocomplete="off" autocapitalize="none" spellcheck="false" value="{e(account or row["suggested"])}"'
                   f'{" readonly" if account else ""}>')
        text = (f'<p>Makes a Matrix account and a private encrypted chat with you for the profile '
                f'<strong class="wrap">{e(profile)}</strong> of <strong>{e(persona)}</strong>.</p>'
                "<p>The first connection of a persona builds Matrix support into its Hermes and can take a long "
                "time, up to an hour on a Raspberry Pi.</p>"
                "<p>A profile without a model key or provider of its own gets the persona's OpenRouter key and "
                "shares its monthly limit.</p>"
                "<p>Profiles of one persona can read each other's chats. A persona can have at most four accounts.</p>")
    elif action == "disconnect":
        title, button, extra = f"Disconnect {account}?", "Disconnect", ""
        text = (f"<p>Signs out and locks {name}. The chat and recovery key are kept, and connecting again needs a new "
                "code.</p>")
    else:
        title, button, extra = f"Remove {account}?", "Remove permanently", ' class="danger"'
        fields += (hidden("account", account) + '<label for="typed">Type the account name to confirm</label>'
                   '<input id="typed" name="typed" required maxlength="32" autocomplete="off" autocapitalize="none" '
                   'spellcheck="false">')
        text = (f"<p><strong>This is permanent.</strong> It deletes {name}, its chat on the server, the files the "
                "persona listed in it and its keys.</p><p>Your phone and other devices may keep copies.</p>"
                "<p>A file the persona never saw stays on the server, encrypted, until it expires.</p>")
    links = "".join(f' <a href="{e(matrix_link("connect", persona, other["profile"]))}" class="wrap">'
                    f'{e(other["profile"])}</a>' for other in others)
    return page(domain, "Haven admin: Matrix", (
        f'{banner_html(error)}<h2 class="wrap">{e(title)}</h2><div class="callout warn">{text}</div>'
        f'<form method="post" action="/matrix-{e(action)}" class="card">{fields}{restart_box(persona)}'
        f'<p><button type="submit"{extra}>{button}</button> <a href="/matrix">Cancel</a></p></form>'
        + (f'<p>Or choose another profile:{links}</p>' if links else "")),
        heading="Matrix", active="matrix", personas=nav)


MATRIX_ONCE_ONLY = ("<p>Pairing is needed once. It lasts through restarts, updates and new phones you verify in Element X. "
                    "You pair again only after disconnecting, restoring from a backup or resetting your Matrix identity.</p>")


def matrix_steps():
    return ('<ol class="steps"><li>Open Element X and accept the invitation to the persona\'s chat.</li>'
            "<li>Press <strong>Show code</strong>.</li>"
            f"<li>Send the code as a message in that chat within 10 minutes.</li></ol>{MATRIX_ONCE_ONLY}")


def render_matrix_code(domain, persona, row, csrf, once, nav=(), error=None):
    """GET /matrix/code: the steps and the button. It shows no code."""
    if persona in getattr(VIEWER, "others", ()):
        return page(domain, "Haven admin: Matrix", (
            f"<p>Only the owner of {e(persona)} can pair a phone with it.</p>"
            '<p><a href="/matrix">Back to Matrix</a></p>'), heading="Matrix", active="matrix", personas=nav)
    fields = (hidden("csrf", csrf) + hidden("persona", persona) + hidden("profile", row["profile"])
              + hidden("once", once))
    if row["pinned"]:
        title, button = "Pairing of", "Pair again"
        intro = ("<p><strong>Paired. No code is needed again.</strong></p>"
                 '<div class="callout warn"><p>Pair again only if you reset your Matrix identity in Element X, or the '
                 "persona no longer answers you. <strong>The chat stops until you send the new code.</strong></p></div>")
        fields += ('<label class="check"><input type="checkbox" name="pair_again" value="yes" required> I understand '
                   "that the chat stops until I send the new code.</label>")
    else:
        title, button, intro = "Pair", "Show code", matrix_steps()
    return page(domain, "Haven admin: Matrix", (
        f'{banner_html(error)}<h2 class="wrap">{title} {e(row["account"])}</h2>{intro}'
        "<p>You send the code yourself: it proves to the persona that the chat server is not posing as you.</p>"
        f'<form method="post" action="/matrix-code">{fields}<p><button type="submit">{button}</button> '
        '<a href="/matrix">Back to Matrix</a></p></form>'), heading="Matrix", active="matrix", personas=nav)


def render_code(domain, persona, row, code, seconds, nav=()):
    """The one page that holds a code: the answer to a POST, never cached, gone when the code expires."""
    again = matrix_link("code", persona, row["profile"])
    return page(domain, "Haven admin: Matrix code", (
        f'<div data-once="{e(again)}"><h2 class="wrap">Code for {e(row["account"])}</h2>'
        f'<p><code class="secret code" id="matrix-code" data-secret>{e(code)}</code></p>'
        '<p><button type="button" data-copy="matrix-code" hidden>Copy</button></p>'
        f'<p>Send it as a message in the persona\'s chat within {e(max(1, seconds // 60))} minutes. It works once.</p>'
        '<p class="hint">Shown once. This page removes it when it expires.</p>'
        f'<p><a href="/matrix">Back to Matrix</a> <a href="{e(again)}">Make another code</a></p></div>'),
        refresh=f"{seconds};url=/matrix", heading="Matrix", active="matrix", personas=nav)


def render_matrix_job(domain, job, nav=()):
    """A connect, disconnect or remove job: fixed words, and what to do next."""
    state = job.get("state")
    persona = job.get("persona") if isinstance(job.get("persona"), str) and PERSONA_NAME.fullmatch(job["persona"]) else ""
    found = job.get("matrix") if isinstance(job.get("matrix"), dict) else {}
    profile = found.get("profile")
    profile = profile if isinstance(profile, str) and MATRIX_PROFILE.fullmatch(profile) else ""
    action = str(job["op"]).rsplit("_", 1)[1]
    tone = {"succeeded": "ok", "running": "warn", "unfinished": "warn"}.get(state, "bad")
    title = MATRIX_JOB_TITLES.get(job["op"])
    account = found.get("account")
    account = account if isinstance(account, str) and MATRIX_ACCOUNT.fullmatch(account) else ""
    heading = f"{title} {account}" if title else f"{action.capitalize()} {persona} {profile}"
    parts = [f'<h2 class="wrap">{e(heading)} {badge(state, tone)}</h2>']
    if job.get("message"):
        role = ' class="banner" role="alert"' if state in ("failed", "unfinished") else ""
        parts.append(f'<p{role}>{e(job["message"])}</p>')
    if state == "running":
        parts.append('<p class="hint">This page refreshes every 2 seconds until the job ends.'
                     + (" The first connection of a persona can take up to an hour. You can leave this page; the job "
                        "goes on." if action == "connect" else "") + "</p>")
    items = "".join(f'<li>{e(step_label(s.get("name")))} {badge(s.get("state"), tone)}</li>'
                    for s in job.get("steps") or [] if isinstance(s, dict))
    parts.append(f'<ul class="steps" aria-label="Steps">{items}</ul>')
    if state == "succeeded" and action == "connect" and persona and profile:
        parts.append(f'<h3>Next</h3>{matrix_steps()}<p><a class="button" href="{e(matrix_link("code", persona, profile))}">'
                     'Show code</a></p>')
    if found.get("error") == "restart_needed" and persona and profile:
        parts.append(f'<p><a class="button" href="{e(matrix_link(action, persona, profile))}">Confirm the restart</a></p>')
    if title and account and job["op"] != "matrix_account_remove":
        parts.append(f'<p><a href="{e(query_link("/matrix/account", name=account))}">Back to {e(account)}</a></p>')
    if job["op"] == "matrix_group_members" and MATRIX_ROOM.fullmatch(str(found.get("group"))):
        parts.append(f'<p><a href="{e(query_link("/matrix/group", id=found["group"]))}">Back to the group</a></p>')
    parts.append('<p><a href="/matrix">Back to Matrix</a></p>')
    return page(domain, "Haven admin: job", "".join(parts), refresh=state == "running", heading="Job",
                active="matrix", personas=nav)


# The agent already masks secret-shaped values in doctor output. This is the
# console's own second pass over every doctor and status string it displays.
_SECRET_ASSIGN = re.compile(
    r"(?i)\b([A-Z0-9_.-]*(?:token|secret|passw(?:or)?d|api[_-]?key|private[_-]?key|"
    r"credential|authorization|cookie|session)[A-Z0-9_.-]*)(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)")
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")
_LONG_SECRETISH = re.compile(r"\b(?=[A-Za-z0-9+/_=-]*[0-9])(?=[A-Za-z0-9+/_=-]*[A-Za-z])[A-Za-z0-9+/_=-]{32,}\b")
_URL_CREDENTIAL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/@]+@")
_PEM_PRIVATE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
COMMIT = re.compile(r"[0-9a-f]{40}")
STATE_TONES = {"ok": "ok", "pass": "ok", "succeeded": "ok", "warn": "warn", "fail": "bad", "failed": "bad",
               "error": "bad", "info": "muted", "unknown": "muted"}
MAX_SHOWN = 400


def mask(value):
    """A displayed string with secret-shaped values masked. Escape the result with e()."""
    text = value if isinstance(value, str) else ""
    text = _PEM_PRIVATE.sub("<redacted>", _URL_CREDENTIAL.sub(lambda m: m.group(1) + "<redacted>@", text))
    text = _BEARER.sub(lambda m: m.group(1) + " <redacted>", text)
    text = _SECRET_ASSIGN.sub(lambda m: m.group(1) + m.group(2) + "<redacted>", text)
    return _LONG_SECRETISH.sub("<redacted>", text)


def shown(value, limit=300):
    return e(mask(value)[:limit])


def count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10**6 else 0


def render_deploy(deploy):
    if not isinstance(deploy, dict):
        return '<p class="empty">Deploy status is not available.</p>'
    state = deploy.get("state") if deploy.get("state") in ("succeeded", "failed") else "unknown"
    if state == "unknown":
        return f'<p>{badge("unknown", "muted")} No deployment result is recorded in the journal.</p>'
    commit = deploy.get("commit") if isinstance(deploy.get("commit"), str) and COMMIT.fullmatch(deploy["commit"]) else None
    return (f'<p>{badge(state, STATE_TONES[state])} commit <code>{e((commit or "unknown")[:12])}</code> '
            f'at {shown(deploy.get("time"), 32)}</p>'
            f'<p class="hint">The result of the last deployment unit.</p>')


def render_backup(backup):
    if not isinstance(backup, dict):
        return '<p class="empty">Backup status is not available.</p>'
    state = backup.get("state") if backup.get("state") in ("ok", "warn", "fail") else "unknown"
    if state == "unknown" and not backup.get("last_success"):
        return f'<p>{badge("unknown", "muted")} No backup result is recorded yet.</p>'
    age = backup.get("age_hours")
    age_text = f" ({count(age)} h ago)" if isinstance(age, int) else ""
    failures, incomplete = count(backup.get("failures_since_success")), count(backup.get("incomplete_since_success"))
    notes = []
    if failures:
        notes.append(f"{failures} failed run(s) since the last success")
    if incomplete:
        notes.append(f"{incomplete} incomplete run(s) since the last success")
    line = (f'<p>{badge(state, STATE_TONES[state])} last success {shown(backup.get("last_success") or "none", 32)}'
            f'{e(age_text)}</p>')
    if backup.get("last_event"):
        line += (f'<p class="hint">Latest event: {shown(backup.get("last_event"), 32)} at '
                 f'{shown(backup.get("last_event_time"), 32)}. {e("; ".join(notes))}</p>')
    return line


def render_doctor(result):
    """Doctor's grouped result: fail, warn, then pass. Every string is masked and escaped."""
    if not isinstance(result, dict) or not isinstance(result.get("groups"), dict):
        return ""
    overall = result.get("overall") if result.get("overall") in ("pass", "warn", "fail") else "error"
    summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
    parts = [f'<h3>Doctor {badge(overall, STATE_TONES[overall])}</h3>',
             f'<p>{count(summary.get("pass"))} passed, {count(summary.get("warn"))} warning(s), '
             f'{count(summary.get("fail"))} failure(s).</p>']
    for level, title in (("fail", "Failures"), ("warn", "Warnings"), ("pass", "Passed")):
        items = [i for i in result["groups"].get(level) or [] if isinstance(i, dict)][:MAX_SHOWN]
        if not items:
            continue
        rows = "".join(f'<li><span class="host">{shown(i.get("section"), 80)}</span> {shown(i.get("text"))}</li>'
                       for i in items)
        tone = {"fail": "bad", "warn": "warn", "pass": "ok"}[level]
        parts.append(f'<details class="callout {tone} doctor-{level}"{"" if level == "pass" else " open"}>'
                     f'<summary>{e(title)} ({len(items)})</summary><ul>{rows}</ul></details>')
    remedies = [r for r in result.get("remedies") or [] if isinstance(r, dict)][:MAX_SHOWN]
    if remedies:
        rows = "".join(f'<li>{shown(r.get("text"))}</li>' for r in remedies)
        parts.append(f'<details open><summary>What to do</summary><ul>{rows}</ul></details>')
    if result.get("truncated"):
        parts.append('<p class="hint">The list was cut short. Run doctor.sh on the host for the rest.</p>')
    parts.append('<p class="hint">Doctor gives diagnostics, not security assurance. This run skipped the R2 checks.</p>')
    return "".join(parts)


def render_system(domain, deploy, backup, csrf, error=None, nav=(), notice=None):
    banner = f'<p class="banner" role="alert">{e(error)}</p>' if error else ""
    if notice:
        banner += f'<p class="callout ok" role="status">{e(notice)}</p>'
    return page(domain, "Haven admin: system health", f"""{banner}
<div class="cards">
<section class="card" aria-labelledby="deploy"><h2 id="deploy">Latest deploy</h2>{render_deploy(deploy)}
<p><a href="/deploy-log">Show the deploy log</a></p></section>
<section class="card" aria-labelledby="backup"><h2 id="backup">Latest backup</h2>{render_backup(backup)}
<p><a href="/backup-run">Start a backup</a></p></section>
</div>
<section class="card" aria-labelledby="doctor"><h2 id="doctor">Doctor</h2>
<form method="post" action="/doctor">{hidden("csrf", csrf)}<button type="submit">Run doctor</button></form>
<p class="hint">Runs doctor.sh on the host, one run at a time. It can take a minute.</p></section>""",
                heading="System health", active="system", personas=nav)


def render_backup_confirm(domain, csrf, nav=()):
    """GET /backup-run: what a manual backup does. Nothing starts until its POST."""
    fields = hidden("csrf", csrf) + hidden("confirm", "yes")
    return page(domain, "Haven admin: confirm", (
        '<h2>Start a backup now?</h2><div class="callout warn">'
        "<p>This starts the same backup the nightly timer runs: it stages a copy of Haven's data, then uploads it "
        "to the encrypted offsite repository. It can take a long time and may briefly pause some services while "
        "the data is copied.</p>"
        "<p>Only one backup runs at a time. If one is already running, or a persona change is in progress, "
        "nothing starts. The result appears under <strong>Latest backup</strong> when the run finishes.</p></div>"
        f'<form method="post" action="/backup-run" class="card">{fields}'
        '<button type="submit">Start a backup</button> <a href="/system">Cancel</a></form>'),
        heading="Confirm", active="system", personas=nav)


def render_deploy_log(domain, log, nav=()):
    """The redacted deploy log tail. Every line is masked again here and escaped; nothing is stored."""
    sha = log.get("sha") if isinstance(log, dict) and isinstance(log.get("sha"), str) else ""
    lines = [mask(line)[:500] for line in (log.get("lines") if isinstance(log, dict) else None) or []
             if isinstance(line, str)][-MAX_SHOWN:]
    cut = ' The log is cut to its last lines; the whole file stays on the host.' if isinstance(log, dict) and log.get("truncated") else ""
    shown_sha = e(sha[:12]) if COMMIT.fullmatch(sha) else "unknown"
    body = (f'<pre aria-label="Deploy log">{e(chr(10).join(lines))}</pre>' if lines
            else '<p class="empty">The log is empty.</p>')
    return page(domain, "Haven admin: deploy log", (
        f'<h2>Deploy log for <code>{shown_sha}</code></h2>{body}'
        f'<p class="hint">The last lines of the run log, with secret-shaped values masked (best effort). '
        f'Nothing is stored.{e(cut)}</p><p><a href="/system">Back to system health</a></p>'),
        heading="Deploy log", active="system", personas=nav)


# --------------------------------------------------------------------------
# Status page (#440). The data is the status service's own redacted JSON, read
# once per page load. It is untrusted input: every value is type-checked,
# capped, masked by mask() and escaped.
# --------------------------------------------------------------------------
STATUS_BANNER = {
    "ok": "All systems operational",
    "warn": "Running, but some checks need attention",
    "fail": "Something is broken: see the failures below",
}
MAX_ROWS = 50
MAX_LINES = 40
MAX_LOGS = 10
MAX_ERRORS = 25
STATUS_UNAVAILABLE = "Status unavailable"


class StatusError(Exception):
    """The status service could not give a usable answer. The message is a fixed reason."""


def status_call(target, method, path):
    """One request to the status service. Returns (HTTP status, content type, body bytes) or raises StatusError."""
    try:
        conn = http.client.HTTPConnection(target[0], target[1], timeout=STATUS_TIMEOUT)
        try:
            conn.request(method, path, body=b"" if method == "POST" else None,
                         headers={"Accept": "application/json, text/plain", "Connection": "close"})
            response = conn.getresponse()
            body = response.read(MAX_STATUS + 1)
            kind = (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
            code = response.status
        finally:
            conn.close()
    except (TimeoutError, socket.timeout):
        raise StatusError("The status service did not answer in time.") from None
    except (OSError, http.client.HTTPException):
        raise StatusError("The status service could not be reached.") from None
    if len(body) > MAX_STATUS:
        raise StatusError("The status service sent too much data.")
    if code != 200:
        raise StatusError(f"The status service answered HTTP {code if 100 <= code <= 599 else 0}.")
    return code, kind, body


def status_rows(items):
    """Service, check or job rows: a state, a name and its detail. Only dicts count, and only the first MAX_ROWS."""
    rows = []
    for item in (items if isinstance(items, list) else [])[:MAX_ROWS]:
        if not isinstance(item, dict):
            continue
        # "info" is a plain fact, such as Matrix being off: neither a fault nor unknown.
        state = item.get("state") if item.get("state") in ("ok", "warn", "fail", "info") else "unknown"
        hint = shown(item.get("hint"), 300) if isinstance(item.get("hint"), str) and item["hint"] else ""
        rows.append(f'<li class="row">{badge(state, STATE_TONES[state])} <strong>{shown(item.get("name"), 80)}</strong> '
                    f'<span class="detail">{shown(item.get("detail"), 300)}</span>'
                    + (f' <span class="hint">{hint}</span>' if hint else "") + "</li>")
    return rows


def read_status(target):
    """Fetch /status/full and return (clean dict, None) or (None, reason). Never raises."""
    try:
        _, kind, body = status_call(target, "GET", "/status/full")
        if kind != "application/json":
            raise StatusError("The status service sent an invalid response.")
        data = json.loads(body.decode("utf-8"))
    except StatusError as failure:
        return None, str(failure)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, "The status service sent an invalid response."
    if not isinstance(data, dict) or data.get("overall") not in ("ok", "warn", "fail"):
        return None, "The status service sent an invalid response."
    return data, None


def render_status_data(data, csrf):
    """The status service's sections, in the order the old status page shows them."""
    overall = data["overall"]
    out = [f'<p class="banner status-{overall}" role="status">{badge(overall, STATE_TONES[overall])} '
           f'{e(STATUS_BANNER[overall])}</p>',
           f'<p class="hint">Generated {shown(data.get("generated"), 40)}. '
           '<a href="/status">Refresh</a></p>']
    for key, title in (("services", "Services"), ("checks", "System checks"), ("jobs", "Scheduled jobs: last run")):
        rows = status_rows(data.get(key))
        out.append(f'<section aria-labelledby="s-{key}"><h2 id="s-{key}">{e(title)}</h2>'
                   + (f'<ul class="rows">{"".join(rows)}</ul>' if rows else '<p class="empty">None reported.</p>')
                   + ("<p class=\"hint\">Parsed from the structured event logs written by backup.sh and install.sh.</p>"
                      if key == "jobs" else "") + "</section>")
    errors = [x for x in (data.get("errors") if isinstance(data.get("errors"), list) else [])
              if isinstance(x, dict)][-MAX_ERRORS:]
    lines = "".join(f'[{shown(x.get("source"), 40)}] {shown(x.get("line"), 400)}\n' for x in errors)
    out.append('<section aria-labelledby="s-errors"><h2 id="s-errors">Recent errors</h2>'
               + (f"<pre>{lines}</pre>" if lines else '<p class="empty">No errors detected in recent logs.</p>')
               + '<p class="hint">Filtered from recent log lines of each service.</p></section>')
    logs = data.get("logs") if isinstance(data.get("logs"), dict) else {}
    tails = []
    for name, entries in list(logs.items())[:MAX_LOGS]:
        entries = [x for x in (entries if isinstance(entries, list) else [])][-MAX_LINES:]
        text = "\n".join(mask(x)[:400] for x in entries if isinstance(x, str))
        tails.append(f'<details><summary>{shown(name, 40)}: last {MAX_LINES} lines</summary>'
                     f'<pre>{e(text) or "(no output)"}</pre></details>')
    out.append('<section aria-labelledby="s-logs"><h2 id="s-logs">Log tails</h2>'
               + ("".join(tails) or '<p class="empty">No log tails reported.</p>') + "</section>")
    out.append('<section aria-labelledby="s-diag"><h2 id="s-diag">Diagnostics</h2>'
               '<p>Download a shareable bundle of the status above, recent errors and log tails. '
               'It contains no credentials or chat content.</p>'
               f'<form method="post" action="/diagnostic">{hidden("csrf", csrf)}'
               '<button type="submit">Download diagnostic bundle</button></form></section>')
    return "".join(out)


# --------------------------------------------------------------------------
# Secrets (ADR-0014, #571). Names, states and dates only: no value is ever on a page.
# --------------------------------------------------------------------------

def day_text(epoch):
    return time.strftime("%Y-%m-%d", time.gmtime(epoch)) if isinstance(epoch, int) and not isinstance(epoch, bool) \
        and 0 < epoch < 4102444800 else "-"


PERSONA_KEY_NAME = re.compile(r"openrouter-persona-[a-z][a-z0-9-]{0,25}")
CANVAS_KEY_NAME = re.compile(r"openrouter-canvas-[a-z][a-z0-9-]{0,25}")


def _hermes_owns(name, item):
    return name == MANAGEMENT_SECRET or bool(PERSONA_KEY_NAME.fullmatch(name))


def _canvas_owns(name, item):
    return bool(CANVAS_KEY_NAME.fullmatch(name))


def _runpod_owns(name, item):
    return name == RUNPOD_SECRET


def _github_owns(name, item):
    return bool(GITHUB_KEY_NAME.fullmatch(name))


def _tracked_owns(name, item):
    # A reminder is the only kind of key with an owner-given date and no Haven-held value.
    return isinstance(item, dict) and item.get("date") is not None


# Secret sections (#595). THE ONE PLACE TO ADD THE NEXT KIND OF SECRET: add one entry here (name, heading, help
# text, where it is used, what rotating it does, which secret names it owns, and a "render" function that takes
# (result, csrf) and returns that section's own controls) plus the agent and tool operations it needs. "owns" is
# asked with a secret's name and its Keys to renew row; the first section that owns a name takes it, and a name
# nobody owns is listed under Other. A section with no keys is hidden unless "always" is set (its form is the only
# way to add the first key). This is data about the page only: it grants nothing, and no value is ever in it.
ROTATE_BY_HAND = (
    '<div class="callout warn"><p><strong>Haven cannot replace these. Do them yourself:</strong></p><ul>'
    '<li><strong>OpenRouter management key:</strong> make a new one at OpenRouter, paste it on the Secrets page, then delete the old one.</li>'
    '<li><strong>Cloudflare management token:</strong> make a new one at Cloudflare, run '
    '<code>sudo python3 -IB /opt/haven/scripts/haven-secrets.py set-management cloudflare</code> on the host, then delete the old one.</li>'
    '<li><strong>RunPod key and GitHub tokens:</strong> make new ones, paste them on the Secrets page, then delete the old ones. '
    'The RunPod pod template has its own copy of the RunPod key: replace it there before you delete the old one.</li>'
    '<li><strong>Keys you typed into an app yourself</strong>, the Haven sign-in password, SSH keys and Tailscale keys.</li></ul>'
    '<p>The password that encrypts the backups is never changed.</p></div>')


def render_rotate_all(domain, csrf, nav=()):
    """GET /rotate-all: what an emergency rotation does and does not do. Nothing starts until its POST."""
    return page(domain, "Haven admin: confirm", (
        '<h2>Rotate everything?</h2><div class="callout warn">'
        '<p>For an emergency, such as a key that leaked. Haven replaces every key it can make itself: each persona\'s Hermes and '
        'Canvas model key, the DNS key and the backup key. It then starts a backup, because the old backup key works until a '
        'complete backup has used the new one.</p>'
        '<p>Each running Hermes restarts. If one key fails, its old key stays in use and the others still rotate.</p>'
        '<p><strong>If the Pi or a management key may be compromised, replace the two management keys below first.</strong> '
        'Someone who holds one can make new keys again. Rotating does not remove an intruder.</p></div>'
        f'{ROTATE_BY_HAND}<form method="post" action="/rotate-all" class="card">{hidden("csrf", csrf)}'
        f'<label for="phrase">Type <strong>{ROTATE_ALL_PHRASE}</strong> to confirm</label>'
        '<input id="phrase" name="phrase" required autocomplete="off" autocapitalize="none" spellcheck="false">'
        '<button type="submit" class="danger">Rotate everything</button> <a href="/secrets">Cancel</a></form>'),
        heading="Confirm", active="secrets", personas=nav)


CHECK_FINDINGS = {
    "shared": ("bad", "The same key is in more than one persona. A leak from one exposes them all: give each its own."),
    "infrastructure": ("bad", "One of Haven's own keys is inside a persona. Remove it there, then replace it."),
    "changed": ("warn", "This is not the key Haven manages. Its next rotation will stop until you take it over."),
    "unreadable": ("warn", "This could not be read, so it was not checked."),
}


def render_key_check(check):
    """The key health check: its button, and the last answer if one was asked for."""
    out = ""
    if check is not None:
        items = check.get("findings") if isinstance(check, dict) and isinstance(check.get("findings"), list) else None
        if items is None or any(not isinstance(i, dict) or i.get("code") not in CHECK_FINDINGS for i in items):
            out = '<p class="banner" role="alert">The keys could not be checked.</p>'
        elif not items:
            out = (f'<p class="callout ok" role="status">No problem found. Compared {count(check.get("keys"))} keys in '
                   f'{count(check.get("personas"))} personas.</p>')
        else:
            rows = "".join(
                f'<li class="renew"><strong>{e(i.get("name"))}</strong> {badge(i["code"], CHECK_FINDINGS[i["code"]][0])}'
                f'<span class="meta">{e(", ".join(n for n in i.get("personas") or [] if isinstance(n, str)) or "Haven")}. '
                f'{e(CHECK_FINDINGS[i["code"]][1])}</span></li>' for i in items)
            out = f'<ul class="rows" role="status">{rows}</ul>'
    return ('<section aria-labelledby="s-check"><h2 id="s-check">Compare persona keys</h2>'
            '<p class="hint">This does not ask a provider whether a key works. It checks that no two personas hold the same key, that none holds one of Haven\'s own keys, and that '
            'managed keys were not changed. It reads each persona\'s Hermes env files; keys saved inside other apps are not '
            f'checked. Doctor runs the same check.</p>{out}<form method="get" action="/secrets"><input type="hidden" name="check" value="1">'
            '<button type="submit">Compare keys: Check now</button></form>'
            '<p><a class="button danger" href="/rotate-all">Rotate everything (emergency)</a></p></section>')


# Key health (#651). The rows are the agent's `keys` list; every field is checked again here.
KEY_HANDLING = {"rotated": "Rotated by Haven", "pasted": "Pasted here", "reminder": "Haven does not hold this key"}
KEY_HEALTH = ("works", "rejected", "provider unreachable", "cannot be checked", "not set up", None)
KEY_TEXT = re.compile(r"[A-Za-z0-9 _'().,:/-]{1,80}")
# Fixed reminder text for the keys used elsewhere, within the rules for a reminder's use.
REMINDER_USES = {"tailscale-auth-key": "Tailscale auth key in the RunPod pod template",
                 "pr-update-token": "GitHub Actions PR update token"}
HOST_TOOL = "sudo python3 -IB /opt/haven/scripts/haven-secrets.py "
# What to do about a key that is not set up: words, then a host command if setup stays there.
NEXT_STEPS = {
    MANAGEMENT_SECRET: ("Paste it in the form below.", ""),
    RUNPOD_SECRET: ("Paste it in the form below.", ""),
    "cloudflare-management": ("Set it up on the host: name the account and zone, then store the token.",
                              "cloudflare-target ACCOUNT_ID ZONE_ID, then set-management cloudflare"),
    "cloudflare-dns": ("After the management token is set up, run its first rotation on the host.", "rotate-dns --take-over"),
    "cloudflare-r2": ("After the management token is set up, run its first rotation on the host.", "rotate-r2 --take-over"),
}


def key_list(result):
    """The key rows, or None when they are missing or anything in them is not as expected."""
    rows = result.get("keys") if isinstance(result, dict) else None
    if not isinstance(rows, list) or not 0 < len(rows) <= 300:
        return None
    for row in rows:
        if not isinstance(row, dict):
            return None
        name, health, date = row.get("name"), row.get("health"), row.get("date")
        persona, reminder, checked = row.get("persona"), row.get("reminder"), row.get("checked")
        if not (isinstance(name, str) and (REMINDER_NAME.fullmatch(name) or PERSONA_KEY_NAME.fullmatch(name)
                                           or CANVAS_KEY_NAME.fullmatch(name) or GITHUB_KEY_NAME.fullmatch(name))
                and health in KEY_HEALTH and row.get("handling") in tuple(KEY_HANDLING)
                and all(isinstance(row.get(k), str) and KEY_TEXT.fullmatch(row[k]) for k in ("credential", "provider", "used"))
                and all(isinstance(row.get(k), bool) for k in ("required", "unreachable", "disabled", "stale"))
                and (persona is None or (isinstance(persona, str) and PERSONA_NAME.fullmatch(persona)))
                and (reminder is None or (isinstance(reminder, str) and REMINDER_NAME.fullmatch(reminder)))
                and (checked is None or day_text(checked) != "-")
                and (checked is not None or health not in ("works", "rejected"))
                and (row["handling"] != "reminder" or health in ("cannot be checked", "not set up"))
                and (date is None or (isinstance(date, str) and REMINDER_DATE.fullmatch(date)))):
            return None
    return rows


def key_state(row):
    """(word, tone) for one key. Old or unanswered never reads as current."""
    if row["handling"] == "reminder":
        return ("Not set up", "muted") if row["health"] == "not set up" else ("Reminder only", "muted")
    if row["disabled"]:
        return "Disabled", "muted"
    if row["health"] == "rejected":
        return "Rejected", "bad"
    if row["health"] == "works":
        return ("Out of date", "warn") if row["stale"] else \
            ("No answer last time", "warn") if row["unreachable"] else ("Works", "ok")
    return {"provider unreachable": ("Provider unreachable", "warn"), "cannot be checked": ("Cannot be checked", "warn"),
            "not set up": ("Not set up", "muted"), None: ("Not checked yet", "warn")}[row["health"]]


def due_keys(result):
    """{name: (label, tone)} for every Keys to renew entry that needs action now or soon."""
    due = {}
    for item in result.get("keys_to_renew") or []:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) \
                or item.get("state") not in ("expired", "renew_now", "renew_soon"):
            continue
        if item.get("repeat") is True:
            if item["state"] != "renew_soon":
                due[item["name"]] = ("Check due", "warn")
            continue
        reason = item.get("reason")
        label, tone = RENEW_STATES[item["state"]]
        due[item["name"]] = (reason.capitalize(), "bad") if reason in RENEW_REASONS else (label, tone)
    return due


def key_due(row, due):
    return None if row["health"] == "rejected" else due.get(row["name"]) or due.get(row["reminder"])


def next_step(row, csrf):
    name = row["name"]
    if row["handling"] == "reminder":
        use = REMINDER_USES.get(name)
        if not use:
            return ""
        return (f'<form method="post" action="/key-reminder" autocomplete="off">{hidden("csrf", csrf)}'
                f'{hidden("name", name)}{hidden("use", use)}<label for="rd-{e(name)}">When does it expire? (YYYY-MM-DD)</label>'
                f'<input id="rd-{e(name)}" name="date" required maxlength="10" pattern="20[2-9][0-9]-[01][0-9]-[0-3][0-9]">'
                '<button type="submit">Save date</button></form>')
    if name.startswith("openrouter-persona-"):
        text, command = "Use Manage this key or create a key below (needs the management key).", ""
    elif name.startswith("openrouter-canvas-"):
        text, command = "Use Create a key below (needs the management key).", ""
    elif name.startswith("github-persona-"):
        text, command = "Optional. To give this persona GitHub access, paste a token in the form below.", ""
    else:
        text, command = NEXT_STEPS.get(name, ("", ""))
    shown_command = " <code>" + e(HOST_TOOL + command) + "</code>" if command else ""
    return f'<span class="meta">Next: {e(text)}{shown_command}</span>' if text else ""


def key_item(row, due, reminders, csrf):
    """One key's row in its section."""
    word, tone = key_state(row)
    marks = [badge(word, tone)]
    if key_due(row, due):
        marks.append(badge(*key_due(row, due)))
    who = f'{row["persona"]}: ' if row["persona"] else ""
    facts = [KEY_HANDLING[row["handling"]]]
    absent = row["health"] == "not set up"
    if row["handling"] != "reminder" and not absent:
        facts.append(f'Last checked: {day_text(row["checked"]) if row["checked"] is not None else "never"}')
        if row["stale"]:
            facts.append("that is more than 3 days ago, run Test all keys")
        if row["unreachable"]:
            facts.append("the latest try got no answer")
    if row["date"]:
        facts.append(f'Expires: {row["date"]}')
    elif not absent:
        facts.append("No expiry date")
    if row["reminder"] and row["reminder"] != row["name"]:
        facts.append(f'Date from reminder {row["reminder"]}')
    buttons = "".join(reminder_buttons(r, csrf, "Remove this date") for r in reminders if r["name"] == row["reminder"])
    make = "" if row["health"] != "rejected" and not key_due(row, due) else \
        "".join(f' <a href="{e(link)}" target="_blank" rel="noopener noreferrer">Make a new key</a>'
                for link in [row.get("link")] if isinstance(link, str) and link in RENEW_LINKS)
    return (f'<li class="renew key" id="k-{e(row["name"])}"><strong>{e(row["name"])}</strong> {" ".join(marks)}'
            f'<span class="meta">{e(who + row["credential"])}. Used by: {e(row["used"])}.</span>'
            f'<span class="meta">{e("; ".join(facts))}.{make}</span>'
            # A reminder that is due gets its date form back, to enter the new key's date.
            f'{next_step(row, csrf) if absent or (row["reminder"] == row["name"] and key_due(row, due)) else ""}{buttons}</li>')


def render_key_health(result, csrf):
    """The summary at the top: counts, then every problem, worst first, each linking to its row."""
    rows = key_list(result)
    if rows is None:
        body = ('<p class="banner" role="alert">Key health is unavailable. This does not mean that the keys work.</p>')
    else:
        due = due_keys(result)
        states = {row["name"]: key_state(row) for row in rows}
        counts = (("working", "ok", sum(1 for s in states.values() if s[0] == "Works")),
                  ("rejected", "bad", sum(1 for s in states.values() if s[0] == "Rejected")))
        names = {n for row in rows for n in (row["name"], row["reminder"])}
        others = [r for r in dated_reminders(result) if r["name"] in due and r["name"] not in names]
        renew = sum(1 for row in rows if key_due(row, due)) + len(others)
        absent = sum(1 for row in rows if row["health"] == "not set up")
        counts += (("to renew", "warn", renew), ("not set up", "muted", absent))
        problems = []      # (order, name, marks)
        for row in rows:
            word, tone = states[row["name"]]
            marks = [] if word in ("Works", "Reminder only", "Disabled") else [(word, tone)]
            if key_due(row, due):
                marks.append(key_due(row, due))
            if word == "Not set up" and not row["required"] and not key_due(row, due):
                continue        # optional: counted above and listed in its section, but no problem
            if marks:
                order = 0 if word == "Rejected" else 1 if key_due(row, due) else 3 if word == "Not set up" else 2
                problems.append((order, row["name"], marks))
        problems += [(1, r["name"], [due[r["name"]]]) for r in others]
        items = "".join(f'<li class="renew"><a href="#k-{e(name)}">{e(name)}</a> '
                        f'{" ".join(badge(*mark) for mark in marks)}</li>' for _, name, marks in sorted(problems, key=lambda p: p[:2]))
        body = ('<p class="chips">' + "".join(badge(f"{number} {label}", tone if number else "muted")
                                             for label, tone, number in counts) + '</p>'
                + (f'<ul class="rows">{items}</ul>' if items else
                   '<p class="callout ok" role="status">No problem found.</p>'))
    return (f'<section aria-labelledby="s-health"><h2 id="s-health">Key health</h2>{body}'
            f'<form method="post" action="/test-keys">{hidden("csrf", csrf)}<button type="submit">Test all keys</button></form>'
            '<p class="hint">Asks each key\'s own provider, read-only, whether it still works. Haven also does this once a day. '
            'It can take a minute. Haven does not see keys you typed into an app\'s own settings, except the Canvas key '
            'it manages.</p></section>')


SECTIONS = ()  # filled in below, after the render functions the entries point at
OTHER_SECTION = {"id": "other", "title": "Other",
                 "help": "Keys that belong to no section above. They are listed so none is hidden; Haven has no controls for them."}


def section_for(name, item=None):
    for section in SECTIONS:
        if section["owns"](name, item):
            return section
    return OTHER_SECTION


def renew_rows(items):
    """Keys to renew: one row per key, every field checked again. A bad row is skipped."""
    rows = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("state") not in RENEW_STATES:
            continue
        name = item.get("name")
        if not isinstance(name, str) or not (REMINDER_NAME.fullmatch(name) or PERSONA_KEY_NAME.fullmatch(name)
                                             or CANVAS_KEY_NAME.fullmatch(name) or GITHUB_KEY_NAME.fullmatch(name)):
            continue
        label, tone = RENEW_STATES[item["state"]]
        if item.get("repeat") is True:      # a check that comes back, not a key to replace
            label, tone = ("Check due", "warn") if item["state"] in ("expired", "renew_now") else ("OK", "ok")
        use = item.get("use") if isinstance(item.get("use"), str) and len(item["use"]) <= 100 else ""
        days, date = item.get("days"), item.get("date")
        has_days = isinstance(days, int) and not isinstance(days, bool)
        left = f"{days} days left" if has_days and days >= 0 else f"{-days} days ago" if has_days else \
            item["reason"] if item.get("reason") in RENEW_REASONS else ""
        link = item.get("link") if isinstance(item.get("link"), str) and item["link"] in RENEW_LINKS else None
        stale = ' <span class="badge warn">date not refreshed for 3 days</span>' if item.get("stale") is True else ""
        where = (f'<a href="{e(link)}" target="_blank" rel="noopener noreferrer">Make a new key</a>' if link else "")
        when = date if isinstance(date, str) and REMINDER_DATE.fullmatch(date) else "no date set"
        note = item.get("note") if item.get("note") in RENEW_NOTES else ""
        if note == "never expires":
            when = ""
        detail = "; ".join(part for part in (use, when, left, note) if part)
        rows.append(f'<li class="renew"><strong>{e(name)}</strong> {badge(label, tone)}{stale}'
                    f'<span class="meta">Section: {e(section_for(name, item)["title"])}. {e(detail)} {where}</span></li>')
    return rows


def render_keys_to_renew(result, heading_id="s-renew"):
    """The Keys to renew section (Status page and Secrets page). A failed read says so, never shows nothing."""
    if not isinstance(result, dict) or not isinstance(result.get("keys_to_renew"), list):
        body = '<p class="hint warn">Key dates are unavailable: the admin agent did not answer.</p>'
    else:
        rows = renew_rows(result["keys_to_renew"])
        body = (f'<ul class="rows">{"".join(rows)}</ul>' if rows else
                '<p class="empty">No keys are tracked yet. Store the management key or add a tracked key on '
                '<a href="/secrets">Secrets</a>.</p>')
    if isinstance(result, dict) and key_list(result) is None:
        body = ('<p class="hint warn">Key health is unavailable, so a rejected key may be missing from this list.</p>'
                + body)
    return (f'<section aria-labelledby="{heading_id}"><h2 id="{heading_id}">Keys to renew</h2>{body}'
            '<p class="hint">Every key Haven does not rotate, soonest first. A failed or overdue automatic '
            'rotation shows here too. Dates come from OpenRouter where it reports one, otherwise from you; no date is shown as a warning, never as OK.</p></section>')


def secret_row(item, csrf):
    persona = item.get("persona")
    canvas = item.get("kind") == "canvas"
    name = f"openrouter-{'canvas' if canvas else 'persona'}-{persona}"
    field = f"C-{persona}" if canvas else persona      # one persona may have a row in both sections; names are lowercase
    rotated, nxt = day_text(item.get("rotated")), day_text(item.get("next"))
    auto = item.get("auto") is True
    result = item.get("result") if isinstance(item.get("result"), str) and len(item["result"]) <= 60 else "-"
    state = item.get("state") if item.get("state") in ("active", "disabled", "deleting") else "stored"
    fields = hidden("csrf", csrf) + hidden("persona", persona) + (hidden("target", "canvas") if canvas else "")
    rotate = ""
    if state == "active":
        rotate = (f'<form method="post" action="/secret-rotate">{fields}{hidden("mode", "rotate")}'
                  '<label class="check"><input type="checkbox" name="take_over" value="yes"> Replace a value that was changed '
                  'outside Haven</label><button type="submit">Rotate now</button></form>')
    interval, hour = item.get("interval_days"), item.get("hour")
    limit = item.get("limit")
    schedule = (f'<form method="post" action="/secret-policy" autocomplete="off">{fields}'
                f'<label for="d-{e(field)}">Days between rotations</label>'
                f'<input id="d-{e(field)}" name="interval_days" inputmode="numeric" pattern="[0-9]{{1,3}}" placeholder="{e(count(interval))}">'
                f'<label for="h-{e(field)}">Hour (UTC)</label>'
                f'<input id="h-{e(field)}" name="hour" inputmode="numeric" pattern="[0-9]{{1,2}}" placeholder="{e(count(hour))}">'
                f'<label for="l-{e(field)}">Monthly limit (USD), applied at the next rotation</label>'
                f'<input id="l-{e(field)}" name="limit" inputmode="numeric" pattern="[0-9]{{1,3}}" placeholder="{e(count(limit))}">'
                f'<label for="a-{e(field)}">Automatic rotation</label>'
                f'<select id="a-{e(field)}" name="auto"><option value="">Keep ({"on" if auto else "off"})</option>'
                '<option value="on">On</option><option value="off">Off</option></select>'
                '<button type="submit">Save schedule</button></form>')
    return (f'<tr><th scope="row">{e(name)}</th><td data-label="Provider">OpenRouter</td>'
            f'<td data-label="Where used">{e(persona)}: {"Canvas" if canvas else "Hermes"}</td>'
            f'<td data-label="Last rotation">{e(rotated)}</td>'
            f'<td data-label="Next rotation">{e(nxt if auto else "off")}</td>'
            f'<td data-label="Last result">{e(result)} {badge(state, {"active": "ok", "disabled": "muted"}.get(state, "warn"))}'
            f'{" " + badge("pending", "warn") if item.get("pending") is True else ""}</td>'
            f'<td data-label="Actions">{rotate}<details><summary>Schedule</summary>{schedule}</details></td></tr>')


KEY_TABLE = ('<table class="personas"><thead><tr><th scope="col">Name</th><th scope="col">Provider</th>'
             '<th scope="col">Where used</th><th scope="col">Last rotation</th><th scope="col">Next rotation</th>'
             '<th scope="col">Last result</th><th scope="col">Actions</th></tr></thead><tbody>{}</tbody></table>')


def render_canvas_section(result, csrf):
    """Model keys (Canvas), #600: each persona's own key inside Agent Canvas. Hidden when no persona has Canvas."""
    managed = [i for i in result.get("secrets") or [] if isinstance(i, dict) and i.get("kind") == "canvas"
               and isinstance(i.get("persona"), str) and PERSONA_NAME.fullmatch(i["persona"])]
    unmanaged = [n for n in result.get("unmanaged_canvas") or [] if isinstance(n, str) and PERSONA_NAME.fullmatch(n)]
    if not managed and not unmanaged:
        return ""
    make = "".join(
        f'<li><strong>{e(n)}</strong> has no key from Haven. '
        f'<form method="post" action="/secret-rotate">{hidden("csrf", csrf)}{hidden("persona", n)}{hidden("mode", "create")}'
        f'{hidden("target", "canvas")}<label class="check"><input type="checkbox" name="take_over" value="yes"> Replace the key '
        'of a "Haven OpenRouter" connection that is already there</label><button type="submit">Create a key</button></form></li>'
        for n in unmanaged)
    return ('<p class="hint"><strong>Before you rotate:</strong> a conversation that already exists in Canvas keeps its old key '
            'and stops working when that key is deleted. Pick its model again in that conversation to give it the new key. '
            'New conversations get the new key. This is also true for automatic rotation. Haven does not rotate while a '
            'conversation is running or Canvas is stopped; it tries again later.</p>'
            + (KEY_TABLE.format("".join(secret_row(i, csrf) for i in managed)) if managed else '')
            + (f'<ul class="actions">{make}</ul>' if make else "")
            + '<p class="hint"><strong>Do this once in Canvas:</strong> open Settings, then LLM. Add or edit an LLM profile, set '
            'Provider connection to "Haven OpenRouter", choose the model and make the profile active. Haven never changes your '
            'model or a profile with a key you typed. Then delete the old hand-made key at OpenRouter yourself. '
            'No value is ever shown here.</p>')


def render_hermes_section(result, csrf):
    """Model keys (Hermes): the management key, the persona keys and Manage this key."""
    items = [i for i in result.get("secrets") or [] if isinstance(i, dict)]
    managed = [i for i in items if i.get("kind") == "persona" and isinstance(i.get("persona"), str)
               and PERSONA_NAME.fullmatch(i["persona"])]
    management = result.get("management") is True
    unmanaged = [n for n in result.get("unmanaged") or [] if isinstance(n, str) and PERSONA_NAME.fullmatch(n)]
    paste = (f'<form method="post" action="/secret-set" class="panel" autocomplete="off">{hidden("csrf", csrf)}'
             f'{hidden("secret", MANAGEMENT_SECRET)}'
             f'<p><strong>OpenRouter management key</strong> {badge("stored" if management else "not stored", "ok" if management else "warn")}</p>'
             '<label for="mk">Paste a management key</label>'
             '<input id="mk" name="value" type="password" required maxlength="220" autocomplete="new-password" '
             'autocapitalize="none" spellcheck="false">'
             '<label for="mk2">Paste it again</label>'
             '<input id="mk2" name="again" type="password" required maxlength="220" autocomplete="new-password" '
             'autocapitalize="none" spellcheck="false">'
             '<p class="hint">It is tested at OpenRouter, then stored encrypted on the Pi. This console cannot show it again: '
             'there is no reveal. This page holds the key in memory while it forwards it, so a compromised console could capture it '
             'as you paste; the command line prompt (<code>haven-secrets.py set-management openrouter</code>) avoids that. '
             'Keep a copy in your password manager. Pasting a new one replaces the old.</p>'
             '<button type="submit">Test and store</button></form>')
    table = ("".join(secret_row(i, csrf) for i in managed))
    keys = (KEY_TABLE.format(table)
            if managed else '<p class="empty">No persona has a managed key yet.</p>')
    manage = "".join(
        f'<li><strong>{e(n)}</strong> has a hand-entered key. '
        f'<form method="post" action="/secret-rotate">{hidden("csrf", csrf)}{hidden("persona", n)}{hidden("mode", "create")}'
        f'{hidden("take_over", "yes")}<button type="submit">Manage this key</button></form></li>' for n in unmanaged)
    manage = ('<div><h3 id="s-manage">Manage this key</h3>'
              '<p class="hint">Makes a key Haven owns, with a monthly limit, and replaces the hand-entered one in the persona\'s '
              'Hermes env file, then restarts only that persona\'s Hermes. Haven cannot delete the old hand-made key: delete it '
              f'at OpenRouter yourself.</p><ul class="actions">{manage}</ul></div>') if unmanaged else ""
    return ('<h3 id="s-mgmt">Management key</h3>' + paste + '<h3 id="s-keys">Persona keys</h3>' + keys +
            '<p class="hint">Rotation restarts the persona\'s Hermes, which ends whatever it is doing. The old key works '
            'until the new one is tested and in use. No value is ever shown here.</p>' + manage)


CLOUDFLARE_NAMES = {"cloudflare-dns": "dns", "cloudflare-r2": "r2", "cloudflare-management": None}


def render_cloudflare_section(result, csrf):
    """Cloudflare keys (#622): always three rows, so a key that is missing says so. No value, account, zone or bucket."""
    held = {i["name"]: i for i in result.get("secrets") or [] if isinstance(i, dict) and i.get("kind") == "cloudflare"
            and isinstance(i.get("name"), str)}
    rows = []
    for name, key in CLOUDFLARE_NAMES.items():
        item = held.get(name) or {}
        use = item.get("use") if isinstance(item.get("use"), str) and len(item["use"]) <= 100 else "-"
        pending, problem = item.get("pending") is True, item.get("problem") if item.get("problem") in RENEW_REASONS else None
        text = item.get("result") if isinstance(item.get("result"), str) and len(item["result"]) <= 60 else ""
        marks = [badge("not set up", "muted")] if not item else [badge(problem, "bad")] if problem else \
            [] if item.get("first") is True else [badge("OK", "ok")]
        if pending:
            marks.append(badge("waiting for a complete backup" if key == "r2" else "waiting to finish", "warn"))
        expires = item.get("expires")
        after = "-" if not item else day_text(item.get("next")) if key and item.get("auto") is True else "off" if key else \
            f"renews itself; expires {expires}" if isinstance(expires, str) and REMINDER_DATE.fullmatch(expires) else "no expiry date"
        action = ""
        if key and item.get("state") == "active" and not pending:
            action = (f'<form method="post" action="/cloudflare-rotate">{hidden("csrf", csrf)}{hidden("key", key)}'
                      '<label class="check"><input type="checkbox" name="confirm" value="yes" required> Replace this key now</label>'
                      '<button type="submit">Rotate now</button></form>')
        rows.append(f'<tr><th scope="row">{e(name)}</th><td data-label="Provider">Cloudflare</td><td data-label="Where used">{e(use)}</td>'
                    f'<td data-label="Last rotation">{e(day_text(item.get("rotated")))}</td><td data-label="Next rotation">{e(after)}</td>'
                    f'<td data-label="Last result">{e(text if text != "ok" else "")} {" ".join(marks)}</td>'
                    f'<td data-label="Actions">{action}</td></tr>')
    return (KEY_TABLE.format("".join(rows)) +
            '<p class="hint">After you rotate the backup key, both keys work until the next complete backup. Haven then deletes '
            'the old one, or puts it back if that backup fails. A rotation is refused while a backup job runs. This never '
            'changes the password that encrypts the backups.</p>'
            '<p class="hint">Setting up a key for the first time, the management token and the schedule are commands on the '
            'host. No value is ever shown here.</p>')


# #572: Haven cannot read Open WebUI's saved settings, so it never reports plain success.
RUNPOD_NOTICE = ("The key was tested and installed, and Open WebUI was restarted. Check one more thing: if the RunPod "
                 "function's settings (valves) were ever saved, Open WebUI still uses the key saved there. Clear "
                 "RUNPOD_API_KEY in those settings and send one message. The RunPod pod template has its own copy of "
                 "the key: replace it there too, before you delete the old key at RunPod, or the pod cannot shut "
                 "itself down and keeps billing.")


def render_runpod_section(result, csrf):
    # The key's row above the form shows its state, also for a key typed on the host (#675).
    return (f'<form method="post" action="/secret-set" class="panel" autocomplete="off">{hidden("csrf", csrf)}'
            f'{hidden("secret", RUNPOD_SECRET)}'
            '<p><strong>RunPod API key</strong></p>'
            '<label for="rk">Paste a RunPod key</label>'
            '<input id="rk" name="value" type="password" required maxlength="200" autocomplete="new-password" '
            'autocapitalize="none" spellcheck="false">'
            '<label for="rk2">Paste it again</label>'
            '<input id="rk2" name="again" type="password" required maxlength="200" autocomplete="new-password" '
            'autocapitalize="none" spellcheck="false">'
            '<p class="hint">It is tested against your pod, written to the stack env file, and Open WebUI is restarted. '
            'If Open WebUI does not come back, the old key is put back. This console cannot show it again.</p>'
            f'<p class="hint">{e("If " + RUNPOD_NOTICE.split(": if ", 1)[1])}</p>'
            '<button type="submit">Test and install</button></form>')


GITHUB_NOTICE = ("The token was tested, installed and the persona's Hermes restarted. A token Haven held before is "
                 "revoked; delete any hand-made one at GitHub yourself.")


def github_link(preset):
    query = [("name", f"haven-{preset}"), ("expires_in", "90")] + list(GITHUB_PRESETS[preset][1])
    return f"{GITHUB_NEW_TOKEN}?{urllib.parse.urlencode(query)}"


def render_github_section(result, csrf):
    rows = []
    for i in result.get("secrets") or []:
        if not (isinstance(i, dict) and i.get("kind") == "github" and isinstance(i.get("persona"), str)
                and PERSONA_NAME.fullmatch(i["persona"])):
            continue
        repos = ", ".join(r for r in i.get("repos") or [] if isinstance(r, str) and REPOSITORY.fullmatch(r))
        preset = GITHUB_PRESETS.get(i.get("preset"), ("unknown",))[0]
        date = i.get("expires")
        date = date if isinstance(date, str) and REMINDER_DATE.fullmatch(date) else "no date set"
        waiting = " " + badge("old token not revoked", "warn") if i.get("pending") is True else ""
        rows.append(f'<li><strong>{e(i["persona"])}</strong><span class="meta">Requested: {e(preset)}; expires: '
                    f'{e(date)}; repositories: {e(repos)}</span>{waiting}</li>')
    links = " or ".join(f'<a href="{e(github_link(k))}" target="_blank" rel="noopener noreferrer">{e(v[0].lower())}</a>'
                        for k, v in GITHUB_PRESETS.items())
    options = "".join(f'<option value="{e(k)}">{e(v[0])}</option>' for k, v in GITHUB_PRESETS.items())
    return ((f'<ul class="rows">{"".join(rows)}</ul>' if rows else '<p class="empty">No persona has a token Haven installed.</p>')
            + f'<form method="post" action="/github-token" class="panel" autocomplete="off">{hidden("csrf", csrf)}'
            f'<p><strong>Install a GitHub token</strong></p><p class="hint">Make one at GitHub: {links}. GitHub cannot '
            'preselect repositories, so choose "Only select repositories" there and pick the ones you name below.</p>'
            '<label for="gp">Persona</label><input id="gp" name="persona" required maxlength="26" pattern="[a-z][a-z0-9\\-]*">'
            f'<label for="gs">Preset you chose</label><select id="gs" name="preset">{options}</select>'
            '<label for="gr">Repositories (owner/name, separated by spaces)</label>'
            '<input id="gr" name="repos" required maxlength="600" autocapitalize="none" spellcheck="false">'
            '<label for="gt">Paste the token</label><input id="gt" name="value" type="password" required maxlength="260" '
            'autocomplete="new-password" autocapitalize="none" spellcheck="false">'
            '<label for="gt2">Paste it again</label><input id="gt2" name="again" type="password" required maxlength="260" '
            'autocomplete="new-password" autocapitalize="none" spellcheck="false">'
            '<label class="check"><input type="checkbox" name="take_over" value="yes"> Replace a value that was changed '
            'outside Haven</label><p class="hint">The token must sign in and reach each named repository. A public '
            'repository is reachable by any token, so check the selection at GitHub. GitHub does not report a token\'s '
            'permissions, so the preset is shown as requested. Installing restarts that persona\'s Hermes.</p>'
            '<button type="submit">Test and install</button></form>')


def reminder_buttons(item, csrf, remove="Remove"):
    """Checked and Remove for one owner reminder of the Keys to renew list."""
    done = (f'<form method="post" action="/key-reminder-done">{hidden("csrf", csrf)}{hidden("name", item["name"])}'
            '<button type="submit">Checked</button></form> ' if item.get("repeat") is True else "")
    return (done + f'<form method="post" action="/key-reminder-remove">{hidden("csrf", csrf)}'
            f'{hidden("name", item["name"])}<button type="submit">{remove}</button></form>')


def dated_reminders(result):
    return [r for r in result.get("keys_to_renew") or [] if isinstance(r, dict) and isinstance(r.get("name"), str)
            and REMINDER_NAME.fullmatch(r["name"]) and r.get("date") is not None and r["name"] not in CLOUDFLARE_NAMES]


def render_tracked_section(result, csrf):
    """Tracked keys: a name, a use and a date only. Haven holds no value."""
    reminder = (f'<form method="post" action="/key-reminder" class="panel" autocomplete="off">{hidden("csrf", csrf)}'
                '<p><strong>Track a key Haven does not hold</strong></p>'
                '<label for="rn">Name</label><input id="rn" name="name" required maxlength="32" pattern="[a-z][a-z0-9\\-]{0,31}" '
                'placeholder="tailscale-key">'
                '<label for="ru">Where it is used</label><input id="ru" name="use" required maxlength="80" placeholder="Tailscale key for the Pi">'
                '<label for="rd">Renew by (YYYY-MM-DD)</label><input id="rd" name="date" required maxlength="10" '
                'pattern="20[2-9][0-9]-[01][0-9]-[0-3][0-9]" placeholder="2027-01-31">'
                '<p class="hint">Only a name, a use and a date. Never paste the key here: text shaped like a key is refused. '
                'A name of <code>openrouter-management</code> sets that key\'s renew-by date.</p>'
                '<button type="submit">Save reminder</button></form>')
    # A reminder that fills a key's row above has its buttons there.
    filled = {n for row in key_list(result) or [] for n in (row["name"], row["reminder"])}
    tracked = "".join(f'<li id="k-{e(r["name"])}"><strong>{e(r["name"])}</strong> {reminder_buttons(r, csrf)}</li>'
                      for r in dated_reminders(result) if r["name"] not in filled)
    return reminder + (f'<h3>Tracked keys</h3><ul class="actions">{tracked}</ul>' if tracked else "")


def render_other_section(result, csrf):
    names = []
    for i in result.get("secrets") or []:
        n = i.get("name") if isinstance(i, dict) else None
        if isinstance(n, str) and REMINDER_NAME.fullmatch(n) and section_for(n, i) is OTHER_SECTION:
            names.append(n)
    for r in result.get("keys_to_renew") or []:
        n = r.get("name") if isinstance(r, dict) else None
        if isinstance(n, str) and REMINDER_NAME.fullmatch(n) and section_for(n, r) is OTHER_SECTION and n not in names:
            names.append(n)
    return f'<ul class="actions">{"".join(f"<li><strong>{e(n)}</strong></li>" for n in names)}</ul>' if names else ""


SECTIONS = (
    {"id": "hermes", "title": "Model keys (Hermes)", "owns": _hermes_owns, "always": True, "render": render_hermes_section,
     "help": "The OpenRouter keys behind each persona's Hermes.",
     "used": "Each persona's Hermes env file (OPENROUTER_API_KEY), and any named profile's that sets its own.",
     "rotation": "Rotating a persona key makes a new one, tests it, and restarts only that persona's Hermes."},
    {"id": "canvas", "title": "Model keys (Canvas)", "owns": _canvas_owns, "render": render_canvas_section,
     "help": "The OpenRouter key of each persona's Agent Canvas. It is separate from that persona's Hermes key.",
     "used": 'The "Haven OpenRouter" provider connection inside that persona\'s Canvas.',
     "rotation": "Rotating makes a new key, tests it and puts it in Canvas, then deletes the old one. No app is restarted."},
    {"id": "cloudflare", "title": "Cloudflare keys", "owns": lambda name, item: name in CLOUDFLARE_NAMES, "always": True,
     "render": render_cloudflare_section,
     "help": "The keys Haven makes at Cloudflare, and the management token it makes them with.",
     "used": "Caddy, to renew the HTTPS certificates, and the nightly backup, to reach its storage bucket.",
     "rotation": "Rotating makes a new key with the same access, tests it and installs it, then deletes the old one."},
    {"id": "runpod", "title": "Pasted keys (RunPod)", "owns": _runpod_owns, "always": True, "render": render_runpod_section,
     "help": "A key you make at the provider and paste here. Haven tests and installs it.",
     "used": "Open WebUI's RunPod function (RUNPOD_API_KEY in the stack env file).",
     "rotation": "Haven cannot make RunPod keys. Make a new one, paste it, then delete the old one."},
    {"id": "github", "title": "GitHub tokens", "owns": _github_owns, "always": True, "render": render_github_section,
     "help": "One fine-grained token per persona, made at GitHub and pasted here.",
     "used": "The persona's Hermes env file (GH_TOKEN).",
     "rotation": "Make a new token (do not regenerate the old one) and paste it; Haven revokes the old one."},
    {"id": "tracked", "title": "Tracked keys", "owns": _tracked_owns, "always": True, "render": render_tracked_section,
     "help": "Keys Haven does not hold: only a name, a use and a renew-by date.",
     "used": "Wherever you use them; Haven shows when to renew.",
     "rotation": "Haven cannot rotate these. Make a new key where it is issued, then update the date."},
)


def render_sections(result, csrf):
    """One block per section that has keys (or is always shown), described by SECTIONS."""
    out = []
    rows, due, reminders = key_list(result) or [], due_keys(result), dated_reminders(result)
    for section in SECTIONS + (OTHER_SECTION,):
        render = section.get("render") or render_other_section
        inner = render(result, csrf)
        held = "".join(key_item(row, due, reminders, csrf) for row in rows
                       if (row["handling"] == "reminder" and section["id"] == "tracked")
                       or (row["handling"] != "reminder" and section_for(row["name"]) is section))
        inner = (f'<ul class="rows">{held}</ul>' if held else "") + inner
        if not inner and not section.get("always"):
            continue
        sid = f's-sec-{section["id"]}'
        facts = "".join(f'<li><strong>{label}:</strong> {e(section[key])}</li>'
                        for label, key in (("Used by", "used"), ("Rotating", "rotation")) if section.get(key))
        out.append(f'<section aria-labelledby="{sid}"><h2 id="{sid}">{e(section["title"])}</h2>'
                   f'<p class="hint">{e(section["help"])}</p>' + (f'<ul class="hint">{facts}</ul>' if facts else "") + inner + "</section>")
    return "".join(out)


def render_secrets(domain, result, csrf, error=None, notice=None, nav=(), check=None):
    banner = f'<p class="banner" role="alert">{e(error)}</p>' if error else ""
    if notice:
        banner += f'<p class="callout ok" role="status">{e(notice)}</p>'
    if not isinstance(result, dict):
        return page(domain, "Haven admin: secrets", banner + '<p class="banner" role="alert">The admin agent did not answer.</p>',
                    heading="Secrets", active="secrets", personas=nav)
    body = (banner + render_key_health(result, csrf) + render_key_check(check) + render_sections(result, csrf)
            + render_keys_to_renew(result))
    return page(domain, "Haven admin: secrets", body, heading="Secrets", active="secrets", personas=nav)


def widget(title, href, badge_html, text):
    return (f'<li class="tile"><a href="{e(href)}"><strong>{e(title)}</strong>{badge_html}'
            f'<span class="meta">{e(text)}</span></a></li>')


def personas_widget(result):
    entries = result.get("personas") if isinstance(result, dict) else None
    if not isinstance(entries, list):
        return widget("Personas", "/personas", badge("unknown", "muted"), "The agent did not answer.")
    entries = [p for p in entries if isinstance(p, dict) and not p.get("error")]
    enabled = sum(1 for p in entries if p.get("enabled") is True)
    return widget("Personas", "/personas", badge(f"{enabled} enabled", "ok" if enabled else "muted"),
                  f"{len(entries) - enabled} disabled")


def apps_widget(result):
    entries = result.get("personas") if isinstance(result, dict) else None
    if not isinstance(entries, list):
        return widget("Apps", "/personas", badge("unknown", "muted"), "The agent did not answer.")
    # One `docker ps` answers for every persona (#713): when it fails, nothing is known, which is not
    # the same as no app running.
    if any(isinstance(p, dict) and "containers" in p and p["containers"] is None for p in entries):
        return widget("Apps", "/personas", badge("unknown", "muted"), "The containers could not be read.")
    states = [state for p in entries if isinstance(p, dict) and isinstance(p.get("containers"), dict)
              for state in p["containers"].values()]
    running = sum(1 for s in states if s == "running")
    stopped = len(states) - running
    return widget("Apps", "/personas", badge(f"{running} running", "ok" if running and not stopped else "warn" if stopped else "muted"),
                  f"{stopped} stopped")


def backup_widget(backup):
    if not isinstance(backup, dict):
        return widget("Last backup", "/system", badge("unknown", "muted"), "The agent did not answer.")
    state = backup.get("state") if backup.get("state") in ("ok", "warn", "fail") else "unknown"
    age = backup.get("age_hours")
    text = f"{count(age)} h ago" if isinstance(age, int) and not isinstance(age, bool) else "no result recorded"
    return widget("Last backup", "/system", badge(state, STATE_TONES[state]), mask(text))


def deploy_widget(deploy):
    if not isinstance(deploy, dict):
        return widget("Last deploy", "/system", badge("unknown", "muted"), "The agent did not answer.")
    state = deploy.get("state") if deploy.get("state") in ("succeeded", "failed") else "unknown"
    commit = deploy.get("commit") if isinstance(deploy.get("commit"), str) and COMMIT.fullmatch(deploy["commit"]) else None
    return widget("Last deploy", "/system", badge(state, STATE_TONES[state]), f"commit {(commit or 'unknown')[:12]}")


MATRIX_OPEN = {"cleanup": "removal from the server is not finished", "lock": "not locked yet (persona archived)",
               "unlock": "not unlocked yet (persona rehydrated)"}
MATRIX_WHY = {
    "waiting": "Not tried yet.", "busy": "Another Matrix change was running.", "matrix_off": "Matrix is turned off.",
    "directory_locked": "The Matrix data is locked.", "not_healthy": "The Matrix server is not healthy.",
    "not_answering": "The Matrix server did not answer.", "rate_limited": "The server is rate limiting.",
    "server_error": "The server refused a request.", "owner_not_set": "No account is marked as yours.",
    "not_a_persona_account": "It looks like a person's account, so Haven leaves it.",
    "room_shared": "Its room is used by another account.", "file_left": "A file is still on the server.",
    "still_active": "The account is still active.", "devices_left": "A device is still signed in.",
    "uploads_left": "Uploads are still on the server.", "room_left": "The room is still there.",
    "not_confirmed_by_server": "The server did not confirm it.", "host_command_failed": "A command on the host failed.",
    "other": "An unexpected error.",
}


def render_matrix_open(result):
    """The Status page's unfinished Matrix work. Nothing open shows nothing; a failed read warns."""
    state = result.get("state") if isinstance(result, dict) else None
    rows = result.get("open") if state == "ok" else None
    if not isinstance(rows, list):
        words = ("Haven's record of Matrix cleanups cannot be read." if state == "record_unreadable"
                 else "Unfinished Matrix cleanups could not be checked.")
        body = f'<p class="hint warn">{e(words)}</p>'
    else:
        items = [f'<li><strong class="wrap">{e(row["name"])}</strong>: {e(MATRIX_OPEN[row["what"]])}. '
                 f'{e(MATRIX_WHY[row["reason"]])}</li>' for row in rows
                 if isinstance(row, dict) and isinstance(row.get("name"), str) and MATRIX_ACCOUNT.fullmatch(row["name"])
                 and str(row.get("what")) in MATRIX_OPEN and str(row.get("reason")) in MATRIX_WHY]
        more = result.get("truncated") is True or len(items) < len(rows)
        if not items and not more:
            return ""
        body = (f'<div class="callout warn"><ul class="notes">{"".join(items)}</ul></div>'
                + ('<p class="hint warn">Not every one is shown.</p>' if more else "")
                + '<p class="hint">Haven retries every 15 minutes while Matrix is on.</p>')
    return f'<section aria-labelledby="s-matrix"><h2 id="s-matrix">Matrix still open</h2>{body}</section>'


def render_status(domain, widgets, data, reason, csrf, error=None, nav=(), secrets_result=None, matrix=None):
    banner = f'<p class="banner" role="alert">{e(error)}</p>' if error else ""
    if data is None:
        body = (f'<section aria-labelledby="s-down"><h2 id="s-down">{e(STATUS_UNAVAILABLE)}</h2>'
                f'<p class="banner" role="alert">{e(reason)}</p>'
                '<p class="hint">The widgets above still come from the admin agent. '
                '<a href="/status">Try again</a>.</p></section>')
    else:
        body = render_status_data(data, csrf)
    return page(domain, "Haven admin: status",
                f'{banner}<ul class="tiles widgets" aria-label="At a glance">{"".join(widgets)}</ul>'
                f'{render_keys_to_renew(secrets_result)}{render_matrix_open(matrix)}{body}',
                heading="Status", active="status", personas=nav)


def diagnostic_bundle(target):
    """The status service's diagnostic text, masked line by line again, or raises StatusError."""
    _, kind, body = status_call(target, "POST", "/status/diagnostic")
    if kind != "text/plain":
        raise StatusError("The status service sent an invalid response.")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise StatusError("The status service sent an invalid response.") from None
    return "\n".join(mask(line) for line in text.splitlines()) + "\n"


# The console's CSS, JS and logo are static files (#438), served from a fixed
# allowlist: a request path is only ever looked up here, never joined to a path.
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC = {
    "/static/console.css": ("console.css", "text/css; charset=utf-8"),
    "/static/console.js": ("console.js", "text/javascript; charset=utf-8"),
    "/static/logo.svg": ("logo.svg", "image/svg+xml; charset=utf-8"),
}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def read_cookie(header, name, pattern):
    """The cookie's value if it appears exactly once and matches pattern."""
    values = []
    for part in (header or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            values.append(value)
    return values[0] if len(values) == 1 and pattern.fullmatch(values[0]) else None


def client_address(header):
    """The browser address Caddy forwarded, if it is one plain IP address."""
    try:
        return str(ipaddress.ip_address((header or "").strip()))
    except ValueError:
        return None


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "haven-admin"
    sys_version = ""
    timeout = 30  # a slow or idle client cannot hold a thread

    def parse_request(self):
        """Source pin (ADR-0009, #440): only Caddy's pinned address may send a request.

        Any other peer, such as the status container that shares the admin
        network, gets a fixed 403 before the request is looked at. The only
        exception is the container's own healthcheck on loopback, GET /healthz.
        With no pinned address configured nothing passes.
        """
        if not super().parse_request():
            return False
        self.listing = None     # this request's one `list` answer
        self.names = None       # and its one `list_names` answer
        VIEWER.role = claimed_role(self.headers.get_all("X-Haven-Identity") or [])
        VIEWER.others = frozenset()
        peer = self.client_address[0]
        pinned = self.server.proxy_addr
        if pinned is not None and peer == pinned:
            return True
        if peer == "127.0.0.1" and self.command in ("GET", "HEAD") and self.path == "/healthz":
            return True
        self.close_connection = True
        self.respond(403, "Forbidden.\n")
        return False

    def headers_common(self, content_type, length):
        domain = self.server.domain
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # same-origin: the browser must send the real Origin on the console's POSTs.
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                         f"connect-src https://*.{domain}; base-uri 'none'; form-action 'self'; "
                         "frame-ancestors 'none'")

    def respond(self, status, body, content_type="text/plain; charset=utf-8", extra=()):
        data = body.encode("utf-8")
        self.send_response(status)
        self.headers_common(content_type, len(data))
        for key, value in extra:
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def agent(self, request):
        """One agent call. `list` is slow, so one answer serves the whole request, and so does one of
        `list_names` (#713). Their answers and the catalog's say who is looking (#686)."""
        memo = {"list": "listing", "list_names": "names"}.get(request["op"])
        if memo and getattr(self, memo) is not None:
            if isinstance(getattr(self, memo), AgentError):
                raise getattr(self, memo)
            return getattr(self, memo)
        try:
            result = self.send_agent(request)
        except AgentError as failure:
            if failure.code == "sign_in":
                VIEWER.role = None      # the agent judged the statement and refused it
            if memo:
                setattr(self, memo, failure)
            raise
        if request["op"] in ("list", "list_names", "catalog") and isinstance(result, dict):
            viewer = result.get("viewer")
            if isinstance(viewer, dict) and viewer.get("role") in ("admin", "user"):
                VIEWER.role = viewer["role"]
        if memo:
            setattr(self, memo, result)
            rows = result.get("personas") if isinstance(result, dict) else None
            VIEWER.others = frozenset(
                str(p.get("persona")) for p in rows if isinstance(p, dict) and isinstance(p.get("access"), dict)
                and p["access"].get("yours") is False) if isinstance(rows, list) else frozenset()
        return result

    def send_agent(self, request):
        """Call the agent with the browser address Caddy forwarded, for its audit log, and with the auth
        service's statement of who is signed in (#686). The statement is this request's alone: it is read
        here, handed to the agent and kept nowhere. The agent checks it; the console does not.
        """
        client = client_address(self.headers.get("X-Forwarded-For"))
        if client:
            request = dict(request, client=client)
        statements = self.headers.get_all("X-Haven-Identity") or []
        if len(statements) != 1:
            return call_agent(self.server.agent_socket, request)
        try:
            return call_agent(self.server.agent_socket, dict(request, identity=statements[0]))
        except AgentError as failure:
            if str(failure) != "Unexpected field.":
                raise
            # An agent from before #686, still running during a deploy, does not know the field.
            return call_agent(self.server.agent_socket, request)

    def csrf(self):
        """Return (token, Set-Cookie value or None): reuse a valid cookie, else mint one."""
        token = read_cookie(self.headers.get("Cookie"), CSRF_COOKIE, TOKEN)
        if token:
            return token, None
        token = secrets.token_urlsafe(32)
        return token, f"{CSRF_COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite=Strict"

    def read_names(self):
        """The list's answer with names only (#713), for the menu and wherever no more is needed. This
        request's full list serves if it was already read. A page may be newer than the agent during a
        deploy: one that does not know the read is asked for the full list instead."""
        if self.listing is None:
            try:
                return self.agent({"op": "list_names"})
            except AgentError as failure:
                if failure.code != "unknown_op":
                    raise
        return self.agent({"op": "list"})

    def nav_names(self):
        """Persona names for the sidebar, from the agent only. Any failure gives an empty menu."""
        try:
            result = self.read_names()
            return persona_names([p for p in (result or {}).get("personas", []) if isinstance(p, dict)])
        except (AgentError, AttributeError, TypeError):
            return []

    def read_list(self, error=None, names=False):
        """One agent `list` call, or its names alone: (entries, error). A failure gives no entries and a
        message."""
        try:
            result = self.read_names() if names else self.agent({"op": "list"})
            return listed((result or {}).get("personas")), error
        except AgentError as failure:
            return [], error or str(failure)
        except (AttributeError, TypeError):
            return [], error or "The admin agent sent an invalid response."

    def read_catalog(self, error):
        try:
            return catalog_apps(self.agent({"op": "catalog"})), error
        except AgentError as failure:
            return None, error or str(failure)

    def html(self, status, body):
        token, csrf_cookie = self.csrf()
        return self.respond(status, body(token), "text/html; charset=utf-8",
                            [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def home(self, requested=None, error=None, status=200):
        """Where a failed action lands: the persona's page when it names one, else the table."""
        if requested:
            return self.persona_page(requested, error, status)
        return self.personas_page(error, status)

    def personas_page(self, error=None, status=200):
        personas, error = self.read_list(error)
        return self.html(status, lambda token: render_personas(self.server.domain, personas, error))

    def persona_page(self, name, error=None, status=200):
        """GET /persona?name=...: an invalid or unknown name is 404 and is not echoed.

        A 404 means there is no such page: Caddy sends the browser on to the hub (#690),
        so a failed list is 502."""
        personas, error = self.read_list(error)
        valid = name if isinstance(name, str) and PERSONA_NAME.fullmatch(name) else None
        entry = next((p for p in personas if p.get("persona") == valid), None) if valid else None
        catalog = None
        if entry is None and status == 200:
            status = 502 if error else 404
        elif entry is not None and not entry.get("error"):
            catalog, error = self.read_catalog(error)
        return self.html(status, lambda token: render_persona(self.server.domain, valid, personas, error, catalog, token))

    def create_page(self, error=None, status=200, preselect=None):
        personas, error = self.read_list(error, names=True)
        catalog, error = self.read_catalog(error) if (not error or personas) else (None, error)
        on = VIEWER.role == "user" or self.encryption_on()      # a user cannot ask; the agent still refuses
        return self.html(status, lambda token: render_create(self.server.domain, personas, error, catalog, token,
                                                             preselect, on))

    def encryption_on(self):
        """True only when the agent reports the host marker present. Any failure counts as not on (#504)."""
        try:
            view = encryption_view(self.agent({"op": "encryption_status"}))
        except AgentError:
            return False
        return view is not None and view["marker"] == "present"

    def single(self, query, name):
        """The one value of query parameter `name`, or None when absent or repeated."""
        values = urllib.parse.parse_qs(query, max_num_fields=8).get(name) or []
        return values[0] if len(values) == 1 else None

    def status_page(self, error=None, status=200):
        """GET /status and /: the status service's sections under the agent widgets.

        One status call and one call per agent read. A failed read only turns
        its own widget to "unknown"; the sidebar names reuse the same list.
        """
        reads = {}
        # Each read is its own connection to the agent, which serves 16 at once. Only `list` runs on this
        # thread, because its answer also says who is looking.
        with concurrent.futures.ThreadPoolExecutor(max_workers=STATUS_WORKERS) as pool:
            others = {name: pool.submit(self.send_agent, {"op": name})
                      for name in ("deploy_status", "backup_status", "secrets_list", "matrix_cleanups")}
            for name in ("list", *others):
                try:
                    result = others[name].result() if name in others else self.agent({"op": name})
                    reads[name] = result if isinstance(result, dict) else None
                except AgentError as failure:
                    if failure.code == "sign_in":
                        VIEWER.role = None      # the agent judged the statement and refused it
                    reads[name] = None
        listing = reads["list"]
        entries = listing.get("personas") if listing else None
        nav = persona_names([p for p in entries if isinstance(p, dict)]) if isinstance(entries, list) else []
        widgets = [personas_widget(listing), apps_widget(listing), backup_widget(reads["backup_status"]),
                   deploy_widget(reads["deploy_status"])]
        data, reason = read_status(self.server.status_target)
        token, csrf_cookie = self.csrf()
        return self.respond(status, render_status(self.server.domain, widgets, data, reason, token, error, nav,
                                                  reads["secrets_list"], reads["matrix_cleanups"]),
                            "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def diagnostic(self):
        """POST /diagnostic: Origin and CSRF are already checked. Relay the bundle as a no-store download."""
        try:
            text = diagnostic_bundle(self.server.status_target)
        except StatusError as failure:
            return self.status_page(error=str(failure), status=502)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        return self.respond(200, text, "text/plain; charset=utf-8",
                            [("Content-Disposition", f'attachment; filename="haven-diagnostic-{stamp}.txt"')])

    def job(self, query):
        ids = urllib.parse.parse_qs(query, max_num_fields=4).get("id") or []
        if len(ids) != 1 or not JOB_ID.fullmatch(ids[0]):
            return self.respond(404, "Unknown job.\n")
        nav = self.nav_names()
        job, entry, error, missing = None, None, None, 404
        try:
            job = self.agent({"op": "job", "id": ids[0]})
            if not isinstance(job, dict):
                job, error, missing = None, "The admin agent sent an invalid response.", 502
        except AgentError as failure:
            error = str(failure)
            missing = 404 if failure.status == 409 else failure.status     # 409: the agent has no such job
        persona = job.get("persona") if job else None
        # An archived persona has no status and no app links.
        if job and job.get("state") == "succeeded" and isinstance(persona, str) and PERSONA_NAME.fullmatch(persona) \
                and persona not in RESERVED_PERSONAS and job.get("op") not in ("archive_persona", "restore_persona", "delete_persona") + NO_APP_LINK_OPS:
            try:
                entry = self.agent({"op": "status", "persona": persona})
                entry = entry if isinstance(entry, dict) else None
            except AgentError as failure:
                error = f"The app links are not available: {failure}"
        return self.respond(200 if job else missing, render_job(self.server.domain, job, entry, error, nav),
                            "text/html; charset=utf-8")

    def system(self, error=None, status=200, notice=None):
        """Deploy status, backup status and the doctor button. Reads only."""
        nav = self.nav_names()
        deploy = backup = None
        for name in ("deploy_status", "backup_status"):
            try:
                result = self.agent({"op": name})
                result = result if isinstance(result, dict) else None
            except AgentError as failure:
                error = error or str(failure)
                result = None
            if name == "deploy_status":
                deploy = result
            else:
                backup = result
        token, csrf_cookie = self.csrf()
        return self.respond(status, render_system(self.server.domain, deploy, backup, token, error, nav, notice),
                            "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def backup_confirm(self):
        """GET: the confirmation page for a manual backup. Nothing starts."""
        token, csrf_cookie = self.csrf()
        return self.respond(200, render_backup_confirm(self.server.domain, token, self.nav_names()),
                            "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def deploy_log_page(self):
        """GET: the redacted tail of the latest deploy's log. A read; the commit comes from deploy_status."""
        try:
            commit = (self.agent({"op": "deploy_status"}) or {}).get("commit")
            if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
                return self.system(error="No deployment is recorded, so there is no deploy log to show.", status=404)
            log = self.agent({"op": "deploy_log", "sha": commit})
            if not isinstance(log, dict) or not isinstance(log.get("lines"), list):
                return self.system(error="The admin agent sent an invalid response.", status=502)
        except AgentError as failure:
            return self.system(error=str(failure), status=failure.status)
        except (AttributeError, TypeError):
            return self.system(error="The admin agent sent an invalid response.", status=502)
        return self.respond(200, render_deploy_log(self.server.domain, log, self.nav_names()),
                            "text/html; charset=utf-8")

    def archives(self, error=None, status=200):
        """The Archived personas page. Reads only."""
        archives, in_use = [], set()
        try:
            archives = archive_entries(self.agent({"op": "list_archives"}))
            in_use = {p.get("persona") for p in (self.read_names() or {}).get("personas", [])
                      if isinstance(p, dict)}
        except AgentError as failure:
            error = error or str(failure)
        except (AttributeError, TypeError):
            error = error or "The admin agent sent an invalid response."
        token, csrf_cookie = self.csrf()
        return self.respond(status, render_archives(self.server.domain, archives, in_use, token, error,
                                                    self.nav_names()),
                            "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def encryption_page(self, error=None, status=200):
        """GET /encryption: host readiness and each persona's state. Reads only."""
        view = None
        try:
            view = encryption_view(self.agent({"op": "encryption_status"}))
            if view is None:
                error = error or "The admin agent sent an invalid response."
        except AgentError as failure:
            error = error or str(failure)
        token, csrf_cookie = self.csrf()
        return self.respond(status, render_encryption(self.server.domain, view, token, error, self.nav_names()),
                            "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def encryption_confirm(self, path, query):
        """GET: the confirmation page for turn-on, encrypt or remove-plaintext. Nothing changes."""
        persona = None
        try:
            view = encryption_view(self.agent({"op": "encryption_status"}))
            if view is None:
                raise FormError("The admin agent sent an invalid response.")
            if path == "/encryption-enable":
                if view["marker"] != "absent" or not view["ready"]:
                    raise FormError("Encryption cannot be turned on now. Check the readiness items.")
            else:
                persona = valid_persona(self.single(query, "persona") or "")
                entry = next((p for p in view["personas"] if p["persona"] == persona), None)
                if entry is None:
                    raise FormError("No such persona.")
                if path == "/encrypt" and (view["marker"] != "present" or entry["state"] != "unencrypted"):
                    raise FormError("Only an unencrypted persona can be encrypted, and only while encryption is on.")
                if path == "/remove-plaintext" and not (entry["state"] == "encrypted" and entry["plaintext"]):
                    raise FormError("Only an encrypted persona that has a plaintext copy can have it removed.")
        except FormError as error:
            return self.encryption_page(error=str(error), status=400)
        except AgentError as failure:
            return self.encryption_page(error=str(failure), status=failure.status)
        token, csrf_cookie = self.csrf()
        return self.respond(200, render_encryption_confirm(self.server.domain, path, persona, token, self.nav_names()),
                            "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def restore_confirm(self, query):
        """GET: the confirmation page for one archive. Nothing changes."""
        params = urllib.parse.parse_qs(query, max_num_fields=4)
        archive = (params.get("archive") or [""])[0]
        try:
            valid_archive(archive)
            listed = {a["archive"]: a for a in archive_entries(self.agent({"op": "list_archives"}))}
            if archive not in listed:
                raise FormError("No such archive.")
            names = {p.get("persona") for p in (self.read_names() or {}).get("personas", [])
                     if isinstance(p, dict)}
            if listed[archive]["persona"] in names:
                raise FormError("A persona with that name already exists.")
        except FormError as error:
            return self.archives(error=str(error), status=400)
        except AgentError as failure:
            return self.archives(error=str(failure), status=failure.status)
        except (AttributeError, TypeError):
            return self.archives(error="The admin agent sent an invalid response.", status=502)
        token, csrf_cookie = self.csrf()
        return self.respond(200, render_restore_confirm(self.server.domain, archive, token, self.nav_names()),
                            "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def delete_confirm(self, query):
        """GET /delete?persona=: the confirmation page for deleting one persona. Nothing changes."""
        params = urllib.parse.parse_qs(query, max_num_fields=4)
        persona = (params.get("persona") or [""])[0]
        try:
            valid_persona(persona)
            enabled = bool(self.current_apps(persona))
        except FormError as error:
            return self.home(persona if PERSONA_NAME.fullmatch(persona) else None, error=str(error), status=400)
        except AgentError as failure:
            return self.home(error=str(failure), status=failure.status)
        # Only wording depends on the encryption state, so a failed status read shows both cases.
        state = None
        try:
            view = encryption_view(self.agent({"op": "encryption_status"}))
            state = next((p["state"] for p in (view or {"personas": []})["personas"] if p["persona"] == persona), None)
        except AgentError:
            pass
        token, csrf_cookie = self.csrf()
        return self.respond(200, render_delete_confirm(self.server.domain, persona, enabled, token, self.nav_names(),
                                                       state),
                            "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def delete_archive_confirm(self, query):
        """GET /delete-archive?archive=: the confirmation page for deleting one archive. Nothing changes."""
        params = urllib.parse.parse_qs(query, max_num_fields=4)
        archive = (params.get("archive") or [""])[0]
        try:
            valid_archive(archive)
            listed = {a["archive"]: a for a in archive_entries(self.agent({"op": "list_archives"}))}
            if archive not in listed:
                raise FormError("No such archive.")
        except FormError as error:
            return self.archives(error=str(error), status=400)
        except AgentError as failure:
            return self.archives(error=str(failure), status=failure.status)
        token, csrf_cookie = self.csrf()
        return self.respond(200, render_delete_archive_confirm(self.server.domain, archive, listed[archive]["encrypted"],
                                                               token, self.nav_names()),
                            "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def static(self, path):
        """One of the allowlisted files in STATIC_DIR; any other path is 404."""
        entry = STATIC.get(path)
        if entry is None:
            return self.respond(404, "Not found.\n")
        try:
            body = (STATIC_DIR / entry[0]).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return self.respond(500, "Static file unavailable.\n")
        return self.respond(200, body, entry[1])

    def current_apps(self, persona):
        """The persona's app list from the agent, names checked again."""
        status = self.agent({"op": "status", "persona": persona})
        apps = status.get("apps") if isinstance(status, dict) else None
        if not isinstance(apps, list):
            raise AgentError("The admin agent sent an invalid response.")
        return [app for app in apps if isinstance(app, str) and APP_NAME.fullmatch(app)]

    def bulk_page(self, action, names, error=None, status=200, wrong=()):
        """The /bulk confirmation for `names` (already validated), each re-checked against the agent's list.

        Unknown personas, and personas the action does not apply to, are left out with a note.
        """
        personas, error = self.read_list(error)
        if not personas and error:
            return self.personas_page(error, 502)
        known = {p["persona"]: p for p in personas if isinstance(p.get("persona"), str) and not p.get("error")}
        kept, notes = [], []
        for name in names:
            entry = known.get(name)
            if entry is None:
                notes.append(f"{name} was not found, so it was left out.")
            elif action == "disable" and not entry.get("enabled"):
                notes.append(f"{name} is already disabled, so it was left out.")
            else:
                kept.append(entry)
        if not kept and status == 200:
            status = 400
        nav = persona_names(personas)
        token, csrf_cookie = self.csrf()
        return self.respond(status, render_bulk(self.server.domain, action, kept, notes, token, nav, error, wrong),
                            "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def bulk_confirm(self, query):
        """GET /bulk?action=...&persona=...: the confirmation page. Nothing changes."""
        try:
            params = urllib.parse.parse_qs(query, max_num_fields=MAX_BULK + 4, strict_parsing=bool(query))
        except ValueError:
            return self.personas_page(f"Select at most {MAX_BULK} personas at a time.", 400)
        actions = params.get("action") or []
        try:
            if set(params) - {"action", "persona"} or len(actions) != 1:
                raise FormError("Choose Disable, Archive or Delete on the Personas page.")
            if actions[0] not in BULK_ACTIONS:
                raise FormError("Choose Disable, Archive or Delete on the Personas page.")
            names = bulk_names(params.get("persona"))
        except FormError as error:
            return self.personas_page(str(error), 400)
        return self.bulk_page(actions[0], names)

    def bulk_post(self, path, fields):
        """POST /bulk-disable and /bulk-archive, after the Origin and CSRF checks. One agent request, one job."""
        action = {"/bulk-disable": "disable", "/bulk-archive": "archive", "/bulk-delete": "delete"}[path]
        try:
            request = build_bulk_request(path, fields)
            result = self.agent(request)
        except BulkMismatch as error:
            return self.bulk_page(action, request_names(fields), str(error), 400, error.wrong)
        except FormError as error:
            return self.personas_page(str(error), 400)
        except AgentError as failure:
            return self.personas_page(str(failure), failure.status)
        job_id = result.get("job") if isinstance(result, dict) else None
        if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
            return self.personas_page("The admin agent sent an invalid response.", 502)
        return self.respond(303, "See the job.\n", extra=[("Location", f"/job?id={job_id}")])

    def archive_bulk_page(self, action, names, error=None, status=200, wrong=()):
        """The /archives-bulk confirmation for `names` (already validated), each re-checked against the agent.

        Unknown archives are left out. For rehydrate so are archives whose persona name is in use and
        every selected archive of a persona that has two or more, each with its reason.
        """
        try:
            listing = {a["archive"]: a for a in archive_entries(self.agent({"op": "list_archives"}))}
            in_use = {p.get("persona") for p in (self.read_names() or {}).get("personas", [])
                      if isinstance(p, dict)}
        except AgentError as failure:
            return self.archives(error=str(failure), status=failure.status)
        except (AttributeError, TypeError):
            return self.archives(error="The admin agent sent an invalid response.", status=502)
        counts = {}
        for name in names:
            if name in listing:
                counts[listing[name]["persona"]] = counts.get(listing[name]["persona"], 0) + 1
        kept, notes = [], []
        for name in names:
            entry = listing.get(name)
            if entry is None:
                notes.append(f"{name} was not found, so it was left out.")
            elif action == "rehydrate" and entry["persona"] in in_use:
                notes.append(f"{name}: a persona named {entry['persona']} already exists, so it was left out.")
            elif action == "rehydrate" and counts[entry["persona"]] > 1:
                notes.append(f"{name}: {counts[entry['persona']]} archives of {entry['persona']} are selected and only one "
                             "can come back, so they were left out. Rehydrate the one you want on its own.")
            else:
                kept.append(entry)
        if not kept and status == 200:
            status = 400
        token, csrf_cookie = self.csrf()
        return self.respond(status, render_archive_bulk(self.server.domain, action, kept, notes, token,
                                                        self.nav_names(), error, wrong),
                            "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def archive_bulk_confirm(self, query):
        """GET /archives-bulk?action=rehydrate|delete&archive=...: the confirmation page. Nothing changes."""
        try:
            params = urllib.parse.parse_qs(query, max_num_fields=MAX_BULK + 4, strict_parsing=bool(query))
        except ValueError:
            return self.archives(error=f"Select at most {MAX_BULK} archives at a time.", status=400)
        actions = params.get("action") or []
        try:
            if set(params) - {"action", "archive"} or len(actions) != 1 or actions[0] not in ARCHIVE_BULK_ACTIONS:
                raise FormError("Choose Rehydrate or Delete permanently on the Archived personas page.")
            names = bulk_names(params.get("archive"), valid_archive, "archive")
        except FormError as error:
            return self.archives(error=str(error), status=400)
        return self.archive_bulk_page(actions[0], names)

    def archive_bulk_post(self, path, fields):
        """POST /bulk-restore and /bulk-delete-archives, after the Origin and CSRF checks. One request, one job."""
        action = "delete" if path == "/bulk-delete-archives" else "rehydrate"
        try:
            request = build_archive_bulk_request(path, fields)
            result = self.agent(request)
        except BulkMismatch as error:
            return self.archive_bulk_page(action, list(fields.get("archive") or []), str(error), 400, error.wrong)
        except FormError as error:
            return self.archives(error=str(error), status=400)
        except AgentError as failure:
            return self.archives(error=str(failure), status=failure.status)
        job_id = result.get("job") if isinstance(result, dict) else None
        if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
            return self.archives(error="The admin agent sent an invalid response.", status=502)
        return self.respond(303, "See the job.\n", extra=[("Location", f"/job?id={job_id}")])

    def confirm(self, path, query):
        """GET on a disable or archive path: the confirmation page, nothing changes."""
        params = urllib.parse.parse_qs(query, max_num_fields=4)
        persona = (params.get("persona") or [""])[0]
        app = (params.get("app") or [""])[0] if path == "/app-disable" else None
        try:
            valid_persona(persona)
            current = self.current_apps(persona)
            if path == "/disable" and not current:
                raise FormError("That persona is already disabled.")
            if path == "/app-disable":
                changed_apps(path, app, catalog_apps(self.agent({"op": "catalog"})), current)
        except FormError as error:
            return self.home(persona if PERSONA_NAME.fullmatch(persona) else None, error=str(error), status=400)
        except AgentError as failure:
            return self.home(error=str(failure), status=failure.status)
        token, csrf_cookie = self.csrf()
        return self.respond(200, render_confirm(self.server.domain, path, persona, app, token, self.nav_names(),
                                                    bool(current) and path == "/archive"),
                            "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def matrix_page(self, error=None, status=200):
        """GET /matrix: four reads. The two that take the Matrix lock follow each other, the other two run
        beside them. Each failure is said on the page and blanks only its own part."""
        found, failed = {}, []
        nav = self.nav_names()      # first: slow Matrix reads can outlast the 60 second statement

        def read(op):
            try:
                found[op] = self.agent({"op": op})
            except AgentError as failure:
                failed.append(str(failure))

        if not is_admin():
            read("matrix_profiles")
            view = matrix_view(found.get("matrix_profiles")) if "matrix_profiles" in found else None
            error = error or (failed[0] if failed else None)
            return self.html(status, lambda token: render_matrix(self.server.domain, view, None, error, nav))
        others = [threading.Thread(target=read, args=(op,)) for op in ("matrix_profiles", "matrix_status")]
        for thread in others:
            thread.start()
        read("matrix_accounts")
        down = found.get("matrix_accounts", {}).get("state") if isinstance(found.get("matrix_accounts"), dict) else None
        if down in ("matrix_off", "directory_locked", "not_answering", "not_set_up", "unavailable"):
            found["matrix_groups"] = {"state": down}      # it would fail the same way, after as long a wait
        else:
            read("matrix_groups")
        for thread in others:
            thread.join()
        error = error or (failed[0] if failed else None)
        view = matrix_view(found.get("matrix_profiles")) if "matrix_profiles" in found else None
        accounts = found.get("matrix_accounts")
        accounts = accounts if isinstance(accounts, dict) else {}
        # Add a phone needs the owner's user ID, which the accounts hold.
        phone = {"state": accounts.get("state")}
        if phone["state"] == "ok":
            user = next((str(row.get("user_id")) for row in accounts.get("accounts") or []
                         if row.get("kind") == "owner" and row.get("state") == "active"), None)
            phone = {"state": "ok" if user else "owner_not_set", "user_id": user,
                     "server": (user or "").partition(":")[2]}
        once = secrets.token_urlsafe(16)
        return self.html(status, lambda token: render_matrix(
            self.server.domain, view, phone_view(phone), error, nav,
            _render_matrix_admin(accounts, found.get("matrix_status"), token, once,
                                _render_groups(found.get("matrix_groups"), accounts, token))))

    def _group_page(self, room, remove=False, error=None, status=200):
        try:
            accounts = self.agent({"op": "matrix_accounts"})
            if not isinstance(accounts, dict) or accounts.get("state") != "ok":
                raise FormError(MATRIX_OFF.get((accounts or {}).get("state"), "The group could not be read."))
            groups = self.agent({"op": "matrix_groups"})
            if not isinstance(groups, dict) or groups.get("state") != "ok":
                raise FormError(MATRIX_OFF.get((groups or {}).get("state"), "The group could not be read."))
            row = next((r for r in groups.get("groups") or [] if r.get("group") == room), None)
            if row is None or not MATRIX_ROOM.fullmatch(room or ""):
                raise FormError("There is no such group.")
        except FormError as failure:
            return self.matrix_page(error or str(failure), status if status != 200 else 400)
        except AgentError as failure:
            return self.matrix_page(error or str(failure), failure.status)
        nav = self.nav_names()
        return self.html(status, lambda token: _render_group(self.server.domain, row, accounts, token, remove, nav, error))

    def matrix_account_page(self, name, remove=False, error=None, status=200):
        """One account. The two reads follow each other: both take the Matrix lock."""
        row, devices = None, {}
        try:
            accounts = self.agent({"op": "matrix_accounts"})
            if not MATRIX_ACCOUNT.fullmatch(name or "") or (accounts or {}).get("state") != "ok":
                raise FormError(MATRIX_OFF.get((accounts or {}).get("state"), "That account could not be read."))
            row = next((r for r in accounts.get("accounts") or [] if r.get("name") == name), None)
            if row is None:
                raise FormError("There is no such account.")
            if not remove and row.get("kind") in ("owner", "person") and row.get("state") != "removed":
                devices = self.agent({"op": "matrix_devices", "account": name})
        except FormError as failure:
            return self.matrix_page(error or str(failure), 400)
        except AgentError as failure:
            if row is None:
                return self.matrix_page(error or str(failure), failure.status)
        nav, once = self.nav_names(), secrets.token_urlsafe(16)
        return self.html(status, lambda token: _render_matrix_account(
            self.server.domain, row, devices if isinstance(devices, dict) else {}, token, once, remove, nav, error))

    def matrix_admin_post(self, path, fields):
        account = (fields.get("account") or [""])[0]

        def again(message, status):
            if path in ("/matrix-group-member", "/matrix-group-delete"):
                return self._group_page((fields.get("group") or [""])[0], path.endswith("delete"), message, status)
            if path == "/matrix-group-create":
                return self.matrix_page(message, status)
            if path in ("/matrix-account-add", "/matrix-restart"):
                return self.matrix_page(message, status)
            return self.matrix_account_page(account, path == "/matrix-account-remove", message, status)

        try:
            request = build_matrix_admin(path, fields)
            if "once" in FORMS[path][1]:
                once = one(fields, "once")
                if not MATRIX_ONCE.fullmatch(once) or not self.server.first_use(once):
                    raise FormError("That form was already sent. A password is shown once. Reset it for a new one.")
            result = self.agent(request)
        except FormError as error:
            return again(str(error), 400)
        except AgentError as failure:
            # 409 is the agent's own refusal; anything else means its answer was lost.
            return again(str(failure) + ("" if failure.status == 409 else MATRIX_MAY_HAVE), failure.status)
        result = result if isinstance(result, dict) else {}
        if "once" in FORMS[path][1]:
            password = result.get("password")
            if result.get("account") != request["account"] or ("password" not in request and not (
                    isinstance(password, str) and re.fullmatch(r"[A-Za-z0-9_-]{24}", password))):
                return self.matrix_page("The admin agent sent an invalid response." + MATRIX_MAY_HAVE, 502)
            return self.respond(200, _render_matrix_password(
                self.server.domain, request["account"], None if "password" in request else password,
                self.nav_names()), "text/html; charset=utf-8")
        job_id = result.get("job")
        if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
            return self.matrix_page("The admin agent sent an invalid response." + MATRIX_MAY_HAVE, 502)
        return self.respond(303, "See the job.\n", extra=[("Location", f"/job?id={job_id}")])

    def users_page(self, error=None, status=200):
        """GET /users: one read. It shows no secret."""
        nav = self.nav_names()
        view = None
        try:
            view = users_view(self.agent({"op": "users"}))
            if view is None:
                error, status = error or "The admin agent sent an invalid response.", 502
        except AgentError as failure:
            error, status = error or str(failure), failure.status
        return self.respond(status, render_users(self.server.domain, view, error, nav), "text/html; charset=utf-8")

    def matrix_link_page(self):
        nav, found, error, status = self.nav_names(), {}, None, 200
        try:
            found = self.agent({"op": "matrix_link"})
        except AgentError as failure:
            error, status = str(failure), failure.status
        found = found if isinstance(found, dict) else {}

        def account(key):
            value = found.get(key)
            return value if isinstance(value, str) and MATRIX_ACCOUNT.fullmatch(value) else None

        return self.html(status, lambda token: render_matrix_link(
            self.server.domain, account("account"), account("current"), token, error, nav))

    def user_confirm(self, query):
        """GET: one change, spelled out. Changes nothing. The person's name comes from the agent."""
        params = urllib.parse.parse_qs(query, max_num_fields=5)
        fields = {key: values[0] for key, values in params.items() if len(values) == 1}
        do = fields.get("do")
        try:
            if "/user-" + str(do) not in USER_MANAGEMENT_PATHS:
                raise FormError("That is not a change Haven knows.")
            view = users_view(self.agent({"op": "users"}))
            if view is None or view["state"] != "ok":
                return self.users_page(status=409)
            if do == "invite":
                person = {"name": build_user_request("/user-invite", {
                    "person": [fields.get("person", "")], "role": [fields.get("role", "")]})["person"]}
                if fields.get("matrix") and not (view["matrix"] and view["assigned"]):
                    raise FormError("No Matrix account can be made now.")
            else:
                person = next((row for row in view["people"] if row["user"] == fields.get("user")), None)
                if person is None:
                    raise FormError("There is no such person. Reload the page.")
            if do == "role" and fields.get("role") not in ("admin", "user"):
                raise FormError("Choose Admin or Standard user.")
            if do == "link" and fields.get("account") not in view["accounts"]:
                raise FormError("That Matrix account can no longer be linked.")
            if do == "limit" and not re.fullmatch(r"1?[0-9]|20", fields.get("max_personas", "")):
                raise FormError("Use a number from 0 to 20.")
            plan = None
            if do == "remove":      # nothing is offered unless what would go can be said
                plan = removal_plan(self.agent({"op": "user_remove_plan", "user": person["user"]}))
                if plan is None:
                    raise FormError("What would be removed could not be read. Nothing was changed.")
                if plan["taken"]:
                    raise FormError(f"The Matrix account {plan['taken']} was theirs and is now recorded as "
                                    "somebody else's, a persona's or the owner of Haven's. It would be erased "
                                    "with them, so they cannot be removed here. Nothing was changed.")
        except FormError as error:
            return self.users_page(str(error), 400)
        except AgentError as failure:
            return self.users_page(str(failure), failure.status)
        nav, once = self.nav_names(), secrets.token_urlsafe(16)
        return self.html(200, lambda token: render_user_confirm(
            self.server.domain, do, person, fields, token, once, nav, plan))

    def user_post(self, path, fields):
        try:
            request = build_user_request(path, fields)
            if "once" in FORMS[path][1]:
                once = one(fields, "once")
                if not MATRIX_ONCE.fullmatch(once) or not self.server.first_use(once):
                    raise FormError("That form was already sent. A setup link is shown once. Reset the sign-in "
                                    "for a new one.")
            result = self.agent(request)
        except FormError as error:
            return self.users_page(str(error), 400)
        except AgentError as failure:
            # 409 and 403 are the agent's own refusals; anything else means its answer was lost.
            lost = "" if failure.status in (403, 409) else " It may have happened: check the list before trying again."
            return self.users_page(str(failure) + lost, failure.status)
        result = result if isinstance(result, dict) else {}
        if "once" in FORMS[path][1]:
            link, matrix = result.get("link"), result.get("matrix")
            if not isinstance(link, str) or not SETUP_LINK.fullmatch(link):
                return self.users_page("The admin agent sent an invalid response. It may have happened: check the "
                                       "list, then reset their sign-in for a new link.", 502)
            if matrix is not None:
                account, password = matrix.get("account"), matrix.get("password")
                if password is not None and not (isinstance(password, str) and isinstance(account, str)
                                                 and re.fullmatch(r"[A-Za-z0-9_-]{24}", password)
                                                 and MATRIX_ACCOUNT.fullmatch(account)):
                    matrix = dict(matrix, password=None,
                                  message="Its password could not be shown. Reset it on the Matrix page.")
            job = result.get("job")
            return self.respond(200, render_user_link(
                self.server.domain, request.get("person") or one(fields, "person"), link, matrix, self.nav_names(),
                job if isinstance(job, str) and JOB_ID.fullmatch(job) else None), "text/html; charset=utf-8")
        job_id = result.get("job")
        if path == "/matrix-link-answer" and isinstance(job_id, str) and JOB_ID.fullmatch(job_id):
            return self.respond(303, "See the job.\n", extra=[("Location", f"/job?id={job_id}")])
        if result.get("done") is not True:
            return self.users_page("The admin agent sent an invalid response. Check the list before trying again.", 502)
        if result.get("untidy") is True:
            return self.users_page("They were removed. Some of Haven's records about them could not be cleared "
                                   "yet. That is done at the next change to people.")
        location = f"/job?id={job_id}" if isinstance(job_id, str) and JOB_ID.fullmatch(job_id) else "/users"
        return self.respond(303, "Done.\n", extra=[("Location", location)])

    def matrix_profile(self, persona, profile):
        """(row or None, the other rows) for one persona's profile as the agent reports it now, or FormError.

        Without a profile (the persona page's button): default if it can connect, else the first that can.
        """
        valid_persona(persona or "")
        view = matrix_view(self.agent({"op": "matrix_profiles", "persona": persona}))
        item = next((p for p in view[0] if p["persona"] == persona), None) if view else None
        if item is None:
            raise FormError("That persona has no Hermes.")
        if item["state"] != "ok":
            raise FormError(MATRIX_UNREAD[item["state"]])
        open_rows = [r for r in item["profiles"] if r["state"] in ("none", "adding", "disconnected") and not r["off"]]
        if profile is None:
            open_rows.sort(key=lambda r: r["profile"] != "default")
            row = open_rows[0] if open_rows else None
        else:
            row = next((r for r in item["profiles"] if r["profile"] == profile), None)
        return row, [r for r in open_rows if r is not row]

    def matrix_form(self, action, persona, profile, error=None, status=200):
        """One profile's page. The action must still fit its state."""
        try:
            row, others = self.matrix_profile(persona, profile)
            if row is None and profile is None:      # the persona page's button, with nothing left to connect
                return self.respond(303, "See the Matrix page.\n", extra=[("Location", "/matrix")])
            if row is None:
                raise FormError("That profile is gone. See the Matrix page.")
            if action not in [name for name, _ in matrix_actions(row)]:
                raise FormError("That profile has changed since the page was loaded.")
        except FormError as failure:
            return self.matrix_page(error or str(failure), 400)
        except AgentError as failure:
            return self.matrix_page(error or str(failure), failure.status)
        nav = self.nav_names()
        if action == "code":
            once = secrets.token_urlsafe(16)
            return self.html(status, lambda token: render_matrix_code(self.server.domain, persona, row, token, once,
                                                                      nav, error))
        return self.html(status, lambda token: render_matrix_form(
            self.server.domain, action, persona, row, others if action == "connect" else [], token, nav, error))

    def matrix_post(self, path, fields):
        action = path.rsplit("-", 1)[1]
        persona, profile = (fields.get("persona") or [""])[0], (fields.get("profile") or [""])[0]
        try:
            request = build_matrix_request(path, fields)
            if action == "code":
                once = one(fields, "once")
                if not MATRIX_ONCE.fullmatch(once) or not self.server.first_use(once):
                    raise FormError("That code was shown once and is not shown again. Press Show code for a new one.")
                row, _ = self.matrix_profile(persona, profile)
                if row is None or row["state"] != "connected":
                    raise FormError("That profile has changed since the page was loaded.")
            result = self.agent(request)
        except FormError as error:
            return self.matrix_form(action, persona, profile, str(error), 400)
        except AgentError as failure:
            return self.matrix_form(action, persona, profile, str(failure), failure.status)
        result = result if isinstance(result, dict) else {}
        if action == "code":
            code, seconds = result.get("code"), result.get("expires_seconds")
            if not isinstance(code, str) or not MATRIX_CODE.fullmatch(code) or type(seconds) is not int \
                    or not 0 < seconds <= 3600:
                return self.matrix_page("The admin agent sent an invalid response.", 502)
            return self.respond(200, render_code(self.server.domain, persona, row, code, seconds, self.nav_names()),
                                "text/html; charset=utf-8")
        job_id = result.get("job")
        if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
            return self.matrix_page("The admin agent sent an invalid response.", 502)
        return self.respond(303, "See the job.\n", extra=[("Location", f"/job?id={job_id}")])

    def admin_only(self, error=None):
        """The refusal page for a page or form that is not this person's."""
        if VIEWER.role == "user":
            text = "<p>Only an admin can open this page.</p>"
        else:
            status = e(url(self.server.domain, "status.", "/"))
            text = (f'{banner_html(error)}<p>Haven could not confirm that you are an admin, so this page is closed. '
                    f'The status of the host is also at <a href="{status}">status.{e(self.server.domain)}</a>.</p>')
        nav = self.nav_names()
        return self.respond(403, page(self.server.domain, "Haven admin: not allowed",
                                      f'{text}<p><a href="/personas">Go to Personas</a></p>', heading="Not allowed",
                                      active="", personas=nav), "text/html; charset=utf-8")

    def ask_role(self, op):
        """Ask the agent who is looking; its refusal, if any, is returned."""
        try:
            self.read_names() if op == "list_names" else self.agent({"op": op})
        except AgentError as failure:
            return str(failure)
        return None

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path.startswith("/static/"):
            return self.static(parsed.path)
        if parsed.path not in ADMIN_PAGES + USER_PAGES:
            return self.respond(404, "Not found.\n")
        if parsed.path == "/healthz":
            return self.respond(200, "ok\n")
        # "/" with a query is an old bookmark of a persona, not the Status page.
        if parsed.path in ADMIN_PAGES and not (parsed.path == "/" and parsed.query):
            error = self.ask_role("list_names")
            if not is_admin():
                if parsed.path == "/" and VIEWER.role == "user":
                    return self.respond(303, "Moved.\n", extra=[("Location", "/personas")])
                return self.admin_only(error)
        if parsed.path == "/job":
            return self.job(parsed.query)
        if parsed.path == "/system":
            return self.system()
        if parsed.path == "/backup-run":
            return self.backup_confirm()
        if parsed.path == "/deploy-log":
            return self.deploy_log_page()
        if parsed.path == "/archives":
            return self.archives()
        if parsed.path == "/restore":
            return self.restore_confirm(parsed.query)
        if parsed.path == "/delete":
            return self.delete_confirm(parsed.query)
        if parsed.path == "/delete-archive":
            return self.delete_archive_confirm(parsed.query)
        if parsed.path == "/encryption":
            return self.encryption_page()
        if parsed.path in ENCRYPTION_PATHS:
            return self.encryption_confirm(parsed.path, parsed.query)
        if parsed.path == "/matrix":
            return self.matrix_page()
        if parsed.path == "/users":
            return self.users_page()
        if parsed.path == "/users/confirm":
            return self.user_confirm(parsed.query)
        if parsed.path == "/matrix-link":
            return self.matrix_link_page()
        if parsed.path in ("/matrix/group", "/matrix/group-delete"):
            return self._group_page(self.single(parsed.query, "id"), parsed.path.endswith("-delete"))
        if parsed.path in ("/matrix/account", "/matrix/account-remove"):
            return self.matrix_account_page(self.single(parsed.query, "name"), parsed.path.endswith("-remove"))
        if parsed.path in ("/matrix/connect", "/matrix/disconnect", "/matrix/remove", "/matrix/code"):
            return self.matrix_form(parsed.path.rsplit("/", 1)[1], self.single(parsed.query, "persona"),
                                    self.single(parsed.query, "profile"))
        if parsed.path == "/secrets":
            return self.secrets_page(check=parsed.query == "check=1")
        if parsed.path == "/rotate-all":
            token, csrf_cookie = self.csrf()
            return self.respond(200, render_rotate_all(self.server.domain, token, self.nav_names()),
                                "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])
        if parsed.path == "/credential-set":
            return self.credential_set(parsed.query)
        if parsed.path in CONFIRM:
            return self.confirm(parsed.path, parsed.query)
        if parsed.path == "/bulk":
            return self.bulk_confirm(parsed.query)
        if parsed.path == "/archives-bulk":
            return self.archive_bulk_confirm(parsed.query)
        if parsed.path in ("/", "/status") and not parsed.query:
            return self.status_page()
        if parsed.path == "/persona":
            return self.persona_page(self.single(parsed.query, "name"))
        if parsed.path == "/create":
            with_app = self.single(parsed.query, "with")
            return self.create_page(preselect=with_app if with_app and APP_NAME.fullmatch(with_app) else None)
        if parsed.path == "/hub":
            # #691: the hub is its own page and Caddy sends /hub there. This answers only while Caddy is
            # still the older one, whose hub address leads here: a redirect to the hub would then loop.
            return self.respond(303, "Moved.\n", extra=[("Location", "/personas")])
        if parsed.path in ("/", "/personas"):
            # Old bookmarks: /?persona=<name>, /?with=hermes and the same on /personas (#477).
            return self.legacy_redirect(parsed.query) if parsed.query else self.personas_page()
        return self.respond(404, "Not found.\n")

    def legacy_redirect(self, query):
        """303 from an old dashboard link to the page that replaced it. Only validated values are carried."""
        name, with_app = self.single(query, "persona"), self.single(query, "with")
        if name and PERSONA_NAME.fullmatch(name):
            target = persona_href(name)
        elif with_app and APP_NAME.fullmatch(with_app):
            target = query_link("/create", **{"with": with_app})
        else:
            target = "/personas"
        return self.respond(303, "Moved.\n", extra=[("Location", target)])

    do_HEAD = do_GET

    def cross_site(self):
        """Why a POST is refused as possibly cross-site, or None (ADR-0009)."""
        if self.headers.get("Origin") != f"https://admin.{self.server.domain}":
            return "Refused: the change did not come from the admin console page.\n"
        fetch_site = self.headers.get("Sec-Fetch-Site")
        if fetch_site is not None and fetch_site != "same-origin":
            return "Refused: the change did not come from the admin console page.\n"
        return None

    def read_body(self):
        """The bounded urlencoded body, or (status, message)."""
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded":
            return None, (415, "Send the console's form.\n")
        if self.headers.get("Transfer-Encoding") is not None:
            return None, (411, "Length required.\n")
        length = self.headers.get("Content-Length") or ""
        if not length.isdigit():
            return None, (411, "Length required.\n")
        if int(length) > MAX_BODY:
            return None, (413, "The form is too large.\n")
        try:
            body = self.rfile.read(int(length))
        except OSError:
            return None, (400, "The form could not be read.\n")
        if len(body) != int(length):
            return None, (400, "The form could not be read.\n")
        return body, None

    def csrf_valid(self, fields):
        cookie = read_cookie(self.headers.get("Cookie"), CSRF_COOKIE, TOKEN)
        sent = fields.get("csrf") or []
        return bool(cookie) and len(sent) == 1 and hmac.compare_digest(cookie.encode(), sent[0].encode())

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path not in ADMIN_POSTS + USER_POSTS:
            return self.respond(404, "Not found.\n")
        # Origin first, then the CSRF token: nothing reaches the agent before both pass.
        refusal = self.cross_site()
        if refusal:
            return self.respond(403, refusal)
        body, failure = self.read_body()
        if failure:
            return self.respond(*failure)
        try:
            fields = parse_form(body, 2 * MAX_BULK + 4 if path in BULK_PATHS + ARCHIVE_BULK_PATHS else 64 if path == "/matrix-group-create" else MAX_APPS + 8)
        except FormError as error:
            return self.respond(400, f"{error}\n")
        if not self.csrf_valid(fields):
            return self.respond(403, "Refused: the form is out of date. Reload the console and try again.\n")
        if path in ADMIN_POSTS:
            # The agent judges each operation. The diagnostic never reaches it, so ask it first.
            error = self.ask_role("catalog") if path == "/diagnostic" else None
            if VIEWER.role == "user" or path == "/diagnostic" and not is_admin():
                return self.admin_only(error)
        if path == "/diagnostic":
            if set(fields) != {"csrf"}:
                return self.respond(400, "The form has an unexpected field.\n")
            return self.diagnostic()
        if path in MATRIX_PATHS:
            return self.matrix_post(path, fields)
        if path in MATRIX_ADMIN_PATHS:
            return self.matrix_admin_post(path, fields)
        if path in USER_MANAGEMENT_PATHS:
            return self.user_post(path, fields)
        if path in BULK_PATHS:
            return self.bulk_post(path, fields)
        if path in ARCHIVE_BULK_PATHS:
            return self.archive_bulk_post(path, fields)
        requested = None
        try:
            if path == "/create" and VIEWER.role != "user" and not self.encryption_on():
                raise FormError(NO_ENCRYPTION_NOTICE)
            catalog, current = {}, None
            allowed = FORMS[path][1]
            if "apps" in allowed or "app" in allowed:
                catalog = catalog_apps(self.agent({"op": "catalog"}))
            if "app" in allowed and set(fields) <= allowed:
                current = self.current_apps(valid_persona(one(fields, "persona")))
            request = build_request(path, fields, catalog, current)
            requested = request.get("persona") if path != "/create" else None
            result = self.agent(request)
            if path in ("/grant", "/end-access"):
                return self.respond(303, "See the persona.\n", extra=[("Location", persona_href(requested))])
            if path == "/backup-run":
                if not isinstance(result, dict) or result.get("started") is not True:
                    return self.system(error="The admin agent sent an invalid response.", status=502)
                return self.system(notice="The backup was started. Its result appears under Latest backup when it finishes.")
            if path in SECRET_PATHS and FORMS[path][0] not in SECRET_JOB_OPS:
                if not isinstance(result, dict) or not (result.get("stored") is True or result.get("done") is True):
                    return self.secrets_page(error="The admin agent sent an invalid response.", status=502)
                stored = (GITHUB_NOTICE if path == "/github-token" else RUNPOD_NOTICE if request.get("secret") == RUNPOD_SECRET else
                          "The management key was tested and stored. It cannot be shown again.")
                notice = {"/secret-set": stored, "/github-token": stored,
                          "/secret-policy": "The schedule was saved. A new limit applies at the next rotation.",
                          "/key-reminder": "The reminder was saved.",
                          "/key-reminder-remove": "The reminder was removed.",
                          "/key-reminder-done": "Checked. The reminder comes back on its next date."}[path]
                return self.secrets_page(notice=notice)
            if path in CREDENTIAL_PATHS:
                if path == "/credential-set":
                    return self.credential_saved(request["persona"], result)
                return self.credential(request["persona"], result, path == "/credential-reset")
        except FormError as error:
            if path in SECRET_PATHS:
                return self.secrets_page(error=str(error), status=400)
            if path in ENCRYPTION_PATHS:
                return self.encryption_page(error=str(error), status=400)
            if path == "/backup-run":
                return self.system(error=str(error), status=400)
            if path in ("/restore", "/delete-archive"):
                return self.archives(error=str(error), status=400)
            if path == "/create":
                return self.create_page(error=str(error), status=400)
            return self.home(error=str(error), status=400)
        except AgentError as failure:
            if path in SECRET_PATHS:
                return self.secrets_page(error=str(failure), status=failure.status)
            if path in ENCRYPTION_PATHS:
                return self.encryption_page(error=str(failure), status=failure.status)
            if path == "/create":
                return self.create_page(error=str(failure), status=failure.status)
            if path in ("/restore", "/delete-archive"):
                return self.archives(error=str(failure), status=failure.status)
            if path in ("/doctor", "/backup-run"):
                return self.system(error=str(failure), status=failure.status)
            return self.home(requested, error=str(failure), status=failure.status)
        job_id = result.get("job") if isinstance(result, dict) else None
        if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
            if path in SECRET_PATHS:
                return self.secrets_page(error="The admin agent sent an invalid response.", status=502)
            if path in ENCRYPTION_PATHS:
                return self.encryption_page(error="The admin agent sent an invalid response.", status=502)
            if path == "/doctor":
                return self.system(error="The admin agent sent an invalid response.", status=502)
            if path in ("/restore", "/delete-archive"):
                return self.archives(error="The admin agent sent an invalid response.", status=502)
            if path == "/create":
                return self.create_page(error="The admin agent sent an invalid response.", status=502)
            return self.home(requested, error="The admin agent sent an invalid response.", status=502)
        return self.respond(303, "See the job.\n", extra=[("Location", f"/job?id={job_id}")])

    def secrets_page(self, error=None, status=200, notice=None, check=False):
        """GET /secrets: names, states and dates, and the forms. A read; it shows no value."""
        try:
            result = self.agent({"op": "secrets_list"})
            result = result if isinstance(result, dict) else None
        except AgentError as failure:
            # After a save, keep its 200: a save that took over 60 seconds outlasts the statement for this list.
            result, error, status = None, error or str(failure), status if notice else failure.status
        found = None
        if check and result is not None:
            try:
                found = self.agent({"op": "secrets_check"})
            except AgentError:
                found = {}      # shown as "could not be checked"
        token, csrf_cookie = self.csrf()
        return self.respond(status, render_secrets(self.server.domain, result, token, error, notice, self.nav_names(), found),
                            "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def credential_set(self, query):
        """GET: the form to type FileBrowser's password. Changes nothing."""
        params = urllib.parse.parse_qs(query, max_num_fields=4)
        persona = (params.get("persona") or [""])[0]
        try:
            valid_persona(persona)
            if "files" not in self.current_apps(persona):
                raise FormError("FileBrowser is not enabled for that persona.")
        except FormError as error:
            return self.home(persona if PERSONA_NAME.fullmatch(persona) else None, error=str(error), status=400)
        except AgentError as failure:
            return self.home(error=str(failure), status=failure.status)
        token, csrf_cookie = self.csrf()
        return self.respond(200, render_credential_set(self.server.domain, persona, token, self.nav_names()),
                            "text/html; charset=utf-8", [("Set-Cookie", csrf_cookie)] if csrf_cookie else [])

    def credential_saved(self, persona, result):
        """Confirm a typed password was set. The page never holds the value."""
        note = ("" if not isinstance(result, dict) or result.get("config") is not False else
                '<p class="banner" role="alert">The password was set, but the saved FileBrowser config was not '
                "refreshed. The next apply or deployment refreshes it. Until then a restart of FileBrowser may "
                "bring the old password back.</p>")
        return self.respond(200, page(self.server.domain, "Haven admin: FileBrowser password set", (
            f'{note}<h2>{e(persona)}: FileBrowser password set</h2>'
            '<p>Sign in to FileBrowser as <code>admin</code> with the password you typed. You can reveal it '
            'here later, or reset it to a random one.</p>'
            f'<p><a href="{e(persona_href(persona))}">Back to {e(persona)}</a></p>'),
            heading="FileBrowser password", active="persona", personas=self.nav_names(), selected=persona),
            "text/html; charset=utf-8")

    def credential(self, persona, result, reset):
        """Answer a reveal or reset with the page that shows the password. Nothing else keeps it."""
        password = result.get("password") if isinstance(result, dict) else None
        if not isinstance(password, str) or not re.fullmatch(r"[A-Za-z0-9_-]{24,64}", password):
            return self.home(persona, error="The admin agent sent an invalid response.", status=502)
        config_ok = result.get("config") is not False
        return self.respond(200, render_credential(self.server.domain, persona, password, reset, config_ok,
                                                   self.nav_names()), "text/html; charset=utf-8")

    def refuse(self):
        self.respond(405, "Method not allowed.\n", extra=[("Allow", "GET, HEAD, POST")])

    do_PUT = do_PATCH = do_DELETE = do_OPTIONS = refuse

    def log_message(self, fmt, *args):
        # Method, path without query, status. No cookies, headers or bodies.
        if fmt.startswith('"%s" %s'):
            path = urllib.parse.urlsplit(self.path).path if isinstance(self.path, str) else "-"
            sys.stderr.write(f"{self.command} {path[:128]} {args[1]}\n")


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, domain, agent_socket, status_target=STATUS_TARGET, proxy_addr=None):
        self.proxy_addr = proxy_addr  # None: refuse every peer (fail closed)
        self.domain = domain
        self.agent_socket = agent_socket
        self.status_target = status_target
        # The "once" values of Show code forms already sent, so a reload never makes another code.
        self.used = collections.OrderedDict()
        self.used_lock = threading.Lock()
        super().__init__(address, Handler)

    def first_use(self, value):
        with self.used_lock:
            if value in self.used:
                return False
            self.used[value] = None
            while len(self.used) > 256:
                self.used.popitem(last=False)
            return True


def config(environ):
    domain = (environ.get("TLS_DOMAIN") or "").strip().lower()
    if not DOMAIN.fullmatch(domain):
        raise SystemExit("haven-admin: TLS_DOMAIN must be a DNS name.")
    port = environ.get("HAVEN_ADMIN_PORT", "8090")
    if not re.fullmatch(r"[1-9][0-9]{3,4}", port) or int(port) > 65535:
        raise SystemExit("haven-admin: HAVEN_ADMIN_PORT must be 1000-65535.")
    agent_socket = environ.get("HAVEN_ADMIN_SOCKET", "/run/haven-admin/agent.sock")
    if not agent_socket.startswith("/"):
        raise SystemExit("haven-admin: HAVEN_ADMIN_SOCKET must be an absolute path.")
    return domain, int(port), agent_socket


def status_target(environ):
    """(host, port) of the status service from HAVEN_ADMIN_STATUS, default status:8088."""
    match = STATUS_HOSTPORT.fullmatch(environ.get("HAVEN_ADMIN_STATUS", "status:8088"))
    if not match or int(match.group(2)) > 65535:
        raise SystemExit("haven-admin: HAVEN_ADMIN_STATUS must be host:port.")
    return match.group(1), int(match.group(2))


def proxy_addr(environ):
    """Caddy's pinned IPv4 address on the admin network. Missing or invalid is fatal (fail closed)."""
    raw = environ.get("HAVEN_ADMIN_PROXY_ADDR", "")
    try:
        address = ipaddress.IPv4Address(raw)
    except ValueError:
        raise SystemExit("haven-admin: HAVEN_ADMIN_PROXY_ADDR must be Caddy's pinned IPv4 address.") from None
    if str(address) != raw or address.is_unspecified or address.is_loopback or address.is_multicast:
        raise SystemExit("haven-admin: HAVEN_ADMIN_PROXY_ADDR must be Caddy's pinned IPv4 address.")
    return raw


def main():
    if os.geteuid() == 0:
        print("haven-admin: refusing to run as root.", file=sys.stderr)
        return 1
    domain, port, agent_socket = config(os.environ)
    server = Server(("0.0.0.0", port), domain, agent_socket, status_target(os.environ), proxy_addr(os.environ))  # internal network, reached only through Caddy
    print(f"haven-admin: listening on {port}", file=sys.stderr, flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
