#!/usr/bin/env python3
"""haven-admin-agent: the web console's only privileged path (ADR-0009).

A root systemd service on a Unix socket, never TCP. Each connection sends one
JSON object (at most 4 KiB) naming an allowlisted operation with typed fields,
and receives one JSON object. Only UID 0 (the haven-admin CLI) and the admin
UID may call it, checked with SO_PEERCRED. Write operations run the existing
persona scripts with fixed argument vectors and a cleared environment, never
through a shell, one at a time under the host lock that the deploy-time
persona-reconcile.sh also takes (handed to persona-encrypt.sh as an inherited
descriptor, which verifies it). Every request is appended to a root-only
audit log. app_credential_reveal and app_credential_reset (ADR-0009, #352) answer in
the response and never record the password. Python standard library only.

Who may run what is RULES (ADR-0016, #686). The web console passes on the auth
service's signed statement of who is signed in, and the agent checks it itself.
Root on the command line, told apart by SO_PEERCRED alone, needs none.
"""
import argparse
import calendar
import collections
import concurrent.futures
import datetime
import errno
import fcntl
import grp
import importlib.util
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import tempfile
import time
import threading
import unicodedata
from pathlib import Path

MAX_REQUEST = 4096
MAX_IDENTITY = 1200      # the statement, which does not count towards MAX_REQUEST
MAX_APPS = 16
# Bulk disable and archive (#478): at most this many personas in one request and one job.
MAX_BULK = 20
MAX_JOBS = 64
MAX_CONNECTIONS = 16
LIST_WORKERS = 4           # personas `list` checks side by side; the Pi has four cores and other work (#713)
MAX_OUTPUT_BYTES = 64 * 1024
MAX_OUTPUT_LINES = 200
# doctor.sh prints one line per check, so its parsed report gets a larger bound.
DOCTOR_MAX_BYTES = 256 * 1024
DOCTOR_MAX_LINES = 3000
DOCTOR_MAX_ITEMS = 300
DOCTOR_MAX_TEXT = 300
DOCTOR_TIMEOUT = 900
STEP_TIMEOUT = 900
# persona-encrypt.sh copies a persona's whole data directory (#490). A killed run
# leaves nothing half-done that a rerun cannot resume.
ENCRYPT_TIMEOUT = 6 * 3600
DELETE_TIMEOUT = 6 * 3600  # a secure delete overwrites every file of a large archive
READ_TIMEOUT = 60
FORGET_TIMEOUT = 6 * 3600 + 600  # the unit's own TimeoutStartSec is 6h; prune is slow on a Pi
CLEAN_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# Same rules as persona_valid_name and persona-app-check.py APP_NAME. Canvas is
# refused because provision-persona.sh refuses it through a declaration.
PERSONA_NAME = re.compile(r"[a-z][a-z0-9-]{0,25}")
RESERVED_PERSONAS = frozenset({"backup", "deploy", "hermes", "ollama", "webui", "canvas"})
APP_NAME = re.compile(r"[a-z][a-z0-9-]{0,15}")
RESERVED_APPS = frozenset({"persona", "projects"})
JOB_ID = re.compile(r"[0-9a-f]{32}")
# ADR-0014 secret manager (#571). The console never holds a stored value: these shapes are the only
# text that crosses the socket, and a pasted value is passed to the tool on standard input only.
OPENROUTER_KEY = re.compile(r"sk-or-[A-Za-z0-9_-]{16,200}")
MANAGEMENT_SECRET = "openrouter-management"
RUNPOD_SECRET = "runpod-api"
GITHUB_TOKEN = re.compile(r"github_pat_[A-Za-z0-9_]{30,240}")  # fine-grained only
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.\.?$)[A-Za-z0-9._-]{1,100}")
GITHUB_PRESETS = ("read", "code")
# Another provider's key is refused by its prefix, so it is never sent to RunPod. The tool checks again.
RUNPOD_KEY = re.compile(r"(?!sk-|github_pat_|gh[pousr]_)[A-Za-z0-9_-]{32,200}")
REMINDER_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
REMINDER_USE = re.compile(r"[A-Za-z0-9 .,()/-]{1,80}")
REMINDER_DATE = re.compile(r"(20[2-9][0-9])-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])")
# Text shaped like a key: a known prefix or a long mixed token. The tool applies the same rule again.
KEY_SHAPED = re.compile(r"(?i)\b(sk-|github_pat_|gh[pousr]_|xox[a-z]-|tskey-|akia|bearer|-----begin)|"
                        r"(?=[A-Za-z0-9_+/=-]*[0-9])(?=[A-Za-z0-9_+/=-]*[A-Za-z])[A-Za-z0-9_+/=-]{20,}")
SECRETS_TIMEOUT = 120
RUNPOD_TIMEOUT = 280  # recreates Open WebUI, twice if it puts the old key back; under the console's 300 s wait
KEY_STEPS = {"token_delete": "delete-github", "key_create": "create", "key_disable": "disable", "key_enable": "enable", "key_delete": "delete",
             "canvas_key_create": "create", "canvas_key_disable": "disable", "canvas_key_enable": "enable", "canvas_key_delete": "delete"}
# The OpenRouter key each app has of its own (#600): the app, then the start of its record's name in the store.
KEY_APPS = {"hermes": "openrouter-persona-", "canvas": "openrouter-canvas-"}
# A key step that fails never fails the persona change (ADR-0014): the job is reported as completed.
SOFT_STEPS = frozenset(KEY_STEPS)
LOCK_STEPS = SOFT_STEPS | {"rotate", "create", "canvas_rotate", "canvas_create", "cloudflare_dns", "cloudflare_r2"}
# The Cloudflare keys the console may rotate (#622): the name in the store and the one fixed tool command.
CLOUDFLARE_KEYS = {"dns": ("cloudflare-dns", "rotate-dns"), "r2": ("cloudflare-r2", "rotate-r2")}
CLOUDFLARE_MANAGEMENT = "cloudflare-management"
CHECK_CODES = ("shared", "infrastructure", "changed", "unreadable")
ROTATE_ALL_PHRASE = "rotate everything"
CHECK_VARIABLE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
CLOUDFLARE_USES = {"cloudflare-dns": "Caddy: HTTPS certificates", "cloudflare-r2": "Backups: the R2 bucket",
                   CLOUDFLARE_MANAGEMENT: "Creates and deletes the other two"}
STALE_SECONDS = 3 * 86400
OVERDUE_GRACE = 2 * 86400  # a due key waits for its quiet hour (#572)
GITHUB_NEW_TOKEN = "https://github.com/settings/personal-access-tokens/new"
RENEW_LINKS = {MANAGEMENT_SECRET: "https://openrouter.ai/settings/management-keys",
               RUNPOD_SECRET: "https://console.runpod.io/user/settings"}
# The key list and health results of the tool (#650, #651). Only these names, words and links pass on.
KEY_NAMES = frozenset({MANAGEMENT_SECRET, RUNPOD_SECRET, "cloudflare-management", "cloudflare-dns", "cloudflare-r2",
                       "tailscale-auth-key", "pr-update-token"})
PERSONA_KEY_PREFIXES = tuple(KEY_APPS.values()) + ("github-persona-",)
KEY_TEXT = re.compile(r"[A-Za-z0-9 _'().,:/-]{1,80}")
KEY_LINKS = frozenset(RENEW_LINKS.values()) | {
    GITHUB_NEW_TOKEN, "https://openrouter.ai/settings/keys", "https://dash.cloudflare.com/?to=/:account/api-tokens",
    "https://dash.cloudflare.com/?to=/:account/r2/api-tokens", "https://login.tailscale.com/admin/settings/keys"}
KEY_HEALTH = ("works", "rejected", "provider unreachable", "cannot be checked", "not set up", None)
KEY_HANDLING = ("rotated", "pasted", "reminder")
REJECTED_REASON = "rejected by the provider"
KEY_TEST_TIMEOUT = 600  # each provider call gives up after 10 s, and a silent provider is asked only once
# Matrix accounts for Hermes profiles (ADR-0015, #632): the name rules of persona-matrix.py, which checks again.
MATRIX_ACCOUNT = re.compile(r"[a-z][a-z0-9._-]{0,31}")
MATRIX_PROFILE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
MATRIX_SERVER = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
MATRIX_CODE = re.compile(r"[ABCDEFGHJKLMNPQRSTUVWXYZ2-9]{10}")
MATRIX_STATES = ("none", "adding", "connected", "disconnected", "cleanup_pending", "missing")
MATRIX_CHAT = ("syncing", "not-syncing", "not-connected", "unserved", "down", "stopped", "parked", "missing", "unknown")
# Whether a profile has a model key, and what connecting did about it. Anything else says nothing.
MATRIX_MODEL = ("ok", "none", "unknown")
MATRIX_MODEL_DONE = {
    "shared": " The profile uses the persona's OpenRouter key and shares its monthly limit.",
    "own": " The profile keeps its own model key or provider.",
    "none": " The profile has no model key and the persona has none to give, so its chats fail until one is set.",
    "skipped": (" A change of the persona's key is unfinished, so no key was copied. When it has finished, "
                "Disconnect, then Connect again."),
    "unknown": (" Haven could not tell whether the profile has a model key, so it copied none. If its chats fail, "
                "set a key or a provider for it in Hermes."),
}
MATRIX_DOWN_STATES = ("matrix_off", "directory_locked", "not_answering", "not_set_up", "busy")
MATRIX_STEPS = {"matrix_profile_connect": "matrix_connect", "matrix_profile_disconnect": "matrix_disconnect",
                "matrix_profile_remove": "matrix_remove"}
MATRIX_MAX_PERSONAS = 50
MATRIX_CLEANUP_TIMEOUT = 15      # the Status page waits for it
# Why matrix-cleanup.py says an account is still open. Anything else is "other".
MATRIX_REASONS = frozenset({"busy", "matrix_off", "directory_locked", "not_healthy", "not_answering", "rate_limited",
                            "server_error", "owner_not_set", "not_a_persona_account", "room_shared", "file_left",
                            "still_active", "devices_left", "uploads_left", "room_left", "not_confirmed_by_server", "host_command_failed"})
MATRIX_MAX_ROWS = 60  # the tool's 50 profiles, default and accounts whose profile is gone
MATRIX_LIST_TIMEOUT = 60  # one persona; its list asks each connected profile's container
MATRIX_LIST_BUDGET = 150  # every persona together, inside the console's 300 s wait
# The first account of a persona builds its Hermes with the Matrix libraries: up to an hour on the Pi.
MATRIX_JOB_TIMEOUT = 2 * 3600
# persona-matrix.py and matrix-admin.py answer with fixed codes. Nothing else they print reaches the owner.
MATRIX_ERRORS = {
    "busy": "Another persona or Matrix change is running. Try again when it finishes.",
    "matrix_off": "Matrix is turned off on this host.",
    "directory_locked": "The Matrix data directory is locked or not encrypted.",
    "not_healthy": "The Matrix server is not healthy.",
    "not_answering": "The Matrix server did not answer.",
    "not_set_up": "The Matrix server has no accounts set up yet.",
    "rate_limited": "The Matrix server is limiting requests. Wait a few minutes.",
    "server_error": "The Matrix server refused a request.",
    "owner_not_set": "No Matrix account is marked as the owner's. Mark yours under Accounts first.",
    "no_owner": "That persona has no readable owner. See persona-owner.py status on the host.",
    "no_linked_account": "Its owner has no linked Matrix account. An admin links one on the Users page.",
    "service_account": "Haven's own service account cannot be changed.",
    "persona_account": "That account belongs to a persona. Manage it under Agents.",
    "removed_account": "That account was removed for good.",
    "owner_account": "The owner's account cannot be disabled or removed.",
    "disabled_account": "That account is disabled. Enable it first.",
    "unknown_device": "That device is already signed out.",
    "bad_display_name": "That display name cannot be used.",
    "bad_password": "Use a password of 16 to 128 printable characters.",
    "bad_group_name": "That group name cannot be used.",
    "too_many_members": "A group can have at most 20 members.",
    "unknown_group": "There is no such group.",
    "persona_room": "That chat belongs to an agent. Manage it under Agents.",
    "not_haven_group": "That group was made in an app: its members are managed there.",
    "group_has_no_admin": "Every admin has left the group. It can only be deleted.",
    "group_admin": "The group's admin cannot be removed.",
    "banned_from_group": "That person is banned from the group. Lift the ban in the app first.",
    "delete_unfinished": "The server is still deleting it. Delete it again later to check.",
    "delete_failed": "The server did not delete it. Delete it again.",
    "unknown_persona": "There is no such persona.",
    "no_hermes": "The persona does not have Hermes.",
    "persona_locked": "The persona is locked. Unlock it on the Encryption page.",
    "persona_not_encrypted": "Only an encrypted persona can connect. Encrypt it on the Encryption page.",
    "bad_profile": "That is not a profile name Haven accepts.",
    "unknown_profile": "That profile is no longer there.",
    "bad_name": "That is not an account name Haven accepts.",
    "name_taken": "That account name is already used. Choose another.",
    "reserved_name": "That name is reserved. Choose another.",
    "name_removed": "That name belonged to a removed account and can never be used again.",
    "profile_has_account": "This profile already has another account. Remove it first.",
    "already_connected": "This profile is already connected.",
    "too_many_accounts": "A persona can have at most four Matrix accounts.",
    "unknown_account": "This profile has no Matrix account.",
    "not_confirmed": "The typed name is not this account's name. Nothing was changed.",
    "cleanup_pending": "An earlier removal of this name has not finished. Haven retries it.",
    "restart_needed": "The persona's Hermes must restart. Confirm the restart and try again.",
    "restart_failed": "The persona's Hermes could not be restarted. Run this again.",
    "not_connected": "This profile is not connected.",
    "not_syncing": "The profile's chat is not syncing yet. Wait a minute and try again.",
    "code_failed": "A code could not be made. Try again in a minute.",
    "not_a_persona_account": "That account is not a persona's and was left alone.",
    "devices_left": "The server still lists a signed-in device. Run this again.",
    "unsafe_files": "The profile's files are not what Haven expects, so it changed nothing in them.",
    "old_store": "The profile has an older Matrix key store that must be removed first.",
    "record_unreadable": "Haven's record of Matrix accounts could not be read.",
    "store_unavailable": "The secret store could not be used.",
    "service_account_conflict": "Haven's Matrix service account cannot be used. It needs repair on the host.",
    "setup_failed": "The Matrix server could not be set up.",
    "host_command_failed": "A command on the host failed.",
    "interrupted": "It was interrupted. Run it again.",
}
MATRIX_FAILED = "The Matrix command failed."
# People who can sign in (#687). The names and codes of haven-users.py.
USER_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
USER_RESERVED = re.compile(r"(admin|idm_.*|haven.*|anonymous)")
USERS_TIMEOUT = 120
USER_ERRORS = {
    "kanidm_off": "The login server is off, so nothing was changed.",
    "password_login": "Haven asks for its old password at the moment, so nothing was changed. "
                      "On the host: sudo ./scripts/kanidm.py sign-in on",
    "not_answering": "The login server is not answering, so nothing was changed.",
    "no_token": "The login server's token does not work. On the host: sudo ./scripts/kanidm.py setup",
    "busy": "Another change to people or personas is running. Try again when it ends.",
    "not_admin": "You are no longer an enabled admin, so nothing was changed.",
    "unknown_person": "There is no such person. Reload the page.",
    "bad_name": "A name is lowercase letters, digits, - or _, starts with a letter, and is not a built-in one.",
    "name_taken": "The login server refused that name. It may be in use.",
    "exists": "There is a person with that name already. Use Reset sign-in or Change role on their row.",
    "wrong_name": "The typed name does not match.",
    "last_admin": "They are the last enabled admin who can sign in, so nothing was changed. "
                  "Another admin must set up a sign-in first.",
    "owner_of_haven": "Only the owner of Haven can reset their own sign-in, and they cannot be disabled, "
                      "demoted or removed.",
    "owns": "They own a persona or an archive. Move or delete those first.",
    "owner_unreadable": "A persona or archive has an unreadable owner, which may be them. Nothing was changed.",
    "owner_record": "The record of persona owners could not be read. Nothing more was changed.",
    "reset_last_admin": "Nothing was removed: until they used the new link, no admin could sign in. Invite a "
                        "second admin first, or on the host: sudo ./scripts/kanidm.py setup-link NAME",
    "owner_unknown": "It could not be told whose account that is.",
    "matrix_unconfirmed": "Matrix did not answer, or could not confirm their account. Nothing was removed.",
    "matrix_not_erased": "Not everything was confirmed removed from Matrix. They stay disabled: use Finish removal.",
    "removing": "Their removal is unfinished. Finish it first.",
    "account_taken": "One of their Matrix accounts is now recorded as somebody else's, a persona's or the "
                     "owner of Haven's, so nothing was removed.",
    "not_removed": "Their old sign-in was not confirmed removed, and no link was made. Reset it again.",
    "not_ended": "The change was made, but their open sessions were not ended. Run a deploy, or try again.",
    "no_owners": "Personas have no owners yet, so nothing was done. On the host: "
                 "sudo ./scripts/persona-owner.py assign NAME",
    "timeout": "It did not finish in time. Check the Users page before trying again.",
    "kanidm_refused": "The login server refused a step. Check the Users page before trying again.",
    "internal": "The change could not be completed. Check the Users page before trying again.",
}
# Server, Accounts and Groups (#646), over matrix-admin.py. It alone holds the admin token.
MATRIX_ACCOUNT_CHANGES = ("matrix_account_create", "matrix_password_reset", "matrix_account_update",
                          "matrix_device_remove", "matrix_account_remove")
MATRIX_GROUP_CHANGES = ("matrix_group_create", "matrix_group_members", "matrix_group_delete")
MATRIX_ROOM = re.compile(r"![!-~]{1,254}")
MATRIX_MAX_MEMBERS = 20
MATRIX_UNSURE = frozenset({"timeout", "failed", "not_answering", "server_error", "interrupted", "not_confirmed_by_server"})
MATRIX_MAY_HAVE = " It may have happened: check the list before trying again."
MATRIX_DEVICE = re.compile(r"[ -~]{1,255}")
MATRIX_PASSWORD = re.compile(r"[A-Za-z0-9_-]{24}")      # what the tool generates
MATRIX_VERSION = re.compile(r"[0-9A-Za-z.+_-]{1,40}")
MATRIX_MAX_ACCOUNTS, MATRIX_MAX_DEVICES = 200, 100
MATRIX_CHANGE_TIMEOUT = 900      # the first change after `enable` restarts the server twice
MATRIX_HEALTH_TRIES, MATRIX_HEALTH_WAIT = 60, 3
MATRIX_DONE = {"matrix_account_update": "Saved.", "matrix_device_remove": "Signed out.",
               "matrix_account_remove": "Removed. The name can never be used again.",
               "matrix_group_create": "Group made.", "matrix_group_delete": "Deleted. Phones may keep copies."}
INT_FIELDS = {"interval_days": (7, 365), "hour": (0, 23), "limit": (1, 500)}
COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
# Archive directory names, as persona-archive.sh creates them (#445): <persona>-<UTC time>.
ARCHIVE_NAME = re.compile(r"([a-z][a-z0-9-]{0,25})-([0-9]{8})T([0-9]{6})Z")
# One line of persona-restore.sh --list: name, persona, UTC time, bytes, encrypted.
ARCHIVE_LINE = re.compile(
    r"([a-z][a-z0-9-]{0,25}-[0-9]{8}T[0-9]{6}Z)\t([a-z][a-z0-9-]{0,25})\t"
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)\t([0-9]{1,15})\t(yes|no)")
MAX_ARCHIVES = 500
# App credentials (#352): FileBrowser's admin password only, as provision-persona.sh
# records it. The record is 32 URL-safe characters; the bound is wider for safety.
CREDENTIAL_APPS = frozenset({"files"})
PASSWORD_RECORD = re.compile(rb"[A-Za-z0-9_-]{24,64}\n?")
# A password the owner types (#352): the same shape the provisioner accepts for the
# record, so provision-persona.sh renders the config for it. 24 to 64 characters.
TYPED_PASSWORD = re.compile(r"[A-Za-z0-9_-]{24,64}")
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
FILEBROWSER = "/home/filebrowser/filebrowser"
# The literal declaration format provision-persona.sh --declaration accepts.
DECLARATION = re.compile(
    r"PERSONA_ID=([a-z][a-z0-9-]*)\n"
    r"PERSONA_APPS=((?:[a-z][a-z0-9-]*(?:,[a-z][a-z0-9-]*)*)?)"
    r"(?:\nPERSONA_INTERNET=(true|false|lan|tailscale))?"
    r"(?:\nPERSONA_CAPABILITIES=([a-z][a-z0-9-]*(?:,[a-z][a-z0-9-]*)*))?"
    r"(?:\nPERSONA_OWNER=([!-~]*))?\n?"
)
IDENTITY = re.compile(
    r"persona=([a-z][a-z0-9-]*) uid=([1-9][0-9][0-9]) gid=[1-9][0-9][0-9]"
    r" apps=[a-z][a-z0-9,-]*(?: internet=(?:true|false|lan|tailscale))? data_dir=/\S+"
)
ROUTE_LINE = re.compile(r"([a-z][a-z0-9-]{0,15}) ([a-z][a-z0-9-]{0,62}) \d+ \S+ \d+")
CONTAINER_SERVICE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,62}")
CONTAINER_STATE = re.compile(r"[a-z]{1,16}")
# One line a container. The labels come out as JSON strings, so no label can start a line of its own.
CONTAINER_FORMAT = ('{{json (.Label "com.docker.compose.project")}}\t'
                    '{{json (.Label "com.docker.compose.service")}}\t{{.State}}')

# Best-effort masking of secret-shaped values in script output. The output is
# still returned only to the owner and never written to the audit log.
_SECRET_ASSIGN = re.compile(
    r"(?i)\b([A-Z0-9_.-]*(?:token|secret|passw(?:or)?d|api[_-]?key|private[_-]?key|"
    r"credential|authorization|cookie|session)[A-Z0-9_.-]*)(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)"
)
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")
_LONG_SECRETISH = re.compile(r"\b(?=[A-Za-z0-9+/_=-]*[0-9])(?=[A-Za-z0-9+/_=-]*[A-Za-z])[A-Za-z0-9+/_=-]{32,}\b")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# Credentials embedded in a URL (scheme://user:secret@host) and PEM private key headers.
_URL_CREDENTIAL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/@]+@")
_PEM_PRIVATE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")


class Refused(Exception):
    """A request refused with a fixed (code, message). Never echoes input."""


def _load_script(name, file):
    """A module of its own from this checkout's scripts/."""
    spec = importlib.util.spec_from_file_location(name, str(Path(__file__).resolve().parents[2] / "scripts" / file))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


haven_statement = _load_script("haven_statement", "haven_statement.py")
haven_log = _load_script("haven_log", "../kanidm/log.py")      # the record of sign-ins (#689)
MAX_OPENED = 20
OPENER = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
USER_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
Caller = collections.namedtuple("Caller", "role user")      # role: cli, admin or user


def redact(raw, max_bytes=MAX_OUTPUT_BYTES, max_lines=MAX_OUTPUT_LINES):
    """Mask secret-shaped values in bounded script output; return its last lines."""
    text = _CONTROL.sub("", raw[-max_bytes:].decode("utf-8", errors="replace"))
    text = _PEM_PRIVATE.sub("<redacted>", _URL_CREDENTIAL.sub(lambda m: m.group(1) + "<redacted>@", text))
    text = _BEARER.sub(lambda m: m.group(1) + " <redacted>", text)
    text = _SECRET_ASSIGN.sub(lambda m: m.group(1) + m.group(2) + "<redacted>", text)
    return _LONG_SECRETISH.sub("<redacted>", text).splitlines()[-max_lines:]


UTCNOW = "%Y-%m-%dT%H:%M:%SZ"


class Config:
    """Every path and identity the agent uses. Tests inject their own."""

    def __init__(self, app_dir, declarations, socket_path, audit_log, lock_path, **more):
        self.app_dir = Path(app_dir)
        self.scripts = self.app_dir / "scripts"
        self.apps_dir = self.app_dir / "persona-apps"
        self.declarations = Path(declarations)
        self.socket_path = Path(socket_path)
        self.audit_log = Path(audit_log)
        self.lock_path = Path(lock_path)
        backup_log = more.pop("backup_log", None)
        self.backup_log = Path(backup_log) if backup_log else None
        self.admin_uid = more.pop("admin_uid", None)
        self.admin_gid = more.pop("admin_gid", None)
        # ADR-0013 option B (#532): first ID of the userns-remap range, from
        # HAVEN_USERNS_BASE only. 0 is the rootful runtime and changes nothing.
        self.userns_base = validated_userns_base(more.pop("userns_base", 0))
        # HAVEN_DATA_DIR, where <persona>_data/.secrets holds the root-only records.
        data_dir = more.pop("data_dir", None)
        self.data_dir = Path(data_dir) if data_dir else None
        # Files that decide storage and apps must belong to this UID (root).
        self.owner_uid = more.pop("owner_uid", 0)
        # The one peer that is the command line and needs no statement: root, as SO_PEERCRED reports it.
        self.cli_uid = 0
        # ADR-0016: the auth service's public key, and the record of owners, grants and moves (#684).
        self.statement_key = more.pop("statement_key", None) or haven_statement.PUBLIC_KEY
        self.owner_record = Path(more.pop("owner_record", None) or "/etc/haven/owners/state.json")
        self.docker = list(more.pop("docker", None) or ["docker", "--host", "unix:///var/run/docker.sock"])
        # Read-only query of the deploy unit's job results (deploy_status).
        self.journalctl = list(more.pop("journalctl", None) or ["journalctl"])
        # Persona encryption (#490, ADR-0009/0011): the host marker and the read-only tools
        # that report readiness. Tests inject their own.
        self.marker = Path(more.pop("marker", None) or "/etc/haven/persona-encryption")
        self.systemctl = list(more.pop("systemctl", None) or ["systemctl"])
        self.findmnt = list(more.pop("findmnt", None) or ["findmnt"])
        self.dumpe2fs = list(more.pop("dumpe2fs", None) or ["dumpe2fs"])
        self.crypto_check = list(more.pop("crypto_check", None) or ["python3", "-I", "-c", "import cryptography"])
        self.install = list(more.pop("install", None) or ["/usr/bin/install"])
        # One doctor run at a time, on its own lock so it never blocks persona changes.
        keys_lock = more.pop("keys_lock_path", None)
        self.keys_lock_path = Path(keys_lock) if keys_lock else self.lock_path.with_name("haven-admin-keys.lock")
        doctor_lock = more.pop("doctor_lock_path", None)
        self.doctor_lock_path = Path(doctor_lock) if doctor_lock else self.lock_path.with_name("haven-admin-doctor.lock")
        # One manual backup start at a time, on its own lock (#429).
        backup_lock = more.pop("backup_lock_path", None)
        self.backup_lock_path = Path(backup_lock) if backup_lock else self.lock_path.with_name("haven-admin-backup.lock")
        # HAVEN_LOG_DIR/deploy holds <sha>.log, the deploy unit's run logs (deploy_log, #429).
        deploy_log_dir = more.pop("deploy_log_dir", None)
        self.deploy_log_dir = Path(deploy_log_dir) if deploy_log_dir else None
        # The secret store (ADR-0014, #571). Only file names are looked at here, never contents.
        self.secrets_dir = Path(more.pop("secrets_dir", None) or "/etc/haven/secrets")
        # Removal from backups (#508): the unit's state directory, the group it reads the request as, and
        # the longest the agent waits for it. Tests inject their own.
        forget_dir = more.pop("forget_dir", None)
        self.forget_dir = Path(forget_dir or "/var/lib/haven-backup")
        self.forget_gid = more.pop("forget_gid", None)
        self.forget_timeout = more.pop("forget_timeout", None) or FORGET_TIMEOUT
        if more:
            raise TypeError("unknown Config option")
        # UID 0 is the CLI; the admin UID, when configured, is the web console.
        # Under remap the console presents EXACTLY base + admin_uid: an exact
        # member, never a range, and only when an admin UID is configured.
        self.allowed_uids = {0} | ({self.admin_uid} if self.admin_uid is not None else set())
        if self.userns_base and any(i is not None and not 0 < i < 65536 for i in (self.admin_uid, self.admin_gid)):
            raise RuntimeError("admin IDs must lie inside the 65536-ID remap range")
        if self.userns_base and self.admin_uid is not None:
            self.allowed_uids.add(self.userns_base + self.admin_uid)


def _resolve(app_dir, names):
    """Resolve the named settings with the one shared resolver. Values only, absolute paths."""
    lib = Path(app_dir) / "scripts/lib/haven-env.sh"
    script = 'set -e; source "$1"; shift; for n in "$@"; do printf "%s\\0" "${!n}"; done'
    out = subprocess.run(
        ["bash", "-c", script, "haven-env", str(lib), *names],
        env={"PATH": CLEAN_PATH, "LC_ALL": "C"}, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=True,
    ).stdout.decode()
    values = out.split("\0")[:len(names)]
    if len(values) != len(names) or not all(value.startswith("/") for value in values):
        raise RuntimeError("haven-env.sh did not resolve absolute paths")
    return values


def resolve_layout(app_dir):
    """Resolve HAVEN_DATA_DIR and BACKUP_LOG with the one shared resolver."""
    data_dir, backup_log = _resolve(app_dir, ("HAVEN_DATA_DIR", "BACKUP_LOG"))
    return data_dir, backup_log


def validated_userns_base(value):
    """0 (rootful) or a plain int 65536..4294901759. Anything else is an error."""
    if isinstance(value, str):
        if value in ("", "0"):
            return 0
        if not re.fullmatch(r"[1-9][0-9]{0,9}", value):
            raise RuntimeError("HAVEN_USERNS_BASE must be a decimal mapped-ID offset")
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise RuntimeError("HAVEN_USERNS_BASE must be a decimal mapped-ID offset")
    if value != 0 and not 65536 <= value <= 4294901759:
        raise RuntimeError("HAVEN_USERNS_BASE is outside the valid mapped-ID range")
    return value


def config_from_environment():
    app_dir = os.environ.get("HAVEN_ADMIN_APP_DIR") or str(Path(__file__).resolve().parents[2])
    data_dir, backup_log = resolve_layout(app_dir)
    (log_dir,) = _resolve(app_dir, ("HAVEN_LOG_DIR",))

    def optional_id(name):
        value = os.environ.get(name, "")
        if not value:
            return None
        if not re.fullmatch(r"[1-9][0-9]{0,9}", value):
            raise RuntimeError(f"{name} must be a positive numeric ID")
        return int(value)

    return Config(
        app_dir=app_dir,
        declarations=os.environ.get("HAVEN_PERSONA_DECLARATIONS", "/etc/haven/personas"),
        socket_path=os.path.join(data_dir, "admin-agent", "agent.sock"),
        audit_log=os.path.join(data_dir, "admin-audit", "audit.log"),
        data_dir=data_dir,
        lock_path="/run/haven-persona-apply.lock",
        backup_log=backup_log,
        deploy_log_dir=os.path.join(log_dir, "deploy"),
        admin_uid=optional_id("HAVEN_ADMIN_UID"),
        admin_gid=optional_id("HAVEN_ADMIN_GID"),
        userns_base=os.environ.get("HAVEN_USERNS_BASE", ""),
    )


# --------------------------------------------------------------------------
# Request validation
# --------------------------------------------------------------------------

def valid_persona(value):
    if not isinstance(value, str) or not PERSONA_NAME.fullmatch(value) or value in RESERVED_PERSONAS:
        raise Refused("invalid_field", "Use a non-reserved lowercase persona name.")
    return value


def reviewed_apps(cfg):
    """Reviewed definitions: persona-apps/<app>/compose.yml, a regular file."""
    apps = {}
    try:
        entries = sorted(os.listdir(cfg.apps_dir))
    except OSError:
        return apps
    for name in entries:
        if not APP_NAME.fullmatch(name) or name in RESERVED_APPS:
            continue
        base = cfg.apps_dir / name
        try:
            if not stat.S_ISDIR(os.lstat(base).st_mode):
                continue
            if not stat.S_ISREG(os.lstat(base / "compose.yml").st_mode):
                continue
        except OSError:
            continue
        routed = False
        try:
            routed = stat.S_ISREG(os.lstat(base / "route").st_mode)
        except OSError:
            pass
        apps[name] = {"app": name, "browser_route": routed}
    return apps


CAPABILITY_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
MAX_CAPABILITIES = 10


def reviewed_capabilities(cfg):
    """{id: entry} from the reviewed catalog (hermes/capabilities/, #602). Only labels and words, never a command."""
    root = cfg.app_dir / "hermes/capabilities"
    found = {}
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return found
    for name in names:
        if not CAPABILITY_ID.fullmatch(name):
            continue
        try:
            data = json.loads((root / name / "capability.json").read_bytes()[:4096])
        except (OSError, ValueError):
            continue
        words = [data.get(k) for k in ("label", "description", "subject")] if isinstance(data, dict) else []
        if (len(words) == 3 and all(isinstance(w, str) and 0 < len(w) <= 200 and w.isprintable() for w in words)
                and data.get("network") in ("none", "internet")):
            found[name] = {"id": name, "label": words[0], "description": words[1], "subject": words[2],
                           "network": data["network"]}
        if len(found) == MAX_CAPABILITIES:
            break
    return found


def make_validators(cfg):
    def capabilities(value):
        catalog = reviewed_capabilities(cfg)
        if not (isinstance(value, list) and len(value) <= MAX_CAPABILITIES
                and all(isinstance(c, str) and c in catalog for c in value) and len(set(value)) == len(value)):
            raise Refused("invalid_field", "Choose each capability once, from the reviewed catalog.")
        return value

    def apps(value):
        if not isinstance(value, list) or not 1 <= len(value) <= MAX_APPS:
            raise Refused("invalid_field", f"Give 1 to {MAX_APPS} apps.")
        catalog = reviewed_apps(cfg)
        seen = []
        for app in value:
            if not isinstance(app, str) or app not in catalog or app in seen:
                raise Refused("invalid_field", "Declare each app once, using a reviewed persona-apps definition.")
            seen.append(app)
        return seen

    def internet(value):
        # true (Internet), false (Off), or the words "lan" or "tailscale" (#567).
        if not isinstance(value, bool) and value not in ("lan", "tailscale"):
            raise Refused("invalid_field", "internet must be true, false, \"lan\" or \"tailscale\".")
        return value

    def job_id(value):
        if not isinstance(value, str) or not JOB_ID.fullmatch(value):
            raise Refused("invalid_field", "Unknown job id.")
        return value

    def confirm(value):
        # The name the owner typed. parse_request also requires it to equal persona.
        if not isinstance(value, str) or not PERSONA_NAME.fullmatch(value):
            raise Refused("invalid_field", "Type the persona's name to confirm.")
        return value

    def credential_app(value):
        if not isinstance(value, str) or value not in CREDENTIAL_APPS:
            raise Refused("invalid_field", "Only the files app has a credential to show or reset.")
        return value

    def archive(value):
        match = ARCHIVE_NAME.fullmatch(value) if isinstance(value, str) else None
        if not match or match.group(1) in RESERVED_PERSONAS:
            raise Refused("invalid_field", "Use an archive name of the form <persona>-<UTC timestamp>.")
        return value

    def password(value):
        # Never echoes the value, and the request is never logged with it.
        if not isinstance(value, str) or not TYPED_PASSWORD.fullmatch(value):
            raise Refused("invalid_field", "Use 24 to 64 letters, digits, hyphens or underscores.")
        return value

    def sha(value):
        if not isinstance(value, str) or not COMMIT_SHA.fullmatch(value):
            raise Refused("invalid_field", "Use a full 40-character lowercase commit SHA.")
        return value

    def phrase(value):
        # The exact words the owner typed to turn encryption on for new personas.
        if not isinstance(value, str) or value != ENABLE_PHRASE:
            raise Refused("invalid_field", "Type the confirmation phrase exactly.")
        return value

    def bulk(check):
        # A bounded list, each name checked by the single-persona rule, each once (#478).
        def validate(value):
            if not isinstance(value, list) or not 1 <= len(value) <= MAX_BULK:
                raise Refused("invalid_field", f"Give 1 to {MAX_BULK} personas.")
            names = [check(item) for item in value]
            if len(set(names)) != len(names):
                raise Refused("invalid_field", "Name each persona once.")
            return names
        return validate

    def flag(value):
        # remove_from_backups (#508) is a JSON boolean and nothing else, so "false" or 0 never means true.
        if not isinstance(value, bool):
            raise Refused("invalid_field", "remove_from_backups must be true or false.")
        return value

    def confirm_archive(value):
        # The archive name the owner typed. parse_request also requires it to equal archive.
        return archive(value)

    def secret(value):
        if value not in (MANAGEMENT_SECRET, RUNPOD_SECRET):
            raise Refused("invalid_field", "Unknown secret.")
        return value

    def secret_value(value):
        # Never echoes the value. A pasted value is checked for shape here and again by the tool.
        if not isinstance(value, str) or not any(p.fullmatch(value) for p in (OPENROUTER_KEY, RUNPOD_KEY, GITHUB_TOKEN)):
            raise Refused("invalid_field", "That is not a key this form accepts.")
        return value

    def preset(value):
        if value not in GITHUB_PRESETS:
            raise Refused("invalid_field", "Choose the read or the code preset.")
        return value

    def repos(value):
        if not (isinstance(value, list) and 0 < len(value) <= 10
                and all(isinstance(r, str) and REPOSITORY.fullmatch(r) for r in value)):
            raise Refused("invalid_field", "Name 1 to 10 repositories as owner/name.")
        return value

    def mode(value):
        if value not in ("rotate", "create"):
            raise Refused("invalid_field", "mode must be rotate or create.")
        return value

    def cloudflare_key(value):
        if not isinstance(value, str) or value not in CLOUDFLARE_KEYS:
            raise Refused("invalid_field", "key must be dns or r2.")
        return value

    def rotate_phrase(value):
        if value != ROTATE_ALL_PHRASE:
            raise Refused("invalid_field", f"Type {ROTATE_ALL_PHRASE} to confirm.")
        return value

    def profile(value):
        if not isinstance(value, str) or not MATRIX_PROFILE.fullmatch(value):
            raise Refused("invalid_field", "That is not a profile name Haven accepts.")
        return value

    def account(value):
        if not isinstance(value, str) or not MATRIX_ACCOUNT.fullmatch(value):
            raise Refused("invalid_field", "Use a lowercase account name of up to 32 letters, digits, dots, "
                                           "hyphens and underscores, starting with a letter.")
        return value

    def text(value):
        # A display name: untrusted on the way back, and refused here with control or direction characters.
        if not isinstance(value, str) or not value.strip() or matrix_text(value) != value:
            raise Refused("invalid_field", "Use a display name of up to 100 visible characters.")
        return value

    def device(value):
        if not isinstance(value, str) or not MATRIX_DEVICE.fullmatch(value):
            raise Refused("invalid_field", "That is not a device Haven accepts.")
        return value

    def matrix_password(value):
        # A Matrix password. Never echoes the value; the tool checks it again.
        if not isinstance(value, str) or not 16 <= len(value) <= 128 or not value.isprintable():
            raise Refused("invalid_field", MATRIX_ERRORS["bad_password"])
        return value

    def restart(value):
        if not isinstance(value, bool):
            raise Refused("invalid_field", "restart must be true or false.")
        return value

    def target(value):
        if not isinstance(value, str) or value not in KEY_APPS:
            raise Refused("invalid_field", "target must be hermes or canvas.")
        return value

    def bounded(low, high):
        def validate(value):
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise Refused("invalid_field", f"Use a whole number from {low} to {high}.")
            return value
        return validate

    def user_id(value):
        if not isinstance(value, str) or not USER_ID.fullmatch(value):
            raise Refused("invalid_field", "That is not a user ID.")
        return value

    def reminder_name(value):
        if not isinstance(value, str) or not REMINDER_NAME.fullmatch(value) or KEY_SHAPED.search(value):
            raise Refused("invalid_field", "Use a lowercase name of up to 32 letters, digits and hyphens. A key is not a name.")
        return value

    def reminder_use(value):
        if not isinstance(value, str) or not REMINDER_USE.fullmatch(value) or KEY_SHAPED.search(value):
            raise Refused("invalid_field", "Describe where the key is used in plain words. A reminder never holds a key.")
        return value

    def reminder_date(value):
        if not isinstance(value, str) or not REMINDER_DATE.fullmatch(value):
            raise Refused("invalid_field", "Use a date as YYYY-MM-DD.")
        try:
            datetime.date.fromisoformat(value)
        except ValueError:
            raise Refused("invalid_field", "Use a real date as YYYY-MM-DD.") from None
        return value

    return {"capabilities": capabilities, "secret": secret, "value": secret_value, "preset": preset, "repos": repos, "mode": mode, "key": cloudflare_key, "target": target, "take_over": flag, "auto": flag,
            "interval_days": bounded(*INT_FIELDS["interval_days"]), "hour": bounded(*INT_FIELDS["hour"]),
            "limit": bounded(*INT_FIELDS["limit"]), "name": reminder_name, "use": reminder_use,
            "date": reminder_date, "sha": sha, "phrase": phrase, "rotate_phrase": rotate_phrase, "password": password, "confirm_archive": confirm_archive, "persona": valid_persona, "apps": apps, "internet": internet, "id": job_id, "confirm": confirm,
            "app": credential_app, "archive": archive, "personas": bulk(valid_persona), "confirms": bulk(confirm),
            "archives": bulk(archive), "confirm_archives": bulk(confirm_archive), "remove_from_backups": flag, "pair_again": flag,
            "profile": profile, "account": account, "restart": restart, "hours": bounded(1, 24), "user": user_id, "max_personas": bounded(0, 20), "confirm_account": account,
            "accept": flag,
            "display_name": text, "device": device, "all": flag, "enabled": flag, "owner": flag,
            "matrix_password": matrix_password}


ENABLE_PHRASE = "encrypt new personas"
ENCRYPTION_WRITES = frozenset({"enable_persona_encryption", "encrypt_persona", "remove_persona_plaintext"})

# op -> (kind, allowed fields, required fields)
OPERATIONS = {
    "list": ("read", frozenset(), frozenset()),
    # The names of `list` alone, for the console's menu (#713). It starts no program.
    "list_names": ("read", frozenset(), frozenset()),
    "catalog": ("read", frozenset(), frozenset()),
    "status": ("read", frozenset({"persona"}), frozenset({"persona"})),
    "job": ("read", frozenset({"id"}), frozenset({"id"})),
    "create_persona": ("write", frozenset({"persona", "apps", "internet", "capabilities"}),
                       frozenset({"persona", "apps", "internet"})),
    "set_apps": ("write", frozenset({"persona", "apps", "capabilities"}), frozenset({"persona", "apps"})),
    "set_internet": ("write", frozenset({"persona", "internet"}), frozenset({"persona", "internet"})),
    # Disable empties PERSONA_APPS as the CLI guide does: containers stop,
    # storage, identity and network stay. Enable restores an app list.
    # With `personas` (#478) the same op takes a bounded list instead of `persona`; see BULK_OPS.
    "disable_persona": ("write", frozenset({"persona", "personas"}), frozenset()),
    "enable_persona": ("write", frozenset({"persona", "apps", "capabilities"}), frozenset({"persona", "apps"})),
    # ADR-0009 reads. doctor runs doctor.sh --no-cloud as a job, one at a time.
    "doctor": ("doctor", frozenset(), frozenset()),
    "deploy_status": ("read", frozenset(), frozenset()),
    "backup_status": ("read", frozenset(), frozenset()),
    "reapply_routes": ("write", frozenset({"persona"}), frozenset()),
    # ADR-0009 "Starting a backup and reading the deploy log" (#429). backup_run takes no field: it
    # starts the one fixed system backup unit. deploy_log takes one validated 40-hex commit SHA.
    "backup_run": ("backup", frozenset(), frozenset()),
    "deploy_log": ("read", frozenset({"sha"}), frozenset({"sha"})),
    # ADR-0009 "Persona encryption from the console" (#490). The read returns fixed words
    # only. The writes need the typed phrase or persona name, and by the owner's decision
    # (#492) no password re-entry: none is in FRESH_OPS. No operation turns encryption off,
    # runs tune2fs or touches the OTP key.
    "encryption_status": ("read", frozenset(), frozenset()),
    "enable_persona_encryption": ("write", frozenset({"phrase"}), frozenset({"phrase"})),
    "encrypt_persona": ("write", frozenset({"persona", "confirm"}), frozenset({"persona", "confirm"})),
    "remove_persona_plaintext": ("write", frozenset({"persona", "confirm"}), frozenset({"persona", "confirm"})),
    # ADR-0009 "Archiving a persona": a disabled persona only, with the name
    # the owner typed. Runs only persona-archive.sh PERSONA, which repeats
    # every check and moves data without deleting it.
    # With `personas` and `confirms` (#478) it takes a bounded list and one typed name per persona.
    "archive_persona": ("write", frozenset({"persona", "confirm", "personas", "confirms"}), frozenset()),
    # ADR-0009 "Restoring an archive" (#445). The list runs persona-restore.sh --list;
    # restore runs persona-restore.sh ARCHIVE_NAME. Neither deletes anything.
    "list_archives": ("read", frozenset(), frozenset()),
    # With `archives` (#506) it takes a bounded list instead of `archive`; see RESTORE_FORMS.
    "restore_persona": ("write", frozenset({"archive", "archives"}), frozenset()),
    # ADR-0009 "Deleting a persona or an archive" (#410): exactly one of persona+confirm,
    # archive+confirm_archive or personas+confirms (see DELETE_FORMS), and no mode: every delete is a secure
    # delete (#505), so a request with `mode` or `secure` is refused as an unknown field.
    # Runs only persona-delete.sh with a fixed argv. Not in FRESH_OPS (#492). The optional boolean
    # remove_from_backups (#508) asks for a separate backup removal after the delete; see forget_from_backups.
    "delete_persona": ("write", frozenset({"persona", "confirm", "archive", "confirm_archive", "personas",
                                           "confirms", "archives", "confirm_archives", "remove_from_backups"}), frozenset()),
    # ADR-0009 "App credentials" (#352). Kind "secret": answered in the response,
    # never as a job, and audited without the value.
    "app_credential_reveal": ("secret", frozenset({"persona", "app"}), frozenset({"persona", "app"})),
    "app_credential_reset": ("secret", frozenset({"persona", "app"}), frozenset({"persona", "app"})),
    # The owner types the password; the agent sets it as reset does and returns no value.
    "app_credential_set": ("secret", frozenset({"persona", "app", "password"}),
                           frozenset({"persona", "app", "password"})),
    # ADR-0014 secret manager (#571). secrets_list returns names, states and dates, never a value.
    # secret_set takes a pasted value that goes to the tool on standard input only. secret_rotate
    # is a job. secret_policy_set and key_reminder_set change settings within fixed bounds.
    "secrets_list": ("read", frozenset(), frozenset()),
    # Compares the keys in the persona env files. Answers with fixed codes and names, never a value.
    "secrets_check": ("read", frozenset(), frozenset()),
    # #651: asks every provider whether its key works, as a job. No field: nothing names a key or an address.
    "secrets_test": ("keytest", frozenset(), frozenset()),
    "secret_set": ("secrets", frozenset({"secret", "value"}), frozenset({"secret", "value"})),
    "github_token_set": ("secrets", frozenset({"persona", "preset", "repos", "value", "take_over"}),
                         frozenset({"persona", "preset", "repos", "value"})),
    "secret_rotate": ("write", frozenset({"persona", "mode", "take_over", "target"}), frozenset({"persona", "mode"})),
    "secret_policy_set": ("secrets", frozenset({"persona", "interval_days", "hour", "limit", "auto", "target"}),
                          frozenset({"persona"})),
    "key_reminder_set": ("secrets", frozenset({"name", "use", "date"}), frozenset({"name"})),
    "key_reminder_done": ("secrets", frozenset({"name"}), frozenset({"name"})),
    # #622: rotate one Cloudflare key Haven already manages. No permission, zone, bucket or take_over field.
    "cloudflare_rotate": ("write", frozenset({"key"}), frozenset({"key"})),
    # Emergency: rotate every key Haven can make itself, one after the other. The typed phrase is the only field.
    "rotate_all_keys": ("write", frozenset({"rotate_phrase"}), frozenset({"rotate_phrase"})),
    # ADR-0009 "Matrix server operations" (#632): one profile's account, through persona-matrix.py. The reads
    # answer from fixed fields.
    "matrix_profiles": ("read", frozenset({"persona"}), frozenset()),
    "matrix_cleanups": ("read", frozenset(), frozenset()),
    "matrix_profile_connect": ("write", frozenset({"persona", "profile", "account", "restart"}),
                               frozenset({"persona", "profile", "account"})),
    "matrix_profile_disconnect": ("write", frozenset({"persona", "profile", "restart"}), frozenset({"persona", "profile"})),
    "matrix_profile_remove": ("write", frozenset({"persona", "profile", "confirm_account", "restart"}),
                              frozenset({"persona", "profile", "confirm_account"})),
    "matrix_profile_code": ("secret", frozenset({"persona", "profile", "pair_again"}), frozenset({"persona", "profile"})),
    # #646: the server and its accounts, through matrix-admin.py and matrix-server.sh.
    "matrix_status": ("read", frozenset(), frozenset()),
    "matrix_accounts": ("read", frozenset(), frozenset()),
    "matrix_devices": ("read", frozenset({"account"}), frozenset({"account"})),
    "matrix_account_create": ("secret", frozenset({"account", "display_name", "password"}),
                              frozenset({"account", "display_name"})),
    "matrix_password_reset": ("secret", frozenset({"account", "password"}), frozenset({"account"})),
    "matrix_account_update": ("write", frozenset({"account", "display_name", "enabled", "owner"}), frozenset({"account"})),
    "matrix_device_remove": ("write", frozenset({"account", "device", "all"}), frozenset({"account"})),
    "matrix_account_remove": ("write", frozenset({"account", "confirm"}), frozenset({"account", "confirm"})),
    "matrix_restart": ("write", frozenset(), frozenset()),
    "matrix_groups": ("read", frozenset(), frozenset()),
    "matrix_group_create": ("write", frozenset({"name", "admin", "members"}), frozenset({"name", "admin", "members"})),
    "matrix_group_members": ("write", frozenset({"group", "add", "remove"}), frozenset({"group"})),
    "matrix_group_delete": ("write", frozenset({"group", "confirm"}), frozenset({"group", "confirm"})),
    # ADR-0016 (#686): the persona's owner lets admins open it, and accepts a proposed move. An admin
    # sets how many personas a standard user may have.
    "grant_access": ("owner", frozenset({"persona", "hours"}), frozenset({"persona", "hours"})),
    "end_access": ("owner", frozenset({"persona"}), frozenset({"persona"})),
    "set_persona_limit": ("owner", frozenset({"user", "max_personas"}), frozenset({"user", "max_personas"})),
    "accept_move": ("write", frozenset({"persona", "confirm", "restart"}), frozenset({"persona", "confirm"})),
    # ADR-0016 "Managing users" (#687): haven-users.py, which alone uses the Kanidm token. "user" is the
    # permanent ID. A setup link and a new Matrix password are only in the response (kind "secret").
    "users": ("read", frozenset(), frozenset()),
    "user_invite": ("secret", frozenset({"person", "role", "matrix"}), frozenset({"person", "role"})),
    "user_reset": ("secret", frozenset({"user"}), frozenset({"user"})),
    "user_role": ("users", frozenset({"user", "role"}), frozenset({"user", "role"})),
    "user_disable": ("users", frozenset({"user"}), frozenset({"user"})),
    "user_enable": ("users", frozenset({"user"}), frozenset({"user"})),
    "user_remove": ("users", frozenset({"user", "typed"}), frozenset({"user", "typed"})),
    "user_remove_plan": ("read", frozenset({"user"}), frozenset({"user"})),
    "user_link_matrix": ("users", frozenset({"user", "account"}), frozenset({"user", "account"})),
    # A changed Matrix link waits for the person themself (ADR-0016): read it, and answer it.
    "matrix_link": ("read", frozenset(), frozenset()),
    "matrix_link_answer": ("write", frozenset({"accept", "account"}), frozenset({"accept", "account"})),
}
# Who may run each operation (ADR-0016): (root on the command line, admin, standard user). None is never.
# YES: no condition. OWN: a standard user only on their own personas and archives, and sees only those.
# OWNER: only the persona's owner. GRANT: the owner, or an admin while the owner's grant lasts.
# An operation that is not named here is refused to everyone on the web.
YES, OWN, OWNER, GRANT = "yes", "own", "owner", "grant"
_EVERYONE, _PERSONA, _ADMIN = (YES, YES, YES), (YES, YES, OWN), (YES, YES, None)
_PASSWORD = (YES, GRANT, OWNER)
RULES = {
    "list": _PERSONA, "list_names": _PERSONA, "catalog": _EVERYONE, "status": _PERSONA, "job": _PERSONA, "list_archives": _PERSONA,
    "create_persona": _PERSONA, "restore_persona": _PERSONA, "set_apps": _PERSONA, "set_internet": _PERSONA,
    "enable_persona": _PERSONA, "disable_persona": _PERSONA, "archive_persona": _PERSONA, "delete_persona": _PERSONA,
    "app_credential_reveal": _PASSWORD, "app_credential_set": _PASSWORD, "app_credential_reset": _PASSWORD,
    "matrix_profiles": _PERSONA, "matrix_cleanups": _PERSONA, "matrix_profile_connect": _PERSONA,
    "matrix_profile_disconnect": _PERSONA, "matrix_profile_remove": _PERSONA,
    "matrix_profile_code": (YES, OWNER, OWNER),
    "grant_access": (None, OWNER, OWNER), "end_access": (YES, OWNER, OWNER), "accept_move": (None, OWNER, OWNER),
    "set_persona_limit": _ADMIN,
    "users": _ADMIN, "user_invite": _ADMIN, "user_reset": _ADMIN, "user_role": _ADMIN, "user_disable": _ADMIN,
    "user_enable": _ADMIN, "user_remove": _ADMIN, "user_remove_plan": _ADMIN, "user_link_matrix": _ADMIN,
    # Admins only while only they can sign in (#687). The command line has no person to answer for.
    "matrix_link": (None, YES, None), "matrix_link_answer": (None, YES, None),
    "doctor": _ADMIN, "deploy_status": _ADMIN, "deploy_log": _ADMIN, "backup_status": _ADMIN, "backup_run": _ADMIN,
    "reapply_routes": _ADMIN, "encryption_status": _ADMIN, "enable_persona_encryption": _ADMIN,
    "encrypt_persona": _ADMIN, "remove_persona_plaintext": _ADMIN,
    "secrets_list": _ADMIN, "secrets_check": _ADMIN, "secrets_test": _ADMIN, "secret_set": _ADMIN,
    "github_token_set": _ADMIN, "secret_rotate": _ADMIN, "secret_policy_set": _ADMIN, "key_reminder_set": _ADMIN,
    "key_reminder_done": _ADMIN, "cloudflare_rotate": _ADMIN, "rotate_all_keys": _ADMIN,
    "matrix_status": _ADMIN, "matrix_accounts": _ADMIN, "matrix_devices": _ADMIN, "matrix_account_create": _ADMIN,
    "matrix_password_reset": _ADMIN, "matrix_account_update": _ADMIN, "matrix_device_remove": _ADMIN,
    "matrix_account_remove": _ADMIN, "matrix_restart": _ADMIN, "matrix_groups": _ADMIN,
    "matrix_group_create": _ADMIN, "matrix_group_members": _ADMIN, "matrix_group_delete": _ADMIN,
}
# ADR-0009 "Bulk disable and archive" (#478): these two ops take either one `persona` (with `confirm`
# for archive) or `personas` (with `confirms`), never both. The batch runs as one job.
BULK_OPS = {"disable_persona": (frozenset({"persona"}), frozenset({"personas"})),
            "archive_persona": (frozenset({"persona", "confirm"}), frozenset({"personas", "confirms"}))}
# delete_persona takes exactly one of these field sets (#410). There is no mode field (#505).
DELETE_FORMS = (frozenset({"persona", "confirm"}), frozenset({"archive", "confirm_archive"}),
                frozenset({"personas", "confirms"}), frozenset({"archives", "confirm_archives"}))
# restore_persona takes exactly one of these (#506).
RESTORE_FORMS = (frozenset({"archive"}), frozenset({"archives"}))
# Metadata any caller may add: the browser address Caddy forwarded.
# "reauth_until" is accepted and ignored (#492) so an older console can still talk to this agent
# during a deploy or rollback. Nothing reads it.
# "identity" is the auth service's statement of who is asking. It is checked, never recorded.
META_FIELDS = frozenset({"op", "client", "reauth_until", "identity"})
# Operations that need a password re-entry window. Empty by the owner's decision of 2026-12-20 (#492):
# typed-name confirms and the admin session are the checks. Kept as a named, tested empty set so an
# operation cannot gain a window requirement silently.
FRESH_OPS = frozenset()
# Request fields that hold a secret: validated, used, and never put in the audit record.
# "display_name" is no secret, but ADR-0009 keeps names people chose out of the audit log too.
SECRET_FIELDS = frozenset({"password", "value", "display_name"})


def _person_name(value):
    """A new person's name, by kanidm.py's rule."""
    if not isinstance(value, str) or not USER_NAME.fullmatch(value) or USER_RESERVED.fullmatch(value):
        raise Refused("invalid_field", USER_ERRORS["bad_name"])
    return value


def _role(value):
    if value not in ("admin", "user"):
        raise Refused("invalid_field", "Choose Admin or Standard user.")
    return value


def parse_request(cfg, raw):
    """Return (op, kind, validated args, client, identity). Raise Refused on anything else."""
    if len(raw) > MAX_REQUEST + MAX_IDENTITY:
        raise Refused("bad_request", "Request too large.")

    def unique(pairs):
        if len({key for key, _ in pairs}) != len(pairs):
            raise Refused("bad_request", "Duplicate field.")
        return dict(pairs)

    try:
        request = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except Refused:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Refused("bad_request", "Request must be one JSON object.") from None
    if not isinstance(request, dict):
        raise Refused("bad_request", "Request must be one JSON object.")
    identity = request.get("identity")
    if identity is not None and (not isinstance(identity, str) or len(identity) > MAX_IDENTITY - 80):
        raise Refused("bad_request", "Unexpected field.")
    if len(raw) - len(identity or "") > MAX_REQUEST:
        raise Refused("bad_request", "Request too large.")
    op = request.get("op")
    if not isinstance(op, str) or op not in OPERATIONS:
        raise Refused("unknown_op", "Unknown operation.")
    kind, allowed, required = OPERATIONS[op]
    # No operation needs a password re-entry window (owner decision of 2026-12-20, #492).
    # Typed-name confirms below stay.
    fields = set(request) - META_FIELDS
    if fields - allowed:
        raise Refused("bad_request", "Unexpected field.")
    if required - fields:
        raise Refused("bad_request", "Missing field.")
    if op in BULK_OPS:
        single, many = BULK_OPS[op]
        if fields == many or fields == single:
            pass
        elif fields & many and fields & single:
            raise Refused("bad_request", "Give one persona or a list, not both.")
        else:
            raise Refused("bad_request", "Missing field.")
    if op == "delete_persona" and fields - {"remove_from_backups"} not in DELETE_FORMS:
        raise Refused("bad_request", "Give one persona, one archive or a list of either, each with its typed name.")
    if op == "secret_policy_set" and not fields - {"persona", "target"}:
        raise Refused("bad_request", "Give at least one setting to change.")
    if op == "key_reminder_set" and fields - {"name"} not in (set(), {"use", "date"}):
        raise Refused("bad_request", "Give a use and a date, or only the name to remove the reminder.")
    if op == "restore_persona" and fields not in RESTORE_FORMS:
        raise Refused("bad_request", "Give one archive or a list of archives.")
    client = request.get("client")
    if client is not None:
        try:
            client = str(ipaddress.ip_address(client)) if isinstance(client, str) else None
        except ValueError:
            client = None
        if client is None:
            raise Refused("invalid_field", "client must be an IP address.")
    validators = make_validators(cfg)
    validators.update(person=_person_name, role=_role, matrix=validators["restart"], typed=_typed)
    if op in MATRIX_ACCOUNT_CHANGES:      # the same field names, with an account's rules
        validators.update(confirm=validators["account"], password=validators["matrix_password"])
    elif op in MATRIX_GROUP_CHANGES:
        account = validators["account"]
        validators.update(name=_group_name, admin=account, members=_members(account), group=_room, add=account,
                          remove=account, confirm=_typed)
    args = {name: validators[name](request[name]) for name in sorted(fields)}
    if op != "matrix_group_delete" and "confirm" in args and args["confirm"] != args.get("persona", args.get("account")):
        raise Refused("invalid_field", "The typed name does not match.")
    if args.get("account") == "haven-admin" and (op in MATRIX_ACCOUNT_CHANGES or op == "matrix_devices"):
        raise Refused("conflict", MATRIX_ERRORS["service_account"])
    if op in MATRIX_GROUP_CHANGES:
        named = [args.get("admin"), args.get("add"), args.get("remove"), *args.get("members", ())]
        if "haven-admin" in named:
            raise Refused("conflict", MATRIX_ERRORS["service_account"])
        if op == "matrix_group_create" and len({args["admin"], *args["members"]}) > MATRIX_MAX_MEMBERS:
            raise Refused("invalid_field", MATRIX_ERRORS["too_many_members"])
        if op == "matrix_group_members" and len(fields) != 2:
            raise Refused("bad_request", "Give one of add or remove.")
    if op == "matrix_account_update" and (len(fields) != 2 or args.get("owner") is False):
        raise Refused("bad_request", "Give one of display_name, enabled or owner.")
    if op == "matrix_device_remove" and (len(fields) != 2 or args.get("all") is False):
        raise Refused("bad_request", "Give one device, or all.")
    if "confirm_archive" in args and args["confirm_archive"] != args["archive"]:
        raise Refused("invalid_field", "The typed name does not match the archive.")
    if "confirms" in args and args["confirms"] != args["personas"]:
        # One typed name per persona, in the same order: refuses the whole batch.
        raise Refused("invalid_field", "A typed name does not match its persona.")
    if "confirm_archives" in args and args["confirm_archives"] != args["archives"]:
        raise Refused("invalid_field", "A typed name does not match its archive.")
    if op == "secret_set" and not (RUNPOD_KEY if args["secret"] == RUNPOD_SECRET else OPENROUTER_KEY).fullmatch(args["value"]):
        raise Refused("invalid_field", "That is not a key this form accepts.")
    if op == "github_token_set" and not GITHUB_TOKEN.fullmatch(args["value"]):
        raise Refused("invalid_field", "That is not a fine-grained GitHub token. Classic tokens are refused.")
    return op, kind, args, client, identity


# --------------------------------------------------------------------------
# Declarations
# --------------------------------------------------------------------------

def declarations_dir(cfg, persona=None):
    """Check the root-controlled directory; return it or the persona's file in it."""
    try:
        st = os.lstat(cfg.declarations)
    except FileNotFoundError:
        raise Refused("not_found", "No persona declarations directory.") from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != cfg.owner_uid or st.st_mode & 0o022:
        raise Refused("unsafe", "The declarations directory must be root-controlled.")
    return cfg.declarations / f"{valid_persona(persona)}.env" if persona else cfg.declarations


def read_declaration(cfg, persona, path=None):
    """Return (bytes, mode, parsed) of a trusted declaration, or None if absent. `path` is an archived one."""
    path = path or declarations_dir(cfg, persona)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError:
        raise Refused("unsafe", "The declaration must be a root-controlled regular file.") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 1024 or \
                st.st_uid != cfg.owner_uid or st.st_mode & 0o022:
            raise Refused("unsafe", "The declaration must be a root-controlled regular file.")
        data = os.read(fd, 1025)
    finally:
        os.close(fd)
    match = DECLARATION.fullmatch(data.decode("ascii", errors="replace"))
    if not match or match.group(1) != persona:
        raise Refused("unsafe", "The declaration is not in the reviewed format.")
    apps = [a for a in match.group(2).split(",") if a]
    word = match.group(3) or "true"
    # "internet" stays true only for the Internet setting; "network" names the setting.
    network = {"true": "internet", "false": "off"}.get(word, word)
    return data, stat.S_IMODE(st.st_mode), {"persona": persona, "apps": apps,
                                            "internet": word == "true", "network": network,
                                            "capabilities": [c for c in (match.group(4) or "").split(",") if c]}


def stage_declaration(cfg, persona, apps, internet, mode, capabilities=(), owner=None):
    """Write a staged declaration beside the live file. Its name never ends in .env."""
    content = (f"PERSONA_ID={persona}\nPERSONA_APPS={','.join(apps)}\n"
               f"PERSONA_INTERNET={internet if internet in ('lan', 'tailscale') else 'true' if internet else 'false'}\n"
               + (f"PERSONA_CAPABILITIES={','.join(capabilities)}\n" if capabilities else "")
               + (f"PERSONA_OWNER={owner}\n" if owner is not None else "")).encode()
    fd, path = tempfile.mkstemp(prefix=f".{persona}.", suffix=".stage", dir=cfg.declarations)
    try:
        if os.geteuid() == 0:
            os.fchown(fd, 0, 0)
        os.fchmod(fd, mode)
        os.write(fd, content)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        os.unlink(path)
        raise
    os.close(fd)
    return Path(path)


# --------------------------------------------------------------------------
# Script execution
# --------------------------------------------------------------------------

def run(cfg, argv, stdin_path=None, timeout=STEP_TIMEOUT, env=None, pass_fds=(), stdin_data=None):
    """Run a fixed argv, never through a shell. Return (rc, raw output).

    stdin_data is written to a pipe, never to a file or an argument (a pasted secret, #571).
    """
    stdin = open(stdin_path, "rb") if stdin_path else subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL
    try:
        proc = subprocess.Popen(
            argv, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=env or {"PATH": CLEAN_PATH, "LC_ALL": "C"}, cwd=str(cfg.app_dir), close_fds=True, start_new_session=True,
            pass_fds=pass_fds,
        )
        try:
            out, _ = proc.communicate(input=stdin_data, timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            out, _ = proc.communicate()
            return 124, out + b"\nhaven-admin-agent: step timed out.\n"
        return proc.returncode, out
    except OSError:
        return 127, b"haven-admin-agent: could not start the step.\n"
    finally:
        if stdin_path:
            stdin.close()


# --------------------------------------------------------------------------
# Archives (#445)
# --------------------------------------------------------------------------

def list_archives(cfg):
    """The archives persona-restore.sh --list reports, each line checked again."""
    rc, out = run(cfg, [str(cfg.scripts / "persona-restore.sh"), "--list"], timeout=READ_TIMEOUT)
    if rc != 0 or len(out) > MAX_ARCHIVES * 200:
        raise Refused("failed", "The archive list could not be read.")
    archives = []
    for line in out.decode("utf-8", errors="replace").splitlines():
        match = ARCHIVE_LINE.fullmatch(line)
        if not match or ARCHIVE_NAME.fullmatch(match.group(1)).group(1) != match.group(2) \
                or match.group(2) in RESERVED_PERSONAS or len(archives) >= MAX_ARCHIVES:
            continue
        archives.append({"archive": match.group(1), "persona": match.group(2), "archived": match.group(3),
                         "size": int(match.group(4)), "encrypted": match.group(5) == "yes"})
    return archives


# --------------------------------------------------------------------------
# App credentials (#352)
# --------------------------------------------------------------------------

def _private_dir(cfg, name, parent_fd, create=False):
    """Open a root-owned 0700 directory below parent_fd without following a link."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        if create:
            try:
                os.mkdir(name, 0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
        fd = os.open(name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        return None
    except OSError:
        raise Refused("unsafe", "The persona's secrets directory is not safe to use.") from None
    st = os.fstat(fd)
    if st.st_uid != cfg.owner_uid or stat.S_IMODE(st.st_mode) != 0o700:
        os.close(fd)
        raise Refused("unsafe", "The persona's secrets directory is not safe to use.")
    return fd


def secrets_dir(cfg, persona, create=False):
    """An open descriptor for <persona>_data/.secrets, or None when it does not exist."""
    if cfg.data_dir is None:
        raise Refused("unavailable", "The Haven data directory is not configured.")
    try:
        top = os.open(cfg.data_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        raise Refused("unavailable", "The Haven data directory is not available.") from None
    try:
        state = _private_dir(cfg, f"{valid_persona(persona)}_data", top)
        if state is None:
            return None
        try:
            return _private_dir(cfg, ".secrets", state, create)
        finally:
            os.close(state)
    finally:
        os.close(top)


def read_password_record(cfg, persona):
    """The FileBrowser admin password record as text, after every ownership and mode check."""
    directory = secrets_dir(cfg, persona)
    if directory is None:
        raise Refused("not_found", "No FileBrowser password is recorded for this persona. Reset it to create one.")
    try:
        try:
            fd = os.open("files-admin-password", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                         dir_fd=directory)
        except FileNotFoundError:
            raise Refused("not_found", "No FileBrowser password is recorded for this persona. Reset it to create one.") from None
        except OSError:
            raise Refused("unsafe", "The password record is not safe to read.") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != cfg.owner_uid \
                    or stat.S_IMODE(st.st_mode) != 0o600 or st.st_size > 80:
                raise Refused("unsafe", "The password record is not safe to read.")
            data = os.read(fd, 81)
        finally:
            os.close(fd)
    finally:
        os.close(directory)
    if not PASSWORD_RECORD.fullmatch(data):
        raise Refused("unsafe", "The password record is not in the expected format.")
    return data.decode("ascii").strip()


def files_container(cfg, persona):
    """The persona's one running files container, found by Compose labels."""
    rc, out = run(cfg, cfg.docker + [
        "ps", "--no-trunc", "--filter", f"label=com.docker.compose.project=haven-persona-{persona}",
        "--filter", "label=com.docker.compose.service=files", "--filter", "status=running",
        "--format", "{{.ID}}"], timeout=READ_TIMEOUT)
    ids = out.decode(errors="replace").split()
    if rc != 0 or len(ids) != 1 or not CONTAINER_ID.fullmatch(ids[0]):
        raise Refused("conflict", "FileBrowser is not running for this persona. Start it, then retry.")
    return ids[0]


def set_filebrowser_password(cfg, container, password):
    """Set admin's password inside the container. The value goes in on stdin only.

    No argument or environment variable holds it, and its output is discarded.
    """
    argv = cfg.docker + ["exec", "-i", container, FILEBROWSER, "user", "set", "admin", "--admin", "--password"]
    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={"PATH": CLEAN_PATH, "LC_ALL": "C"}, cwd=str(cfg.app_dir), close_fds=True, start_new_session=True)
        try:
            proc.communicate(input=password.encode("ascii") + b"\n", timeout=READ_TIMEOUT)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            return False
        return proc.returncode == 0
    except OSError:
        return False


# --------------------------------------------------------------------------
# Read operations
# --------------------------------------------------------------------------

def backup_coverage(cfg, persona, declaration_mtime):
    if cfg.backup_log is None:
        return "unknown"
    try:
        with open(cfg.backup_log, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 1024 * 1024))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return "unknown"
    lines = [line for line in tail.splitlines() if "event=persona_capture " in line]
    if not lines:
        return "pending"
    fields = dict(part.split("=", 1) for part in lines[-1].split() if "=" in part)
    try:
        captured = datetime.datetime.fromisoformat(fields.get("ts", "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return "unknown"
    if declaration_mtime > captured:
        return "pending"
    if persona not in fields.get("personas", "").split(","):
        return "missing"
    return "covered" if fields.get("status") == "complete" else "incomplete"


def declared(cfg, persona):
    """The parsed declaration of a persona that has one."""
    found = read_declaration(cfg, persona)
    if found is None:
        raise Refused("not_found", "No declaration for that persona.")
    return found[2]


def container_states(cfg, only=None):
    """{persona: {compose service: state}} from one read-only `docker ps`, the query doctor.sh makes, or
    None if it failed. A container counts for a persona only when its project label is exactly that
    persona's. `only` asks Docker for one persona's containers."""
    label = "label=com.docker.compose.project" + (f"=haven-persona-{only}" if only else "")
    rc, out = run(cfg, cfg.docker + ["ps", "--all", "--filter", label, "--format", CONTAINER_FORMAT],
                  timeout=READ_TIMEOUT)
    if rc != 0:
        return None
    found = {}
    for line in out.decode(errors="replace").split("\n"):      # JSON leaves other line separators as they are
        fields = line.strip().split("\t")
        if len(fields) != 3:
            continue
        try:
            project, service = json.loads(fields[0]), json.loads(fields[1])
        except (ValueError, RecursionError):
            continue
        if isinstance(project, str) and project.startswith("haven-persona-") and isinstance(service, str) \
                and CONTAINER_SERVICE.fullmatch(service) and CONTAINER_STATE.fullmatch(fields[2]):
            found.setdefault(project[len("haven-persona-"):], {})[service] = fields[2]
    return found


def persona_summary(cfg, persona, containers=None):
    """One persona in full. `containers()` gives what one `docker ps` found for all of them (`list`);
    without it this persona asks for its own."""
    parsed = declared(cfg, persona)
    path = declarations_dir(cfg, persona)
    summary = dict(parsed, enabled=bool(parsed["apps"]), identity="disabled",
                   routes=[], containers=None, backup="unknown")
    if parsed["apps"]:
        rc, out = run(cfg, [str(cfg.scripts / "provision-persona.sh"), "--declaration", "--check"],
                      stdin_path=path, timeout=READ_TIMEOUT)
        lines = out.decode(errors="replace").strip().splitlines()
        match = IDENTITY.fullmatch(lines[-1]) if rc == 0 and lines else None
        if match and match.group(1) == persona:
            summary["identity"] = "verified"
            rc, out = run(cfg, ["python3", "-IB", str(cfg.scripts / "persona-app-check.py"), "--routes",
                                ",".join(parsed["apps"]), match.group(2)], timeout=READ_TIMEOUT)
            if rc == 0:
                for line in out.decode(errors="replace").splitlines():
                    route = ROUTE_LINE.fullmatch(line.strip())
                    if route:
                        summary["routes"].append({"app": route.group(1),
                                                  "host": f"{persona}-{route.group(2)}"})
        else:
            summary["identity"] = "failed"
    states = containers() if containers else container_states(cfg, persona)
    if states is not None:
        summary["containers"] = states.get(persona, {})
    try:
        summary["backup"] = backup_coverage(cfg, persona, os.stat(path).st_mtime)
    except OSError:
        pass
    return summary


def declared_owner(cfg, persona, path=None):
    """The owner's user ID in a trusted declaration, else None, which is nobody."""
    try:
        found = read_declaration(cfg, persona, path)
    except (Refused, OSError):
        return None
    owner = found and DECLARATION.fullmatch(found[0].decode("ascii")).group(5)
    return owner if owner and USER_ID.fullmatch(owner) else None


def archived_declaration(cfg, archive):
    persona = ARCHIVE_NAME.fullmatch(archive).group(1)
    return cfg.data_dir / "persona-archive" / archive / f"{persona}.env"


def archive_owner(cfg, archive):
    if cfg.data_dir is None:
        return None
    return declared_owner(cfg, ARCHIVE_NAME.fullmatch(archive).group(1), archived_declaration(cfg, archive))


def archives_of(cfg, persona):
    """The archives of that name that hold a declaration."""
    try:
        names = os.listdir(cfg.data_dir / "persona-archive") if cfg.data_dir is not None else []
    except FileNotFoundError:
        return []
    return [name for name in names if (match := ARCHIVE_NAME.fullmatch(name)) and match.group(1) == persona
            and os.path.lexists(archived_declaration(cfg, name))]


def grant_openings(cfg, persona, until):
    """Which admins opened the persona on the grant that ends at `until`, newest first, from the auth
    service's record (#686). None if that cannot be read. What the record holds is data, not trusted."""
    if cfg.data_dir is None:
        return None
    folder, latest = cfg.data_dir / "events" / "auth", {}
    try:
        if not stat.S_ISDIR(os.lstat(folder).st_mode):
            return None
        # The current file first, so that a rotation between the two reads loses nothing.
        for name in (haven_log._NAME, haven_log._OLD):
            path = str(folder / name)
            try:      # the reader takes a file it cannot open for an empty one, so that is found out here
                descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            except FileNotFoundError:
                continue
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    return None
            finally:
                os.close(descriptor)
            for record in haven_log._lines(path):
                if (record.get("event"), record.get("persona"), record.get("grant_until")) != (
                        "grant_opened", persona, str(until)):
                    continue
                who = record.get("account")
                who = who if isinstance(who, str) and OPENER.fullmatch(who) else "unknown account"
                latest[who] = max(haven_log._when(record), latest.get(who, 0))
    except (OSError, OverflowError):
        return None
    return [{"account": who, "time": time.strftime(UTCNOW, time.gmtime(when))}
            for who, when in sorted(latest.items(), key=lambda row: -row[1])[:MAX_OPENED]]


def persona_names(cfg):
    return sorted(entry[:-4] for entry in os.listdir(declarations_dir(cfg)) if entry.endswith(".env"))


def listed_names(cfg, keep=None):
    """The declared names that `list` and `list_names` answer about."""
    names = persona_names(cfg)
    if keep:      # a standard user's own: filtered before anything is read about the others
        names = [name for name in names if PERSONA_NAME.fullmatch(name) and keep(name)]
    return names


def listed_entry(name, read):
    """`read(name)` as one entry of a list. A refusal is that persona's entry and no other's."""
    if not PERSONA_NAME.fullmatch(name) or name in RESERVED_PERSONAS:
        return {"persona": None, "error": "invalid declaration name"}
    try:
        return read(name)
    except Refused as refused:
        return {"persona": name, "error": refused.args[1]}


def list_personas(cfg, keep=None):
    """Every persona in full: one `docker ps` for all, then each one's own checks, a few side by side."""
    names = listed_names(cfg, keep)
    if not names:
        return []
    states = container_states(cfg)

    def full(name):
        return persona_summary(cfg, name, lambda: states)
    with concurrent.futures.ThreadPoolExecutor(max_workers=LIST_WORKERS) as pool:
        return list(pool.map(lambda name: listed_entry(name, full), names))


def list_names(cfg, keep=None):
    """The names `list` would answer with, read from the declarations alone. No program is started."""
    def named(name):
        declared(cfg, name)
        return {"persona": name}
    return [listed_entry(name, named) for name in listed_names(cfg, keep)]


# Backup state: the same event lines doctor.sh reads from BACKUP_LOG, with
# doctor.sh's age thresholds (36 hours ok, one week warn, then fail).
BACKUP_TAIL = 4 * 1024 * 1024
BACKUP_EVENTS = ("backup_success", "backup_failed", "check_failed", "backup_incomplete")
EVENT_FIELD = re.compile(r"(?:^|\s)(ts|event)=(\S+)")


def backup_status(cfg, now=None):
    """The latest backup result and time, read from the backup log. No log text is returned."""
    status = {"state": "unknown", "last_success": None, "age_hours": None, "last_event": None,
              "last_event_time": None, "failures_since_success": 0, "incomplete_since_success": 0}
    if cfg.backup_log is None:
        return status
    try:
        with open(cfg.backup_log, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - BACKUP_TAIL))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return status
    failed_runs, incomplete = set(), 0
    for number, line in enumerate(tail.splitlines()):
        fields = dict(EVENT_FIELD.findall(line))
        event, stamp = fields.get("event"), fields.get("ts", "")
        if event not in BACKUP_EVENTS or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z", stamp):
            continue
        status["last_event"], status["last_event_time"] = event, stamp
        if event == "backup_success":
            status["last_success"] = stamp
            failed_runs, incomplete = set(), 0
        elif event == "backup_incomplete":
            incomplete += 1
        else:
            failed_runs.add(stamp)
    status["failures_since_success"] = len(failed_runs)
    status["incomplete_since_success"] = incomplete
    if status["last_success"] is None:
        status["state"] = "warn" if status["last_event"] else "unknown"
        return status
    try:
        then = datetime.datetime.strptime(status["last_success"], UTCNOW).replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return status
    now = now if now is not None else time.time()
    age = max(0, int((now - then.timestamp()) // 3600))
    status["age_hours"] = age
    status["state"] = "ok" if age <= 36 else "warn" if age <= 168 else "fail"
    if status["state"] == "ok" and (failed_runs or incomplete):
        status["state"] = "warn"
    return status


DEPLOY_UNIT = re.compile(r"haven-deploy@([0-9a-f]{40})\.service")
JOB_RESULT = re.compile(r"[a-z][a-z-]{0,23}")


def deploy_status(cfg):
    """The last deployment unit result: commit, time and systemd's job result.

    Reads only the fixed unit-job fields from the journal, never log lines.
    """
    status = {"state": "unknown", "commit": None, "time": None, "result": None}
    rc, out = run(cfg, cfg.journalctl + [
        "--no-pager", "--output=json", "--output-fields=UNIT,JOB_RESULT,JOB_TYPE", "--lines=500",
        "--unit=haven-deploy@*.service"], timeout=READ_TIMEOUT)
    if rc != 0:
        return status
    for line in out.decode("utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(line)
            unit, result = entry.get("UNIT"), entry.get("JOB_RESULT")
            micros = int(entry["__REALTIME_TIMESTAMP"])
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        match = DEPLOY_UNIT.fullmatch(unit) if isinstance(unit, str) else None
        if not match or entry.get("JOB_TYPE") != "start" or not isinstance(result, str) \
                or not JOB_RESULT.fullmatch(result):
            continue
        when = time.strftime(UTCNOW, time.gmtime(micros // 1000000))
        if status["time"] is None or when >= status["time"]:
            status.update(state="succeeded" if result == "done" else "failed",
                          commit=match.group(1), time=when, result=result)
    return status


DEPLOY_LOG_MAX_BYTES = MAX_OUTPUT_BYTES


def _safe_node(cfg, fd, want_dir):
    """Raise Refused unless fd is a root-owned, not group or world writable directory or single-link regular file."""
    st = os.fstat(fd)
    kind_ok = stat.S_ISDIR(st.st_mode) if want_dir else (stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
    if not kind_ok or st.st_uid != cfg.owner_uid or stat.S_IMODE(st.st_mode) & 0o022:
        raise Refused("unsafe", "The deploy log is not safe to read.")
    return st


def deploy_log(cfg, sha):
    """The redacted tail of <deploy log dir>/<sha>.log: at most 200 lines and 64 KiB. Never stored.

    sha is already a validated 40-hex string, so no request text reaches a path. Nothing is
    followed: every component is opened O_NOFOLLOW, and the file must be a root-owned regular file.
    """
    if cfg.deploy_log_dir is None or not COMMIT_SHA.fullmatch(sha):
        raise Refused("unavailable", "The deploy log directory is not configured.")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    parent = cfg.deploy_log_dir.parent
    fds = []
    try:
        try:
            # The log root and the deploy directory below it, never through a link.
            fds.append(os.open(parent, flags | os.O_DIRECTORY))
            _safe_node(cfg, fds[-1], True)
            fds.append(os.open(cfg.deploy_log_dir.name, flags | os.O_DIRECTORY, dir_fd=fds[-1]))
            _safe_node(cfg, fds[-1], True)
            fds.append(os.open(f"{sha}.log", flags | os.O_NONBLOCK, dir_fd=fds[-1]))
        except FileNotFoundError:
            raise Refused("not_found", "There is no deploy log for that commit.") from None
        except OSError:
            raise Refused("unsafe", "The deploy log is not safe to read.") from None
        size = _safe_node(cfg, fds[-1], False).st_size
        start = max(0, size - DEPLOY_LOG_MAX_BYTES)
        raw = os.pread(fds[-1], DEPLOY_LOG_MAX_BYTES, start)
    finally:
        for fd in fds:
            os.close(fd)
    if start:
        # The cut usually lands inside a line: drop that partial first line.
        raw = raw.split(b"\n", 1)[1] if b"\n" in raw else b""
    lines = redact(raw)
    # Masking can lengthen a line, so bound the answer again.
    while lines and sum(len(line.encode()) + 1 for line in lines) > DEPLOY_LOG_MAX_BYTES:
        lines.pop(0)
    return {"sha": sha, "lines": lines, "truncated": bool(start) or len(lines) >= MAX_OUTPUT_LINES}


# The fixed system-mode backup units (#429): capture starts upload on success (OnSuccess=). The
# agent starts only the first and never reads the backup credentials the upload unit loads.
BACKUP_UNITS = ("haven-backup-capture.service", "haven-backup-upload.service")
BACKUP_BUSY_STATES = frozenset({"active", "activating", "reloading", "deactivating"})
UNIT_PROPERTY = re.compile(r"(LoadState|ActiveState)=([a-z-]{1,24})")


def check_backup_units(cfg):
    """Refuse unless both backup units are installed (system mode) and neither is running."""
    for unit in BACKUP_UNITS:
        rc, out = run(cfg, cfg.systemctl + ["--system", "show", "--property=LoadState,ActiveState", unit],
                      timeout=READ_TIMEOUT)
        state = dict(UNIT_PROPERTY.findall(out.decode("utf-8", errors="replace"))) if rc == 0 else {}
        if state.get("LoadState") != "loaded":
            raise Refused("unavailable", "The system backup units are not installed on this host "
                                         "(per-user backup mode cannot be started from the console).")
        if state.get("ActiveState") in BACKUP_BUSY_STATES or "ActiveState" not in state:
            raise Refused("busy", "A backup is already running. Try again when it finishes.")


# Removal from backups (#508, ADR-0009). The agent writes a request file and starts one unit. The unit
# loads the restic and R2 credentials itself; this code never reads, receives or passes one.
FORGET_UNIT = "haven-backup-forget.service"
FORGET_REQUEST, FORGET_RESULT = "forget-request", "forget-result"
FORGET_MAX_RESULT = 4096
FORGET_HEAD = re.compile(rb"time=([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})Z exit=([0-9]{1,3})")
FORGET_LINE = re.compile(rb"persona=([a-z][a-z0-9-]{0,25}) status=(removed|blocked_object_lock|busy|failed)"
                         rb" reason=([a-z][a-z_]{0,47})")
FORGET_REFUSED = re.compile(rb"request=refused status=failed reason=([a-z][a-z_]{0,47})")
# status word -> (the exit code that goes with it, the console's state)
FORGET_STATUS = {"removed": ((0,), "removed"), "blocked_object_lock": ((4,), "blocked"),
                 "busy": ((75,), "busy"), "failed": ((1, 2), "failed")}


def open_forget_dir(cfg):
    """The unit's state directory by descriptor, never through a symlink; refuse one others can write."""
    try:
        fd = os.open(cfg.forget_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise Refused("unavailable", "state_dir_unavailable") from None
    if os.fstat(fd).st_mode & 0o002:
        os.close(fd)
        raise Refused("unsafe", "state_dir_unsafe")
    return fd


def write_forget_request(cfg, names):
    """Write the request root:haven-backup 0640, one name per line, in the format backup-forget-persona.sh reads.

    Created with O_EXCL|O_NOFOLLOW under a temporary name and renamed into place, so a planted symlink is
    replaced and never followed. Refuses (busy) while a request is already waiting. Removes the old result.
    """
    try:
        gid = cfg.forget_gid if cfg.forget_gid is not None else grp.getgrnam("haven-backup").gr_gid
    except KeyError:
        raise Refused("unavailable", "group_missing") from None
    directory, temp = open_forget_dir(cfg), None
    try:
        try:
            os.lstat(FORGET_REQUEST, dir_fd=directory)
            raise Refused("busy", "request_pending")
        except FileNotFoundError:
            pass
        try:
            os.unlink(FORGET_RESULT, dir_fd=directory)
        except FileNotFoundError:
            pass
        temp = f".{FORGET_REQUEST}.{secrets.token_hex(8)}"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
        try:
            os.fchown(fd, 0 if os.geteuid() == 0 else -1, gid)
            os.fchmod(fd, 0o640)
            data = ("\n".join(names) + "\n").encode("ascii")
            if os.write(fd, data) != len(data):
                raise OSError(errno.EIO, "short write")
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(temp, FORGET_REQUEST, src_dir_fd=directory, dst_dir_fd=directory)
        temp = None
        os.fsync(directory)
    except OSError:
        raise Refused("failed", "request_unwritable") from None
    finally:
        if temp is not None:
            try:
                os.unlink(temp, dir_fd=directory)
            except OSError:
                pass
        os.close(directory)


def drop_forget_request(cfg):
    """Remove a request the unit never read, so it is not replayed by the next start. Best effort."""
    try:
        directory = open_forget_dir(cfg)
    except Refused:
        return
    try:
        os.unlink(FORGET_REQUEST, dir_fd=directory)
    except OSError:
        pass
    finally:
        os.close(directory)


def read_forget_result(cfg, names, since):
    """Parse forget-result strictly. Return {persona: (state, reason)}; ValueError for anything else.

    One header line, then exactly one fixed-field line for each requested persona (or the single
    refused line). Status, exit code and time must agree, so a hostile or stale file is never believed.
    """
    directory = open_forget_dir(cfg)
    try:
        fd = os.open(FORGET_RESULT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    except OSError:
        raise ValueError("missing") from None
    finally:
        os.close(directory)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > FORGET_MAX_RESULT:
            raise ValueError("not a small regular file")
        raw = os.read(fd, FORGET_MAX_RESULT + 1)
    finally:
        os.close(fd)
    if not raw.endswith(b"\n"):
        raise ValueError("unterminated")
    lines = raw[:-1].split(b"\n")
    head = FORGET_HEAD.fullmatch(lines[0])
    if not head:
        raise ValueError("header")
    year, month, day, hour, minute, second, code = (int(v) for v in head.groups())
    try:
        when = calendar.timegm((year, month, day, hour, minute, second))
    except (ValueError, OverflowError):
        raise ValueError("time") from None
    if not since - 5 <= when <= time.time() + 300:
        raise ValueError("stale")
    body = lines[1:]
    refused = FORGET_REFUSED.fullmatch(body[0]) if len(body) == 1 else None
    if refused:
        if code == 0:
            raise ValueError("exit")
        return {name: ("failed", refused.group(1).decode()) for name in names}
    rows = [FORGET_LINE.fullmatch(line) for line in body]
    if None in rows or sorted(m.group(1).decode() for m in rows) != sorted(names) or len({m.group(2) for m in rows}) != 1:
        raise ValueError("lines")
    codes, state = FORGET_STATUS[rows[0].group(2).decode()]
    if code not in codes:
        raise ValueError("exit")
    return {m.group(1).decode(): (state, m.group(3).decode()) for m in rows}


DOCTOR_ENV = {"PATH": CLEAN_PATH, "LC_ALL": "C", "HOME": "/root"}
DOCTOR_ITEM = re.compile(r"  ([✓!✗]) (\S.*)")
DOCTOR_COUNTS = re.compile(r"\s+(\d+) passed\s+(\d+) warning\(s\)\s+(\d+) failure\(s\)")
DOCTOR_LEVEL = {"✓": "pass", "!": "warn", "✗": "fail"}
DOCTOR_OVERALL = {0: "pass", 1: "warn", 2: "fail"}


def parse_doctor(raw, rc):
    """Group doctor.sh output by pass, warn and fail. Text is redacted, bounded and unescaped.

    The caller (the web console) must HTML-escape every string. Nothing here
    reaches the audit log.
    """
    groups = {"pass": [], "warn": [], "fail": []}
    remedies, section, truncated = [], "", False
    lines = list(redact(raw, DOCTOR_MAX_BYTES, DOCTOR_MAX_LINES))
    # The summary is the last "N passed N warning(s) N failure(s)" line. doctor.sh
    # also prints a banner framed by bars at the top, so bars are never counted.
    # Results come before the summary and remedies after it.
    at = next((i for i in range(len(lines) - 1, -1, -1) if DOCTOR_COUNTS.fullmatch(lines[i])), None)
    counts = [int(n) for n in DOCTOR_COUNTS.fullmatch(lines[at]).groups()] if at is not None else None
    for i, line in enumerate(lines):
        if line.startswith("=====") or i == at:
            continue
        item = DOCTOR_ITEM.fullmatch(line)
        if item and at is not None and i > at:
            if len(remedies) < DOCTOR_MAX_ITEMS:
                remedies.append({"level": DOCTOR_LEVEL[item.group(1)], "text": item.group(2)[:DOCTOR_MAX_TEXT]})
        elif item and (at is None or i < at):
            bucket = groups[DOCTOR_LEVEL[item.group(1)]]
            if len(bucket) < DOCTOR_MAX_ITEMS:
                bucket.append({"section": section, "text": item.group(2)[:DOCTOR_MAX_TEXT]})
            else:
                truncated = True
        elif line and not line[0].isspace() and (at is None or i < at):
            section = line[:80]
    summary = dict(zip(("pass", "warn", "fail"), counts)) if counts else {k: len(v) for k, v in groups.items()}
    return {"exit": rc, "overall": DOCTOR_OVERALL.get(rc, "error"), "summary": summary,
            "groups": groups, "remedies": remedies, "truncated": truncated}


# --------------------------------------------------------------------------
# Persona encryption (#490, ADR-0009 and ADR-0011). Fixed words only: no key
# material, tool output or path beyond the persona name is ever returned.
# --------------------------------------------------------------------------
BOOT_UNITS = ("haven-persona-keys.service", "haven-persona-start.service")
FINDMNT_LINE = re.compile(r"(/dev/[A-Za-z0-9._/-]{1,100}) ext4")
FEATURES_LINE = re.compile(r"Filesystem features:\s+(.*)")
READY_ITEMS = ("cryptography", "boot_units", "filesystem", "device_key")


def marker_state(cfg):
    """present, absent or invalid: the root-owned marker file, never a link or a writable file."""
    try:
        st = os.lstat(cfg.marker)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "invalid"
    if not stat.S_ISREG(st.st_mode) or st.st_uid != cfg.owner_uid or st.st_mode & 0o022:
        return "invalid"
    return "present"


def data_filesystem_encrypts(cfg):
    """True when the data directory is on ext4 with the encrypt feature (doctor.sh's check)."""
    if cfg.data_dir is None:
        return False
    rc, out = run(cfg, cfg.findmnt + ["-no", "SOURCE,FSTYPE", "-T", str(cfg.data_dir)], timeout=READ_TIMEOUT)
    lines = out.decode(errors="replace").splitlines()
    match = FINDMNT_LINE.fullmatch(lines[0].strip()) if rc == 0 and lines else None
    if not match:
        return False
    rc, out = run(cfg, cfg.dumpe2fs + ["-h", match.group(1)], timeout=READ_TIMEOUT)
    for line in out.decode(errors="replace").splitlines():
        found = FEATURES_LINE.fullmatch(line.strip())
        if found:
            return rc == 0 and "encrypt" in found.group(1).split()
    return False


def host_readiness(cfg):
    """The machine-checkable readiness items, each True or False, and the marker word."""
    rc, _ = run(cfg, cfg.crypto_check, timeout=READ_TIMEOUT)
    units = all(run(cfg, cfg.systemctl + ["is-enabled", unit], timeout=READ_TIMEOUT)[0] == 0 for unit in BOOT_UNITS)
    rc_key, out = run(cfg, ["python3", "-IB", str(cfg.scripts / "persona-keys.py"), "device"], timeout=READ_TIMEOUT)
    return {"cryptography": rc == 0, "boot_units": units, "filesystem": data_filesystem_encrypts(cfg),
            "device_key": rc_key == 0 and out.decode(errors="replace").strip() == "programmed",
            "marker": marker_state(cfg)}


def host_ready(host):
    return all(host[item] is True for item in READY_ITEMS)


def persona_encryption(cfg, persona):
    """(state, leftover): state is encrypted, unencrypted, locked, inconsistent or none."""
    if cfg.data_dir is None:
        raise Refused("unavailable", "The Haven data directory is not configured.")
    state_dir = cfg.data_dir / f"{valid_persona(persona)}_data"
    leftover = os.path.lexists(cfg.data_dir / f"{persona}_data.plaintext")
    try:
        st = os.lstat(state_dir)
    except FileNotFoundError:
        return "none", leftover
    except OSError:
        return "inconsistent", leftover
    if not stat.S_ISDIR(st.st_mode):
        return "inconsistent", leftover
    rc, out = run(cfg, ["python3", "-IB", str(cfg.scripts / "persona-keys.py"), "status", persona, str(state_dir)],
                  timeout=READ_TIMEOUT)
    word = out.decode(errors="replace").strip()
    if (rc, word) in ((0, "unencrypted"), (0, "encrypted"), (3, "locked")):
        return word, leftover
    return "inconsistent", leftover


def encryption_status(cfg):
    host = host_readiness(cfg)
    names = sorted(entry[:-4] for entry in os.listdir(declarations_dir(cfg)) if entry.endswith(".env"))
    personas = []
    for name in names:
        if not PERSONA_NAME.fullmatch(name) or name in RESERVED_PERSONAS:
            continue
        state, leftover = persona_encryption(cfg, name)
        personas.append({"persona": name, "state": state, "plaintext": leftover})
    return {"ready": host_ready(host), "host": host, "personas": personas}


# --------------------------------------------------------------------------
# Jobs and the apply lock
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Matrix accounts for Hermes profiles (ADR-0015, #632)
# --------------------------------------------------------------------------

def _group_name(value):
    if not isinstance(value, str) or not value.strip() or matrix_text(value) != value:
        raise Refused("invalid_field", "Use a group name of up to 100 visible characters.")
    return value


def _room(value):
    if not isinstance(value, str) or not MATRIX_ROOM.fullmatch(value):
        raise Refused("invalid_field", "That is not a group Haven accepts.")
    return value


def _typed(value):
    """The typed group name or room ID. The tool compares it; a name may hold any visible text."""
    if not isinstance(value, str) or not 0 < len(value) <= 255 or any(unicodedata.category(c).startswith("C") for c in value):
        raise Refused("invalid_field", "The typed name does not match.")
    return value


def _members(account):
    def check(value):
        if not isinstance(value, list) or len(value) > MATRIX_MAX_MEMBERS:
            raise Refused("invalid_field", MATRIX_ERRORS["too_many_members"])
        return [account(name) for name in value]
    return check


def _group_rows(found):
    """The rooms from `matrix-admin.py groups`, each rebuilt. What cannot be told apart gets no buttons."""
    rows = []
    for row in found[:MATRIX_MAX_ACCOUNTS]:
        if not isinstance(row, dict) or not matrix_name(row.get("group"), MATRIX_ROOM):
            continue
        members = row.get("members") if isinstance(row.get("members"), list) else []
        rows.append({
            "group": row["group"], "name": matrix_text(row.get("name")), "encrypted": row.get("encrypted") is True,
            "kind": row.get("kind") if row.get("kind") in ("haven", "app") else "persona",
            "members": [{"name": matrix_text(each.get("name")), "admin": each.get("admin") is True,
                         "invited": each.get("invited") is True} for each in members[:100] if isinstance(each, dict)],
            "member_count": row["member_count"] if type(row.get("member_count")) is int else len(members),
            "deleting": row.get("deleting") is True, "delete_failed": row.get("delete_failed") is True})
    return rows


def _group_check(cfg, op, args):
    """Refuse here too what the console never offers, before the tool is started."""
    def read(what):
        found = matrix_server_read(cfg, what)
        if found["state"] != "ok":
            raise Refused("conflict", MATRIX_ERRORS.get(found["state"], MATRIX_FAILED))
        return found

    people = {row["name"]: row for row in read("matrix_accounts")["accounts"]}
    joining = [args[key] for key in ("admin", "add") if key in args] + args.get("members", [])
    for name in joining + ([args["remove"]] if "remove" in args else []):
        row = people.get(name)
        code = ("unknown_account" if row is None else "persona_account" if row["kind"] == "persona" else
                None if name not in joining or row["state"] == "active" else f"{row['state']}_account")
        if code:
            raise Refused("conflict", "There is no such account." if row is None else MATRIX_ERRORS[code])
    if "group" in args:
        # A room that is not listed is left to the tool: a finished deletion is not listed either.
        found = next((row for row in read("matrix_groups")["groups"] if row["group"] == args["group"]), None)
        if found and found["kind"] == "persona":
            raise Refused("conflict", MATRIX_ERRORS["persona_room"])
        if found and op == "matrix_group_members" and found["kind"] != "haven":
            raise Refused("conflict", MATRIX_ERRORS["not_haven_group"])


def matrix_argv(cfg, script, *args):
    """The fixed command for one of the two root tools. Arguments are validated words."""
    return ["python3", "-IB", str(cfg.scripts / script), *args]


def matrix_answer(out):
    """The tool's one JSON line, among whatever else was printed, or None."""
    for line in reversed(out.decode("utf-8", errors="replace").splitlines()):
        if line.startswith("{"):
            try:
                found = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(found, dict) and isinstance(found.get("ok"), bool):
                return found
    return None


def matrix_error(rc, answer):
    """(code, message) for a failed command, both from fixed tables."""
    if rc == 124:
        return "timeout", "It did not finish in time. Run it again: it continues where it stopped."
    code = answer.get("error") if answer else None
    if not isinstance(code, str) or code not in MATRIX_ERRORS:
        return "failed", MATRIX_FAILED
    return code, MATRIX_ERRORS[code]


def matrix_name(value, pattern):
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def matrix_text(value):
    """A name someone chose: bounded, without control or direction characters."""
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if not unicodedata.category(c).startswith("C"))[:100]


def matrix_server_read(cfg, op, account=None):
    """The Server, Accounts and Groups reads (#646), each rebuilt field by field from one matrix-admin.py command."""
    command = {"matrix_status": ["status"], "matrix_accounts": ["accounts"],
               "matrix_devices": ["account-devices", account], "matrix_groups": ["groups"]}[op]
    # `status` asks a server that may hang for 60 s before it gives up, and must still answer then.
    timeout = READ_TIMEOUT + 30 if op == "matrix_status" else READ_TIMEOUT
    rc, out = run(cfg, matrix_argv(cfg, "matrix-admin.py", *command), timeout=timeout)
    answer = matrix_answer(out)
    if rc != 0 or not answer or answer.get("ok") is not True:
        code, _ = matrix_error(rc, answer)
        code = "not_answering" if code == "timeout" else code      # a hung server keeps the command waiting
        return {"state": code if code in MATRIX_DOWN_STATES + ("unknown_account", "persona_account",
                                                                "removed_account") else "unavailable"}

    def version(value):
        return matrix_name(value, MATRIX_VERSION)

    if op == "matrix_status":
        storage, settings = answer.get("storage"), answer.get("settings")
        directory, container = answer.get("directory"), answer.get("container")
        sizes = ("database_bytes", "media_bytes", "free_bytes")
        switches = ("federation", "registration", "guests", "url_previews", "people_search")
        return {
            "state": "ok", "enabled": answer.get("enabled") is True,
            "server_name": matrix_name(answer.get("server_name"), MATRIX_SERVER),
            "directory": directory if directory in ("encrypted", "locked", "unencrypted", "absent") else "unreadable",
            "container": container if container in ("healthy", "unhealthy", "starting", "none") else "unknown",
            "version": version(answer.get("version")),
            "storage": {key: storage[key] for key in sizes} if isinstance(storage, dict) and all(
                type(storage.get(key)) is int and 0 <= storage[key] < 2 ** 63 for key in sizes) else None,
            "settings": dict({k: settings.get(k) if isinstance(settings.get(k), bool) else None for k in switches},
                             max_upload=version(str(settings.get("max_upload"))),
                             media_expires_after=version(str(settings.get("media_expires_after"))))
            if isinstance(settings, dict) else None}
    found = answer.get(op.partition("_")[2])
    if not isinstance(found, list):
        return {"state": "unavailable"}
    if op == "matrix_groups":
        return {"state": "ok", "groups": _group_rows(found),
                "truncated": len(found) > MATRIX_MAX_ACCOUNTS or answer.get("truncated") is True}
    most = MATRIX_MAX_ACCOUNTS if op == "matrix_accounts" else MATRIX_MAX_DEVICES
    rows = []
    for row in found[:most]:
        if not isinstance(row, dict):
            continue
        if op == "matrix_devices":
            seen = row.get("last_seen")
            rows.append({"device": matrix_name(row.get("device"), MATRIX_DEVICE), "name": matrix_text(row.get("name")),
                         "last_seen": seen if type(seen) is int and 0 < seen < 2 ** 40 else None})
            continue
        kind, how = row.get("kind"), row.get("state")
        if matrix_text(row.get("name")):
            rows.append({"name": matrix_text(row["name"]), "user_id": matrix_text(row.get("user_id")),
                         "display_name": matrix_text(row.get("display_name")),
                         # What cannot be told apart gets no buttons.
                         "kind": kind if kind in ("owner", "person") else "persona",
                         "state": how if how in ("active", "disabled", "removed") else "removed",
                         "persona": matrix_name(row.get("persona"), PERSONA_NAME),
                         "profile": matrix_name(row.get("profile"), MATRIX_PROFILE)})
    return {"state": "ok", "accounts" if op == "matrix_accounts" else "devices": rows,
            "truncated": len(found) > most or answer.get("truncated") is True}


def matrix_changeable(cfg, account, keep_owner):
    """Refuse here too what the console never offers: a persona's account, and for disable and remove the owner's."""
    found = matrix_server_read(cfg, "matrix_accounts")
    if found["state"] != "ok":
        raise Refused("conflict", MATRIX_ERRORS.get(found["state"], MATRIX_FAILED))
    row = next((row for row in found["accounts"] if row["name"] == account), None)
    if row is None or row["state"] == "removed":
        code = "removed_account" if row else "unknown_account"
        raise Refused("conflict", "There is no such account." if row is None else MATRIX_ERRORS[code])
    kind = row["kind"]
    if kind == "persona":
        raise Refused("conflict", MATRIX_ERRORS["persona_account"])
    if keep_owner and kind == "owner":
        raise Refused("conflict", MATRIX_ERRORS["owner_account"])


def matrix_admin_report(cfg, op, rc, out):
    """(state, message, extra) for a change to an account or a restart. What may have happened is never done."""
    if op == "matrix_restart":
        if rc != 0:
            return "failed", "The server was not restarted. Check its state on the Matrix page.", {}
        for _ in range(MATRIX_HEALTH_TRIES):
            if matrix_server_read(cfg, "matrix_status").get("container") == "healthy":
                return "succeeded", "Restarted. The server is running.", {}
            time.sleep(MATRIX_HEALTH_WAIT)
        return "unfinished", "Restarted, but the server is not healthy yet. Check the Matrix page in a few minutes.", {}
    answer = matrix_answer(out)
    if rc == 0 and answer and answer.get("ok") is True and (op != "matrix_group_delete"
                                                            or answer.get("state") == "deleted"):
        if op == "matrix_group_members" and answer.get("changed") is False:
            return "succeeded", "Nothing changed: it was already so.", {}
        return "succeeded", MATRIX_DONE.get(op, "Done."), {}
    code, message = matrix_error(rc, answer)
    if code in ("delete_unfinished", "delete_failed"):
        return "unfinished", message, {"error": code}
    message = {"unknown_account": "There is no such account.", "timeout": "It did not finish in time."}.get(code, message)
    if op == "matrix_group_delete" and code == "not_confirmed":
        message = "The typed name is not this group's name. Nothing was changed."
    unsure = code in MATRIX_UNSURE
    return "unfinished" if unsure else "failed", message + (MATRIX_MAY_HAVE if unsure else ""), {"error": code}


# People who can sign in (#687) ----------------------------------------------

def users_tool(cfg, caller, *args, lock=None):
    """haven-users.py's answer, or Refused with a fixed message. Its output may hold a setup link: it is
    returned and never stored or logged. `lock` is the apply lock, handed down."""
    by = ["--by", caller.user] if caller.user else []
    held = {"env": {"PATH": CLEAN_PATH, "LC_ALL": "C", "HAVEN_APPLY_LOCK_FD": str(lock)},
            "pass_fds": (lock,)} if lock is not None else {}
    rc, out = run(cfg, ["python3", "-IB", str(cfg.scripts / "haven-users.py"), *by, *args],
                  timeout=USERS_TIMEOUT, **held)
    answer = matrix_answer(out)
    if rc == 0 and answer and answer.get("ok") is True:
        return answer
    code = answer.get("error") if answer else "timeout" if rc == 124 else None
    if not isinstance(code, str) or code not in USER_ERRORS:
        code = "internal"
    raise Refused("busy" if code == "busy" else "forbidden" if code == "not_admin" else "conflict",
                  USER_ERRORS[code])


def users_read(cfg, caller):
    """The Users page: everyone, and the Matrix accounts that can be linked. Rebuilt field by field."""
    try:
        found = users_tool(cfg, caller, "list")
    except Refused as refused:
        # Nothing can be changed: the page says why and offers no form.
        return {"state": "unavailable", "message": refused.args[1], "people": []}
    people = []
    for row in found.get("people") or []:
        if not isinstance(row, dict) or not USER_ID.fullmatch(str(row.get("user"))):
            continue
        account = row.get("matrix")
        people.append({
            "user": row["user"], "name": matrix_text(row.get("name")),
            "role": row.get("role") if row.get("role") in ("admin", "user") else "none",
            "disabled": row.get("disabled") is not False, "ready": row.get("ready") is True,
            "owner_of_haven": row.get("owner_of_haven") is True,
            "owns": row["owns"] if type(row.get("owns")) is int else None,
            "limit": row["limit"] if type(row.get("limit")) is int else None,
            "matrix": matrix_name(account, MATRIX_ACCOUNT),
            "proposed": matrix_name(row.get("proposed"), MATRIX_ACCOUNT),
            "locked_by_haven": row.get("locked_by_haven") is True,
            "removing": row.get("removing") is True})
    matrix = matrix_server_read(cfg, "matrix_accounts")
    states = {row["name"]: row["state"] for row in matrix.get("accounts", ())}
    for person in people:       # from the server itself; None where it cannot be asked
        person["locked"] = states[person["matrix"]] == "disabled" if person["matrix"] in states else None
    taken = {person["matrix"] for person in people}
    return {"state": "ok", "people": people, "truncated": found.get("truncated") is True,
            "assigned": found.get("assigned") is True,
            # "not_set_up" is Matrix on with no account made yet: the first one sets it up.
            "matrix": {"on": matrix["state"] in ("ok", "not_set_up"), "state": matrix["state"],
                       "accounts": [row["name"] for row in matrix.get("accounts", ())
                                    if row["kind"] == "person" and row["state"] != "removed"
                                    and row["name"] not in taken]}}


def link_matrix(cfg, name, account, lock):
    """persona-owner.py link, which refuses another person's, a persona's and the owner of Haven's account.
    Returns None, or why not, in its own fixed words."""
    rc, out = run(cfg, ["python3", "-IB", str(cfg.scripts / "persona-owner.py"), "link", name, account],
                  timeout=READ_TIMEOUT, pass_fds=(lock,),
                  env={"PATH": CLEAN_PATH, "LC_ALL": "C", "HAVEN_APPLY_LOCK_FD": str(lock)})
    if rc == 0:
        return None
    for line in out.decode("utf-8", errors="replace").splitlines():
        if line.startswith("persona-owner: "):
            return matrix_text(line.removeprefix("persona-owner: "))
    return "the account could not be linked"


UNTIDY = ("Some of Haven's records about them could not be cleared yet. That is done at the next change "
          "to people.")


def users_plan(cfg, caller, user):
    """What removing a person would erase from Matrix, counted by the tool for each of their accounts.
    Reads only."""
    found = users_tool(cfg, caller, "plan", user)
    if found.get("taken") is not None:
        taken = matrix_name(found["taken"], MATRIX_ACCOUNT)
        if not taken:
            raise Refused("conflict", USER_ERRORS["matrix_unconfirmed"])
        return {"accounts": [], "taken": taken}
    accounts = []
    for row in found.get("accounts") if isinstance(found.get("accounts"), list) else [None]:
        row = row if isinstance(row, dict) else {}
        account = matrix_name(row.get("account"), MATRIX_ACCOUNT)
        counts = {key: row.get(key) for key in ("private", "shared", "files")}
        if not account or not all(type(count) is int and count >= 0 for count in counts.values()):
            raise Refused("conflict", USER_ERRORS["matrix_unconfirmed"])
        accounts.append(dict(counts, account=account))
    return {"accounts": accounts, "taken": None}


def lock_matrix(cfg, user, change, lock):
    """persona-owner.py lock-matrix or unlock-matrix. None, or why the server did not confirm it."""
    rc, out = run(cfg, ["python3", "-IB", str(cfg.scripts / "persona-owner.py"), f"{change}-matrix", user],
                  timeout=MATRIX_CHANGE_TIMEOUT, pass_fds=(lock,),
                  env={"PATH": CLEAN_PATH, "LC_ALL": "C", "HAVEN_APPLY_LOCK_FD": str(lock)})
    if rc == 0:
        return None
    for line in out.decode("utf-8", errors="replace").splitlines():
        if line.startswith("persona-owner: "):
            return matrix_text(line.removeprefix("persona-owner: "))
    return "Matrix did not answer"


def invite_matrix(cfg, name, linked, lock):
    """The invite's Matrix account, named as the person. It says what was done and what was not, and
    never links an account that it did not just make."""
    if linked:
        return {"account": linked, "made": False, "linked": True,
                "message": "Their Matrix account is already made and linked. If its password is lost, reset it "
                           "on the Accounts page."}
    rc, out = run(cfg, matrix_argv(cfg, "matrix-admin.py", "account-add", name, f"--display-name={name}"),
                  timeout=MATRIX_CHANGE_TIMEOUT)
    answer = matrix_answer(out)
    if rc != 0 or not answer or answer.get("ok") is not True:
        code, message = matrix_error(rc, answer)
        if code == "name_taken":
            message = ("A Matrix account with that name exists already, so nothing was linked. If it is theirs, "
                       "link it on their row.")
        elif code in MATRIX_UNSURE:
            message += (" The Matrix account may have been made, and is not linked. Check the Accounts page; "
                        "reset its password there, then link it on their row.")
        else:
            message = f"The Matrix account was not made. {message} Make it on the Accounts page, then link it here."
        return {"account": None, "made": False, "linked": False, "message": message}
    password = matrix_name(answer.get("password"), MATRIX_PASSWORD)
    why = link_matrix(cfg, name, name, lock)
    found = {"account": name, "made": True, "linked": why is None}
    if password is None:
        found["message"] = "Its password was not returned. Reset it on the Accounts page."
    else:
        found["password"] = password
    if why is not None:
        found["message"] = f"The account was made but not linked: {why}. Link it on their row."
    return found


# What persona-delete.sh, -archive.sh and -restore.sh print about Matrix accounts (scripts/matrix-cleanup.py).
MATRIX_SCRIPTS = ("persona-delete.sh", "persona-archive.sh", "persona-restore.sh")
MATRIX_CLEANUP_LINE = re.compile(r"server cleanup: (done|pending) \(accounts=([0-9]{1,6})"
                                 r"(?: unread=([0-9]{1,6}) refused_files=([0-9]{1,6}) other_rooms=([0-9]{1,6}))?\)")
MATRIX_LOCK_LINE = re.compile(r"matrix accounts: (locked|unlocked|lock pending|unlock pending)"
                              r"(?:, retried while Matrix is on)? \(accounts=([0-9]{1,6})(?: unread=([0-9]{1,6}))?\)")
MATRIX_AGAIN = "matrix accounts: connect again: "


def matrix_note(rc, out):
    """Fixed fields from a persona script's Matrix lines, or None. The last complete line of a kind wins."""
    if rc == 124:
        out = out.rsplit(b"\nhaven-admin-agent: step timed out.\n", 1)[0]
    note = {}
    for line in out.decode("utf-8", errors="replace").split("\n")[:-1]:      # an unended line is cut off
        cleanup, lock = MATRIX_CLEANUP_LINE.fullmatch(line), MATRIX_LOCK_LINE.fullmatch(line)
        if cleanup and (cleanup[1] == "pending" or cleanup[3] is not None):
            fields = zip(("accounts", "unread", "refused_files", "other_rooms"), cleanup.groups()[1:])
            note.update({key: int(value or 0) for key, value in fields}, state=cleanup[1])
        elif lock:
            note.update(state=lock[1].replace(" ", "_"), accounts=int(lock[2]), unread=int(lock[3] or 0))
        elif line.startswith(MATRIX_AGAIN):
            names = line[len(MATRIX_AGAIN):].split(" ", MATRIX_MAX_ROWS)
            if len(names) <= MATRIX_MAX_ROWS and all(MATRIX_ACCOUNT.fullmatch(name) for name in names):
                note["connect_again"] = names
    return note or None


def matrix_cleanups(cfg):
    """Unfinished cleanups, locks and unlocks. `list` reads root-only records and needs no server."""
    rc, out = run(cfg, matrix_argv(cfg, "matrix-cleanup.py", "list"), timeout=MATRIX_CLEANUP_TIMEOUT)
    answer = matrix_answer(out)
    if rc != 0 or not answer or answer.get("ok") is not True or not isinstance(answer.get("accounts"), list) \
            or not isinstance(answer.get("locks", []), list):
        code, _ = matrix_error(rc, answer)
        return {"state": code if code in ("record_unreadable", "timeout") else "unavailable",
                "open": [], "truncated": False}
    found = [("cleanup", row) for row in answer["accounts"]]
    found += [({"locked": "lock", "unlocked": "unlock"}.get(str(row.get("lock"))) if isinstance(row, dict) else None, row)
              for row in answer.get("locks", [])]
    rows = []
    for what, row in found[:MATRIX_MAX_ROWS]:
        name = matrix_name(row.get("name"), MATRIX_ACCOUNT) if isinstance(row, dict) else None
        if what is None or name is None:
            continue
        error = row.get("error")
        rows.append({"name": name, "what": what,
                     "reason": "waiting" if error is None else error if str(error) in MATRIX_REASONS else "other"})
    # A row left out, for any reason, is said: silence would read as finished.
    return {"state": "ok", "open": rows, "truncated": len(rows) < len(found)}


def matrix_rows(answer):
    """(rows, truncated) from `list`, each field checked; the persona picks the profile names."""
    found = answer.get("profiles")
    if not isinstance(found, list):
        return None
    rows = {}
    for item in found[:MATRIX_MAX_ROWS]:
        if not isinstance(item, dict):
            continue
        profile, state = matrix_name(item.get("profile"), MATRIX_PROFILE), item.get("state")
        account = matrix_name(item.get("account"), MATRIX_ACCOUNT)
        if profile is None or profile in rows or state not in MATRIX_STATES or (account is None) != (state == "none"):
            continue
        chat = item.get("chat")
        rows[profile] = {"profile": profile, "account": account, "state": state,
                         "chat": chat if isinstance(chat, str) and chat in MATRIX_CHAT else None,
                         "pinned": item.get("pinned") is True,
                         "model": item.get("model") if item.get("model") in MATRIX_MODEL else "unknown",
                         "suggested": matrix_name(item.get("suggested"), MATRIX_ACCOUNT)}
    return list(rows.values()), answer.get("truncated") is True or len(found) > MATRIX_MAX_ROWS


def matrix_listing(cfg, persona, deadline):
    """One persona's profiles. A persona that cannot be read has a state word and no rows."""
    def unread(state):
        return {"persona": persona, "state": state, "profiles": [], "truncated": False}

    left = deadline - time.monotonic()
    if left < 5:
        return unread("timeout")
    rc, out = run(cfg, matrix_argv(cfg, "persona-matrix.py", "list", persona), timeout=min(MATRIX_LIST_TIMEOUT, left))
    answer = matrix_answer(out)
    if rc != 0 or not answer or answer.get("ok") is not True:
        code, _ = matrix_error(rc, answer)
        return unread({"persona_locked": "locked", "timeout": "timeout", "busy": "busy",
                       "record_unreadable": "record_unreadable"}.get(code, "unavailable"))
    rows = matrix_rows(answer)
    if rows is None:
        return unread("unavailable")
    return {"persona": persona, "state": "ok", "profiles": rows[0], "truncated": rows[1]}


def matrix_profiles(cfg, only=None, keep=None):
    """Every declared persona with Hermes (or one), each with its profiles."""
    names = [only] if only else persona_names(cfg)
    if keep:
        names = [name for name in names if PERSONA_NAME.fullmatch(name) and keep(name)]
    wanted, unreadable, off = [], [], []
    for name in names:
        if not PERSONA_NAME.fullmatch(name) or name in RESERVED_PERSONAS:
            continue
        try:
            found = read_declaration(cfg, name)
        except Refused:
            unreadable.append(name)
            continue
        if found is None and only:
            raise Refused("not_found", "No declaration for that persona.")
        if found:
            (wanted if "hermes" in found[2]["apps"] else off).append(name)
    truncated = len(wanted) + len(unreadable) > MATRIX_MAX_PERSONAS
    wanted = wanted[:MATRIX_MAX_PERSONAS]
    off = off[:MATRIX_MAX_PERSONAS - len(wanted)]
    deadline = time.monotonic() + MATRIX_LIST_BUDGET
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(lambda name: matrix_listing(cfg, name, deadline), wanted + off))
    # With Hermes off, only its accounts are of interest; an unreadable one stays unlisted, as before.
    rows, others = rows[:len(wanted)], rows[len(wanted):]
    for item in others:
        held = [row for row in item["profiles"] if row["account"]]
        if item["state"] == "ok" and held:
            rows.append(dict(item, profiles=held, hermes=False))
    rows += [{"persona": name, "state": "unavailable", "profiles": [], "truncated": False}
             for name in unreadable[:MATRIX_MAX_PERSONAS - len(rows)]]
    return {"personas": sorted(rows, key=lambda row: row["persona"]), "truncated": truncated}


def matrix_report(op, rc, out):
    """What a finished job says, rebuilt from fixed words: (state, message, extra fields for the job)."""
    answer = matrix_answer(out)
    if rc != 0 or not answer or answer.get("ok") is not True:
        code, message = matrix_error(rc, answer)
        if code not in ("timeout", "restart_needed", "busy", "not_confirmed"):
            message += " It is safe to run this again."
        return "failed", message, {"error": code}
    if op == "matrix_profile_connect":
        chat, model = answer.get("chat"), answer.get("model")
        key = MATRIX_MODEL_DONE.get(model, "") if isinstance(model, str) else ""
        if chat == "syncing":
            return "succeeded", "Connected." + key, {}
        return "succeeded", ("The account is set up, but its chat is not syncing yet. Wait a few minutes, then look "
                             "at the Matrix page." + key), {}
    left = " Some of the profile's own files were left in place." if answer.get("local") == "left" else ""
    if op == "matrix_profile_disconnect":
        return "succeeded", "Disconnected. The account is locked; its chat and recovery key are kept." + left, {}
    if answer.get("state") != "done":
        return "unfinished", ("Not finished: the server has not confirmed the removal. Haven retries it. "
                              "You can also run Remove again." + left), {}
    other = answer.get("other_rooms")
    rooms = " It was also in rooms Haven did not make; those were not deleted." if type(other) is int and other > 0 else ""
    network = (" The network rule could not be reapplied; the next deployment does it."
               if answer.get("network") == "failed" else "")
    return "succeeded", "Removed: the account, its chat and its files are deleted." + rooms + network + left, {}


def try_lock(path):
    """Take the host apply lock shared with persona-reconcile.sh without waiting.

    Return the open descriptor (closing it releases the lock), or None if held.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        os.close(fd)
        if error.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return None
        raise
    return fd


class Jobs:
    def __init__(self):
        self._lock = threading.Lock()
        self._jobs = collections.OrderedDict()
        self._who = {}      # job id: (who started it, [(persona, its owner then)]). Never sent to a caller.

    def create(self, op, args, steps, personas=None, archives=None, by=None, owners=()):
        job = {"id": secrets.token_hex(16), "op": op, "persona": args.get("persona"),
               "state": "running", "created": time.strftime(UTCNOW, time.gmtime()), "finished": None, "message": None,
               "steps": [{"name": name, "state": "pending", "output": []} for name in steps]}
        if personas:
            # A bulk job (#478): no single persona; one result per persona, filled in as each ends.
            job["personas"] = list(personas)
            job["results"] = [{"persona": name, "state": "pending"} for name in personas]
        if archives:
            # A bulk archive job (#506): one result per archive.
            job["archives"] = list(archives)
            job["results"] = [{"archive": name, "state": "pending"} for name in archives]
        with self._lock:
            self._jobs[job["id"]] = job
            self._who[job["id"]] = (by, list(owners))
            while len(self._jobs) > MAX_JOBS:
                oldest = next((k for k, v in self._jobs.items() if v["state"] != "running"), None)
                if oldest is None:
                    break
                del self._jobs[oldest]
                del self._who[oldest]
        return job

    def set(self, target, **changes):
        """Update a job or one of its steps under the store lock."""
        with self._lock:
            target.update(changes)

    def get(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            return json.loads(json.dumps(job)) if job else None

    def who(self, job_id):
        with self._lock:
            return self._who.get(job_id)

    def latest(self, persona, see=lambda _id: True):
        """The newest job for one persona that the caller may see, without step output, or None.

        Jobs live in memory, so this is None after the agent restarts.
        """
        with self._lock:
            found = [{key: job[key] for key in ("id", "op", "state", "created", "finished", "message")}
                     for job in reversed(self._jobs.values())
                     if job["persona"] == persona or persona in job.get("personas", ())]
        return next((job for job in found if see(job["id"])), None)


# --------------------------------------------------------------------------
# Secret manager (ADR-0014, #571)
# --------------------------------------------------------------------------

def tool_argv(cfg, *args):
    """The one fixed command for the root-only secret tool. Arguments are validated words and numbers."""
    return ["python3", "-IB", str(cfg.scripts / "haven-secrets.py"), *args]


def store_has(cfg, name, kind="secret"):
    """True if a stored secret of that name exists. Looks at a file name only, never its content."""
    try:
        return stat.S_ISREG(os.lstat(cfg.secrets_dir / f"{name}.{kind}").st_mode)
    except OSError:
        return False


def key_step(cfg, step, persona):
    return (step, tool_argv(cfg, KEY_STEPS[step], persona, *target_args("canvas" if step.startswith("canvas_") else "hermes")), False)


def target_args(target):
    return ["--app", "canvas"] if target == "canvas" else []


def key_steps(cfg, action, persona):
    """The disable, enable or delete step for each OpenRouter key Haven holds for the persona."""
    steps = [key_step(cfg, f"key_{action}", persona)] if store_has(cfg, KEY_APPS["hermes"] + persona) else []
    return steps + canvas_key_steps(cfg, action, persona)


def canvas_key_steps(cfg, action, persona):
    # A first key that Canvas has not confirmed yet has only a pending record. It is at the provider all the same.
    name = KEY_APPS["canvas"] + persona
    held = store_has(cfg, name) or store_has(cfg, name, "pending")
    return [key_step(cfg, f"canvas_key_{action}", persona)] if held else []


def whole(value, low=0):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= low else None


def renew_state(date, now):
    """(state, days left) for a renew-by date as YYYY-MM-DD, relative to `now` in UTC. No date is never OK."""
    if date is None:
        return "no_date", None
    days = (datetime.date.fromisoformat(date) - datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()).days
    if days < 0:
        return "expired", days
    if days <= 7:
        return "renew_now", days
    return ("renew_soon" if days <= 30 else "ok"), days


def key_row(item, now):
    """One row of the tool's key list rebuilt from fixed fields, or None if any field is not as expected."""
    if not isinstance(item, dict):
        return None
    name, persona, health = item.get("name"), item.get("persona"), item.get("health")
    checked, date, reminder = item.get("checked"), item.get("date"), item.get("reminder")
    if persona is None:
        known = isinstance(name, str) and name in KEY_NAMES
    else:
        known = (isinstance(persona, str) and bool(PERSONA_NAME.fullmatch(persona))
                 and name in [prefix + persona for prefix in PERSONA_KEY_PREFIXES])
    words = [item.get(k) for k in ("credential", "provider", "used")]
    if not (known and health in KEY_HEALTH and item.get("handling") in KEY_HANDLING
            and isinstance(item.get("link"), str) and item["link"] in KEY_LINKS
            and all(isinstance(w, str) and KEY_TEXT.fullmatch(w) and not KEY_SHAPED.search(w) for w in words)
            and all(isinstance(item.get(k), bool) for k in ("required", "unreachable", "disabled"))
            and (checked is None or (whole(checked, 1) is not None and checked < 4102444800))
            and (checked is not None or health not in ("works", "rejected"))
            and (reminder is None or (isinstance(reminder, str) and bool(REMINDER_NAME.fullmatch(reminder))))
            and (item["handling"] != "reminder" or health in ("cannot be checked", "not set up"))):
        return None
    if date is not None:
        if not (isinstance(date, str) and REMINDER_DATE.fullmatch(date)):
            return None
        try:
            datetime.date.fromisoformat(date)
        except ValueError:
            return None
    row = {k: item.get(k) for k in ("name", "credential", "provider", "used", "handling", "link", "persona",
                                    "required", "health", "checked", "unreachable", "date", "reminder", "disabled")}
    row["stale"] = health in ("works", "rejected") and now - checked > STALE_SECONDS
    return row


def key_list(items, now):
    """Every row, or None: a list with one odd row is unavailable, never shorter than it is."""
    if not isinstance(items, list) or not 0 < len(items) <= 300:
        return None
    rows = [key_row(item, now) for item in items]
    if None in rows or len({row["name"] for row in rows}) != len(rows):
        return None
    return rows


def read_secrets(cfg, now=None):
    """The tool's JSON listing, rebuilt field by field, with the Keys to renew section. Never a value."""
    now = time.time() if now is None else now
    rc, out = run(cfg, tool_argv(cfg, "list", "--json"), timeout=READ_TIMEOUT)
    try:
        data = json.loads(out.decode("utf-8")) if rc == 0 and len(out) <= 256 * 1024 else None
    except (UnicodeDecodeError, ValueError, RecursionError):
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("secrets"), list) or not isinstance(data.get("reminders"), list):
        raise Refused("failed", "The secret list could not be read.")
    dates = {}
    tracked = []
    for item in data["reminders"][:200]:
        name, use, date = (item.get(k) if isinstance(item, dict) else None for k in ("name", "use", "date"))
        if not (isinstance(name, str) and REMINDER_NAME.fullmatch(name) and isinstance(use, str)
                and REMINDER_USE.fullmatch(use) and isinstance(date, str) and REMINDER_DATE.fullmatch(date)
                and not KEY_SHAPED.search(use)):
            continue
        try:
            datetime.date.fromisoformat(date)
        except ValueError:
            continue
        source = "provider" if item.get("source") == "provider" else "owner"
        refreshed = whole(item.get("refreshed")) or whole(item.get("set")) or 0
        stale = source == "provider" and now - refreshed > STALE_SECONDS
        dates[name] = (date, stale)
        tracked.append({"name": name, "use": use, "date": date, "stale": stale,
                        "repeat": source == "owner" and bool(whole(item.get("every"), 1))})
    secrets_out, renew = [], []
    waiting = data.get("waiting") if isinstance(data.get("waiting"), list) else []
    for name, use in CLOUDFLARE_USES.items():
        # #622. A first rotation that waits has no row of its own yet, only its name in "waiting".
        item = next((i for i in data["secrets"][:200] if isinstance(i, dict) and i.get("name") == name), None)
        if item is None and name not in waiting:
            continue
        item, first = item or {}, item is None
        result = item.get("result") if isinstance(item.get("result"), str) and len(item["result"]) <= 60 else None
        auto, due, problem = item.get("auto") is not False, whole(item.get("next")), None
        if name == CLOUDFLARE_MANAGEMENT:
            due = None
            problem = "renewal failed" if item.get("renewal") == "failed" else None
        elif result and result.startswith(("failed", "stopped")):
            problem = "rotation failed"
        elif auto and due is not None and due + OVERDUE_GRACE < now:
            problem = "rotation overdue"
        date = dates.get(name, (None, False))[0] if name == CLOUDFLARE_MANAGEMENT else None
        secrets_out.append({"name": name, "kind": "cloudflare", "provider": "Cloudflare", "persona": None, "use": use,
                            "state": "active" if item.get("state") == "active" else "stored", "auto": auto,
                            "rotated": whole(item.get("rotated")), "next": due, "result": result, "expires": date,
                            "pending": first or item.get("pending") is True, "first": first, "problem": problem})
        if problem:
            dates.pop(name, None)      # one row per key: the problem leads instead of the date
            renew.append({"name": name, "use": use, "date": date, "state": "renew_now", "days": None, "stale": False,
                          "reason": problem, "link": None})
    for item in data["secrets"][:200]:
        if isinstance(item, dict) and item.get("kind") == "github":
            persona = item.get("persona")
            if not (isinstance(persona, str) and PERSONA_NAME.fullmatch(persona)):
                continue
            date = item.get("expires")
            try:
                date = date if isinstance(date, str) and REMINDER_DATE.fullmatch(date) else None
                state, days = renew_state(date, now)
            except ValueError:
                date, state, days = None, "no_date", None
            name, use = f"github-persona-{persona}", f"{persona}: Hermes (GH_TOKEN)"
            repos = [r for r in item.get("repos") or [] if isinstance(r, str) and REPOSITORY.fullmatch(r)][:10]
            secrets_out.append({"name": name, "kind": "github", "provider": "GitHub", "persona": persona, "use": use,
                                "state": "stored", "preset": item.get("preset") if item.get("preset") in GITHUB_PRESETS
                                else None, "repos": repos, "expires": date, "pending": item.get("pending") is True})
            renew.append({"name": name, "use": use, "date": date, "state": state, "days": days, "stale": False,
                          "reason": None, "link": GITHUB_NEW_TOKEN})
            continue
        if isinstance(item, dict) and item.get("kind") == "pasted":
            secrets_out.append({"name": RUNPOD_SECRET, "kind": "pasted", "provider": "RunPod", "persona": None,
                                "use": "Open WebUI (RUNPOD_API_KEY)", "state": "stored"})
            continue
        if not isinstance(item, dict) or item.get("kind") not in ("management", "persona", "canvas"):
            continue
        persona = item.get("persona") if item["kind"] != "management" else None
        if item["kind"] != "management" and not (isinstance(persona, str) and PERSONA_NAME.fullmatch(persona)):
            continue
        target = "canvas" if item["kind"] == "canvas" else "hermes"
        name = MANAGEMENT_SECRET if persona is None else KEY_APPS[target] + persona
        result = item.get("result") if isinstance(item.get("result"), str) and len(item["result"]) <= 60 else None
        row = {"name": name, "kind": item["kind"], "provider": "OpenRouter", "persona": persona,
               "use": "Creates each persona's key" if persona is None else
               f"{persona}: Canvas (Haven OpenRouter connection)" if target == "canvas" else f"{persona}: Hermes (OPENROUTER_API_KEY)",
               "state": item.get("state") if item.get("state") in ("active", "disabled", "deleting", "stored") else "stored",
               "limit": whole(item.get("limit")), "rotated": whole(item.get("rotated")), "next": whole(item.get("next")),
               "interval_days": whole(item.get("interval_days")), "hour": whole(item.get("hour")),
               "auto": item.get("auto") is not False, "result": result, "pending": item.get("pending") is True,
               "expiry": item.get("expiry") if item.get("expiry") in ("date", "never", "failed") else None}
        secrets_out.append(row)
        if persona is not None:
            failed = bool(result) and result.startswith(("failed", "stopped"))
            overdue = row["auto"] and row["next"] is not None and row["next"] + OVERDUE_GRACE < now and row["state"] == "active"
            if failed or overdue:
                renew.append({"name": name, "use": row["use"], "date": None, "state": "renew_now", "days": None,
                              "stale": False, "reason": "rotation failed" if failed else "rotation overdue",
                              "link": None})
    if any(r["kind"] == "management" for r in secrets_out):
        date, stale = dates.pop(MANAGEMENT_SECRET, (None, False))
        state, days = renew_state(date, now)
        lookup = next(r["expiry"] for r in secrets_out if r["kind"] == "management")
        # #592: OpenRouter said the key never expires (no date to warn about), or the lookup failed (the date shown is the last good one).
        note = "date lookup failed" if lookup == "failed" else "never expires" if lookup == "never" and date is None else None
        if note == "never expires":
            state = "ok"
        renew.append({"name": MANAGEMENT_SECRET, "use": "OpenRouter management key", "date": date, "state": state,
                      "days": days, "stale": stale, "reason": None, "note": note, "link": RENEW_LINKS[MANAGEMENT_SECRET]})
    if any(r["kind"] == "pasted" for r in secrets_out) and RUNPOD_SECRET not in dates:
        renew.append({"name": RUNPOD_SECRET, "use": "RunPod API key", "date": None, "state": "no_date", "days": None,
                      "stale": False, "reason": None, "link": RENEW_LINKS[RUNPOD_SECRET]})
    for item in tracked:
        if item["name"] in dates:
            state, days = renew_state(item["date"], now)
            renew.append(dict(item, state=state, days=days, reason=None, link=RENEW_LINKS.get(item["name"])))
    # A rejected key is one row, in place of anything else said about it, and leads the list.
    keys = key_list(data.get("keys"), now)
    for row in keys or []:
        if row["health"] != "rejected":
            continue
        renew = [r for r in renew if r["name"] not in (row["name"], row["reminder"])]
        use = f'{row["persona"]}: {row["credential"]}' if row["persona"] else row["credential"]
        renew.append({"name": row["name"], "use": use, "date": None, "state": "renew_now", "days": None,
                      "stale": False, "reason": REJECTED_REASON, "link": row["link"]})
        for item in secrets_out:
            if item["name"] == row["name"] and item["kind"] == "cloudflare":
                item["problem"] = REJECTED_REASON
    # Soonest first: a rejected key, then a failed rotation or an expired key, then by days left, and no date last.
    renew.sort(key=lambda r: (-10 ** 7 if r["reason"] == REJECTED_REASON else
                              r["days"] if r["days"] is not None else
                              (10 ** 6 if r["state"] == "no_date" else 10 ** 6 + 1 if r["state"] == "ok" else -10 ** 6), r["name"]))
    return {"management": any(r["kind"] == "management" for r in secrets_out), "secrets": secrets_out,
            "keys_to_renew": renew, "keys": keys, "unmanaged": [], "unmanaged_canvas": []}


def read_check(cfg):
    """The tool's key check, rebuilt field by field: codes, persona names and variable names."""
    rc, out = run(cfg, tool_argv(cfg, "check"), timeout=SECRETS_TIMEOUT)
    try:
        data = json.loads(out.decode("utf-8")) if rc == 0 and len(out) <= 256 * 1024 else None
    except (UnicodeDecodeError, ValueError, RecursionError):
        data = None
    counts = [whole(data.get(k)) for k in ("personas", "keys")] if isinstance(data, dict) else [None]
    if None in counts or not isinstance(data.get("findings"), list):
        raise Refused("failed", "The keys could not be checked.")
    findings = []
    for item in data["findings"][:100]:
        # A finding is never dropped in silence: an odd one stops the check, or the page would look clean.
        names = item.get("personas") if isinstance(item, dict) else None
        if not (isinstance(names, list) and all(isinstance(n, str) and PERSONA_NAME.fullmatch(n) for n in names)
                and item.get("code") in CHECK_CODES and isinstance(item.get("name"), str)
                and (item["name"] == "another variable" or CHECK_VARIABLE.fullmatch(item["name"]))):
            raise Refused("failed", "The keys could not be checked.")
        findings.append({"code": item["code"], "name": item["name"], "personas": names})
    return {"personas": counts[0], "keys": counts[1], "findings": findings}


def delete_personas(plan, default):
    """The personas a delete plan names, once each, in order: a persona's own name, or an archive's persona."""
    names = []
    for group in plan.get("bulk") or [plan]:
        name = ARCHIVE_NAME.fullmatch(group["archive"]).group(1) if "archive" in group else group.get("persona") or default
        if name not in names:
            names.append(name)
    return names


# --------------------------------------------------------------------------
# The agent
# --------------------------------------------------------------------------

class Agent:
    def __init__(self, cfg):
        self.cfg = cfg
        self.jobs = Jobs()
        self._audit_lock = threading.Lock()
        self._forget_lock = threading.Lock()  # one backup removal at a time from this agent (#508)
        # The record of owners, grants, moves and limits, read through the tool that writes it (#684).
        self.owners = _load_script("haven_persona_owner", "persona-owner.py")
        self.owners.STATE, self.owners.ROOT = str(cfg.owner_record), cfg.owner_uid

    # Who may do what (ADR-0016, #686) ---------------------------------------

    def record_of_owners(self):
        """The record, or None before an owner of Haven is recorded. A damaged one counts as none."""
        try:
            return self.owners._state()
        except Exception:
            return None

    def caller(self, peer_uid, identity):
        """Root is told apart by the socket's peer credentials alone. Everyone else needs a statement."""
        if peer_uid == self.cfg.cli_uid:
            return Caller("cli", None)
        found = identity and haven_statement.verify(identity, haven_statement.CONSOLE, self.cfg.statement_key)
        if found:
            return Caller(found[1], found[0])
        tool = self.cfg.scripts / "persona-owner.py"
        if self.record_of_owners() is None:
            raise Refused("sign_in", "Haven does not know who you are, so it did nothing. No owner of Haven is "
                                     f"recorded, or the record is damaged. On the host run: sudo {tool} assign NAME")
        raise Refused("sign_in", "Haven could not tell who is asking, so it did nothing. Reload the page. If this "
                                 f"stays, run on the host: sudo {tool} map, then sign in again.")

    def may_see(self, caller, job_id):
        """A standard user sees the jobs they started, and those on personas that were and still are theirs."""
        found = self.jobs.who(job_id)
        if caller.role != "user":
            return True
        if found is None:
            return False
        by, owners = found
        return by == caller.user or bool(owners) and all(
            owner == caller.user and (not os.path.lexists(self.cfg.declarations / f"{persona}.env")
                                      or declared_owner(self.cfg, persona) == caller.user)
            for persona, owner in owners)

    def authorize(self, caller, op, args):
        """Refuse, or return whether an admin is let through by the owner's grant."""
        rule = RULES.get(op, (YES, None, None))[("cli", "admin", "user").index(caller.role)]
        if rule is None:
            raise Refused("forbidden", "Only the persona's owner can do that, in the console."
                          if caller.role == "cli" else "Only an admin can do that.")
        if caller.role == "cli":
            return False
        record = self.record_of_owners()
        if caller.role == "user":
            if op.startswith("matrix_") and caller.user not in ((record or {}).get("people") or {}):
                raise Refused("forbidden", "An admin must link your own Matrix account first.")
            if op in ("create_persona", "set_internet") and args["internet"] not in (True, False):
                raise Refused("forbidden", "Choose Internet or Off. Only an admin can set the others.")
            if args.get("remove_from_backups"):
                raise Refused("forbidden", "Only an admin can remove a persona from the backups.")
        # The marked Matrix account is the one the owner of Haven's personas obey: only they move the mark.
        if op == "matrix_account_update" and args.get("owner") and (record or {}).get("first") != caller.user:
            raise Refused("forbidden", "Only the owner of Haven can choose which account is theirs.")
        if rule == YES:
            return False
        if op == "job":
            if not self.may_see(caller, args["id"]):
                raise Refused("not_found", "Unknown job id.")
            return False
        if "archive" in args or "archives" in args:
            if any(archive_owner(self.cfg, name) != caller.user for name in args.get("archives") or [args["archive"]]):
                raise Refused("not_found", "No such archive.")
            return False
        granted = False
        names = args.get("personas") or ([args["persona"]] if "persona" in args and op != "create_persona" else [])
        for persona in names:
            owner = declared_owner(self.cfg, persona)
            if owner == caller.user:
                continue
            if rule == GRANT and record and self.owners._grant(record, persona, owner, int(time.time())):
                granted = True
                continue
            # A standard user cannot tell another person's persona from one that does not exist.
            if caller.role == "user" or not os.path.lexists(self.cfg.declarations / f"{persona}.env"):
                raise Refused("not_found", "No declaration for that persona.")
            raise Refused("forbidden", "Only the persona's owner can do that."
                          + (" An admin can while the owner's grant lasts." if rule == GRANT else ""))
        return granted

    def admit(self, caller, op, args):
        """Under the apply lock: is the name free for this owner, and is there room for one more persona?"""
        cfg = self.cfg
        if op not in ("create_persona", "restore_persona"):
            return
        user = caller.role == "user"
        creating = op == "create_persona"
        archives = [] if creating else args.get("archives") or [args["archive"]]
        # (persona name, the archive being restored or None)
        for name, archive in [(args["persona"], None)] if creating else [
                (ARCHIVE_NAME.fullmatch(a).group(1), a) for a in archives]:
            # Stored keys and tokens follow the name, so a name must not bring another person's to this owner.
            mine = archive_owner(cfg, archive) if archive else caller.user or (self.record_of_owners() or {}).get("first")
            held = archives_of(cfg, name)
            foreign = any(archive_owner(cfg, other) != mine for other in held)
            stored = any(store_has(cfg, prefix + name, kind) for prefix in PERSONA_KEY_PREFIXES
                         for kind in ("secret", "pending"))
            taken = foreign or user and not held and stored if creating else foreign and (user or stored)
            if taken:
                raise Refused("exists", "That persona already has a declaration." if user else
                              "Another person's archive holds that name.")
        if user:
            try:
                most = self.owners._limit(caller.user)
            except Exception:
                raise Refused("failed", "The persona limit could not be read.") from None
            owned = sum(1 for name in persona_names(cfg)
                        if PERSONA_NAME.fullmatch(name) and declared_owner(cfg, name) == caller.user)
            if owned + max(1, len(archives)) > most:
                raise Refused("limit", f"You can have at most {most} personas. Archive or delete one first.")

    def note_matrix_reset(self, caller, account):
        """Another person whose Matrix password is about to be reset is told at their next sign-in.
        Refused where that cannot be recorded: a reset is never unnoticed."""
        try:
            record = self.owners._state()
        except Exception:
            raise Refused("conflict", "The password was not reset. The record of people could not be read, so it "
                                      "cannot be told whose account that is.") from None
        if caller.role == "cli" or not record or record["people"].get(caller.user) == account:
            return
        try:
            users_tool(self.cfg, caller, "note-matrix", account)
        except Refused as refused:
            # On the old password, or without the login server, nobody else can sign in to Haven.
            if refused.args[1] not in (USER_ERRORS["kanidm_off"], USER_ERRORS["password_login"]):
                raise Refused(refused.args[0], f"The password was not reset. {refused.args[1]}") from None

    def not_locked_for_a_person(self, account):
        """A lock Haven put on a disabled person's account is lifted by enabling the person."""
        try:
            locked = self.owners._locks()
        except Exception:
            raise Refused("conflict", "The record of locked accounts could not be read. Nothing was changed.") from None
        if account in locked.values():
            raise Refused("conflict", "Haven locked this account because its person is disabled. Enable them on the "
                                      "Users page.")

    def closing(self, user, was_admin, own):
        """(persona, app) steps that close the live connections of a person whose sessions just ended:
        the apps of their own personas, and for an admin also of those an owner's grant opens to admins,
        and Open WebUI (persona "")."""
        cfg, record, now, steps = self.cfg, self.record_of_owners(), int(time.time()), []
        for persona in persona_names(cfg):
            if not PERSONA_NAME.fullmatch(persona):
                continue
            owner = declared_owner(cfg, persona)
            granted = was_admin and record and owner != user and self.owners._grant(record, persona, owner, now)
            if (own and owner == user) or granted:
                found = read_declaration(cfg, persona)
                steps += [(persona, app) for app in (found[2]["apps"] if found else ())]
        return steps + ([("", "open-webui")] if was_admin else [])

    def close_later(self, op, caller, steps, lock, record, remove=None):
        """Start the job that closes those connections; it takes the apply lock with it."""
        job = self.jobs.create(op, {}, [f"restart {persona} {app}" if persona else f"restart {app}"
                                        for persona, app in steps]
                               + (["erase from Matrix, then remove"] if remove else []), by=caller.user)
        threading.Thread(target=self.close_connections, args=(job, steps, lock, dict(record), caller, remove),
                         daemon=True).start()
        return job["id"]

    def user_secret(self, op, args, caller, record):
        """Invite and reset. The setup link and any password are in this response only."""
        cfg = self.cfg
        lock = try_lock(cfg.lock_path)
        if lock is None:
            raise Refused("busy", "Another persona change is running. Try again later.")
        held = True
        try:
            self.authorize(caller, op, args)
            if op == "user_reset":
                found = users_tool(cfg, caller, "reset", args["user"], lock=lock)
                result = {"name": matrix_text(found.get("name")), "link": found["link"]}
                steps = self.closing(args["user"], found.get("admin") is True, own=True)
                if steps:
                    result["job"] = self.close_later(op, caller, steps, lock, record)
                    held = False
                return result
            name, wanted = args["person"], args.get("matrix", False)
            if wanted:      # both must be possible before anything is made
                if matrix_server_read(cfg, "matrix_accounts")["state"] not in ("ok", "not_set_up"):
                    raise Refused("conflict", "Matrix is off or not answering, so nothing was done. Invite them "
                                              "without a Matrix account, or try again.")
                if self.record_of_owners() is None:
                    raise Refused("conflict", USER_ERRORS["no_owners"])
            made = users_tool(cfg, caller, "invite", name, args["role"], lock=lock)
            result = {"name": name, "link": made["link"]}
            if wanted:
                result["matrix"] = invite_matrix(cfg, name, matrix_name(made.get("matrix"), MATRIX_ACCOUNT), lock)
            return result
        finally:
            if held:
                os.close(lock)

    def user_change(self, op, args, caller, record):
        """Role, disable, enable, remove and the Matrix link. A change that ends sessions also restarts
        what holds live connections of theirs, as a job."""
        cfg = self.cfg
        lock = try_lock(cfg.lock_path)
        if lock is None:
            raise Refused("busy", "Another persona change is running. Try again later.")
        held = True
        try:
            self.authorize(caller, op, args)
            user = args["user"]
            if op == "user_link_matrix":
                people = users_tool(cfg, caller, "list", lock=lock).get("people") or []
                row = next((row for row in people if row.get("user") == user), {})
                name = row.get("name")
                if not isinstance(name, str) or not USER_NAME.fullmatch(name):
                    raise Refused("conflict", USER_ERRORS["unknown_person"])
                why = link_matrix(cfg, name, args["account"], lock)
                if why is not None:
                    raise Refused("conflict", f"Nothing was linked: {why}.")
                changed = row.get("matrix") not in (None, args["account"])
                return {"done": True, "pending": True} if changed else {"done": True}
            words = [user] + ([args["role"]] if op == "user_role" else [args["typed"]] if op == "user_remove" else [])
            if op == "user_remove" and self.has_matrix(user):
                # They have a Matrix account: disabled now, erased and removed in a job.
                found = users_tool(cfg, caller, "remove-start", *words, lock=lock)
                steps = self.closing(user, found.get("admin") is True, own=False)
                job = self.close_later(op, caller, steps, lock, record, remove=words)
                held = False
                return {"done": True, "job": job}
            found = users_tool(cfg, caller, op.removeprefix("user_"), *words, lock=lock)
            done = {"done": True}
            if found.get("untidy") is True:
                done["untidy"] = True
            if op in ("user_disable", "user_enable") and self.record_of_owners() is not None:
                why = lock_matrix(cfg, user, "lock" if op == "user_disable" else "unlock", lock)
                if why is not None:     # the person's own change stands; this can be tried again
                    done["matrix"] = why
            if op == "user_enable" or found.get("changed") is False:
                return done
            # Disabling closes the connections into their own personas; a demoted admin keeps those.
            steps = self.closing(user, found.get("admin") is True, own=op == "user_disable")
            if not steps:
                return done
            done["job"] = self.close_later(op, caller, steps, lock, record)
            held = False
            return done
        finally:
            if held:
                os.close(lock)

    def has_matrix(self, user):
        """Whether any Matrix account is recorded as theirs, now or before. A damaged record says yes:
        haven-users.py then refuses, as it must."""
        try:
            return bool(((self.record_of_owners() or {}).get("people") or {}).get(user)
                        or self.owners._earlier().get(user) or self.owners._removals().get(user))
        except Exception:
            return True

    def erase_and_remove(self, step, caller, words, lock):
        """haven-users.py remove, which deletes the person only once Matrix confirms. (why not or None,
        whether records of theirs are still to be cleared)."""
        self.jobs.set(step, state="running")
        by = ["--by", caller.user] if caller.user else []
        rc, out = run(self.cfg, ["python3", "-IB", str(self.cfg.scripts / "haven-users.py"), *by, "remove", *words],
                      timeout=MATRIX_JOB_TIMEOUT, pass_fds=(lock,),
                      env={"PATH": CLEAN_PATH, "LC_ALL": "C", "HAVEN_APPLY_LOCK_FD": str(lock)})
        answer = matrix_answer(out)
        done = rc == 0 and bool(answer) and answer.get("ok") is True
        why = None
        if not done:
            code = answer.get("error") if answer else None
            why = USER_ERRORS.get(code if isinstance(code, str) else None, USER_ERRORS["matrix_not_erased"])
        self.jobs.set(step, state="succeeded" if done else "failed", output="Removed." if done else why)
        return why, done and answer.get("untidy") is True

    def close_connections(self, job, restarts, lock, record, caller=None, remove=None):
        """Restart each app of theirs. One that fails does not stop the others, or a removal."""
        failed, why, untidy = False, None, False
        try:
            for step, (persona, app) in zip(job["steps"], restarts):
                self.jobs.set(step, state="running")
                if persona:
                    rc, out = run(self.cfg, [str(self.cfg.scripts / "persona-hermes.sh"), "restart", app],
                                  stdin_path=declarations_dir(self.cfg, persona))
                else:
                    rc, out = run(self.cfg, ["docker", "restart", app], timeout=USERS_TIMEOUT)
                failed = failed or rc != 0
                self.jobs.set(step, state="succeeded" if rc == 0 else "failed", output=redact(out))
            if remove:
                why, untidy = self.erase_and_remove(job["steps"][-1], caller, remove, lock)
        except Exception:
            failed = True
            why = USER_ERRORS["matrix_not_erased"] if remove else None
        finally:
            os.close(lock)
            state = "failed" if failed or why else "succeeded"
            self.jobs.set(job, state=state, finished=time.strftime(UTCNOW, time.gmtime()),
                          message=why if why else
                                  "Their sessions ended, but an app did not restart: a connection into it may "
                                  "stay open. Restart or disable that app to close it." if failed else
                                  "They were removed, from Matrix too." + (" " + UNTIDY if untidy else "")
                                  if remove else
                                  "The apps restarted, which closed the live connections into them.")
            record.update(time=time.strftime(UTCNOW, time.gmtime()), result=f"{state} job={job['id']}")
            try:
                self.audit(record)
            except Exception:
                print("haven-admin-agent: could not write a job result to the audit log", file=sys.stderr, flush=True)

    def owner_change(self, caller, op, args):
        """Grant or end admin access, or set a limit: persona-owner.py, under the apply lock handed down."""
        lock = try_lock(self.cfg.lock_path)
        if lock is None:
            raise Refused("busy", "Another persona change is running. Try again later.")
        try:
            self.authorize(caller, op, args)
            if op == "set_persona_limit" and caller.role != "cli":
                users_tool(self.cfg, caller, "ready", lock=lock)      # refused as the Users page is
            if op == "grant_access":
                argv = ["grant", args["persona"], caller.user, str(args["hours"])]
            elif op == "end_access":
                argv = ["end", args["persona"]]
            else:
                argv = ["limit", args["user"], str(args["max_personas"])]
            rc, _ = run(self.cfg, ["python3", "-IB", str(self.cfg.scripts / "persona-owner.py"), *argv],
                        timeout=READ_TIMEOUT, pass_fds=(lock,),
                        env={"PATH": CLEAN_PATH, "LC_ALL": "C", "HAVEN_APPLY_LOCK_FD": str(lock)})
        finally:
            os.close(lock)
        if rc != 0:
            raise Refused("failed", "The change could not be completed. On the host run persona-owner.py status.")
        return {"done": True}

    # Audit: one JSON line per request, root-only, append-only, fail closed.
    def audit(self, record):
        line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
        with self._audit_lock:
            fd = os.open(self.cfg.audit_log,
                         os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != self.cfg.owner_uid or stat.S_IMODE(st.st_mode) & 0o077:
                    raise RuntimeError("unsafe audit log")
                os.write(fd, line.encode())
                os.fsync(fd)
            finally:
                os.close(fd)

    def handle(self, peer_uid, raw):
        """Validate, audit and execute one request. Return the response dict."""
        interface = "cli" if peer_uid == self.cfg.cli_uid else "web"
        record = {"time": time.strftime(UTCNOW, time.gmtime()), "interface": interface, "peer_uid": peer_uid,
                  "client": None, "op": None, "args": None, "result": None}
        if peer_uid not in self.cfg.allowed_uids:
            response = {"ok": False, "error": "forbidden", "message": "Caller not allowed."}
        else:
            try:
                op, kind, args, client, identity = parse_request(self.cfg, raw)
                # ADR-0009: audit lines hold account names and room IDs, never a group's name.
                hidden = SECRET_FIELDS | ({"name", "confirm"} if op in MATRIX_GROUP_CHANGES else set())
                record.update(op=op, args={k: v for k, v in args.items() if k not in hidden}, client=client)
                caller = self.caller(peer_uid, identity)
                record.update(user=caller.user, role=caller.role)
                if self.authorize(caller, op, args):
                    record["grant"] = True      # each use of a grant is on record
                if kind == "read":
                    result = self.read(op, args, caller)
                    self.authorize(caller, op, args)      # the persona may have changed while it was read
                    response = {"ok": True, "result": result}
                elif kind == "secret":
                    # Fail closed: the request is on record before any secret is read or changed.
                    record["result"] = "accepted"
                    self.audit(record)
                    response = {"ok": True, "result": self.credential(op, args, caller, record)}
                elif kind == "secrets":
                    # Fail closed, as for credentials. A pasted value is never in the record.
                    record["result"] = "accepted"
                    self.audit(record)
                    response = {"ok": True, "result": self.secrets_write(op, args)}
                elif kind == "users":
                    record["result"] = "accepted"
                    self.audit(record)
                    response = {"ok": True, "result": self.user_change(op, args, caller, record)}
                elif kind == "owner":
                    record["result"] = "accepted"
                    self.audit(record)
                    response = {"ok": True, "result": self.owner_change(caller, op, args)}
                elif kind == "backup":
                    # start_backup audits the accepted request before the unit is started.
                    return self.start_backup(record)
                elif kind == "keytest":
                    # start_key_test audits the accepted request before the job starts.
                    return self.start_key_test(op, args, record)
                elif kind == "doctor":
                    # start_doctor audits the accepted request before the job starts.
                    return self.start_doctor(op, args, record)
                else:
                    # start_write audits the accepted request before the job starts.
                    return self.start_write(op, args, record, caller)
            except Refused as refused:
                if record["op"] is None and refused.args[0] != "unknown_op":
                    record["op"] = "invalid"
                elif record["op"] is None:
                    record["op"] = "unknown"
                response = {"ok": False, "error": refused.args[0], "message": refused.args[1]}
            except Exception:  # Never leak internals to the caller.
                response = {"ok": False, "error": "internal", "message": "The agent could not complete the request."}
        record["result"] = "ok" if response["ok"] else response["error"]
        try:
            self.audit(record)
        except Exception:
            return {"ok": False, "error": "audit", "message": "The audit log could not be written."}
        return response

    def seen_by(self, caller):
        """For the console: whose each persona is to this caller, a running grant and a proposed move."""
        record, now = self.record_of_owners(), int(time.time())

        def access(persona):
            owner = declared_owner(self.cfg, persona)
            found = {"yours": owner == caller.user}
            grant = record and self.owners._grant(record, persona, owner, now)
            if grant:
                found["grant_until"] = grant["until"]
                if found["yours"]:      # the owner alone is shown who came in
                    found["opened"] = grant_openings(self.cfg, persona, grant["until"])
            move = ((record or {}).get("moves") or {}).get(persona)
            if move and found["yours"] and move["from"] == caller.user:
                found["move_to"] = move["name"]
            return found
        return access

    def read(self, op, args, caller):
        def see(job_id):
            return self.may_see(caller, job_id)

        def own(name):
            return declared_owner(self.cfg, name) == caller.user
        keep = own if caller.role == "user" else None
        web = caller.role != "cli"
        viewer = {"viewer": {"role": caller.role}} if web else {}
        access = self.seen_by(caller) if web and op in ("list", "status") else None
        if op in ("list", "list_names"):
            personas = (list_personas if op == "list" else list_names)(self.cfg, keep)
            for entry in personas:
                if entry.get("persona") and "error" not in entry:
                    if op == "list":
                        entry["last_apply"] = self.jobs.latest(entry["persona"], see)
                        if access:
                            entry["access"] = access(entry["persona"])
                    elif web:      # the menu and the pairing buttons need no more than whose it is
                        entry["access"] = {"yours": own(entry["persona"])}
            # Asked again: a persona may have changed hands while it was read.
            return dict(viewer, personas=[p for p in personas if not keep or keep(p["persona"])])
        if op == "status":
            return dict(persona_summary(self.cfg, args["persona"]),
                        last_apply=self.jobs.latest(args["persona"], see),
                        **({"access": access(args["persona"])} if access else {}))
        if op == "list_archives":
            return {"archives": [a for a in list_archives(self.cfg)
                                 if not keep or archive_owner(self.cfg, a["archive"]) == caller.user]}
        if op == "catalog":
            return dict(viewer, apps=list(reviewed_apps(self.cfg).values()),
                        capabilities=list(reviewed_capabilities(self.cfg).values()))
        if op == "deploy_status":
            return deploy_status(self.cfg)
        if op == "backup_status":
            return backup_status(self.cfg)
        if op == "deploy_log":
            return deploy_log(self.cfg, args["sha"])
        if op == "encryption_status":
            return encryption_status(self.cfg)
        if op == "users":
            return users_read(self.cfg, caller)
        if op == "user_remove_plan":
            return users_plan(self.cfg, caller, args["user"])
        if op == "matrix_link":
            record = self.record_of_owners() or {}
            try:
                waiting = self.owners._relinks().get(caller.user)
            except Exception:
                waiting = None
            return {"account": matrix_name(waiting, MATRIX_ACCOUNT),
                    "current": matrix_name((record.get("people") or {}).get(caller.user), MATRIX_ACCOUNT)}
        if op == "secrets_list":
            return self.secrets_list()
        if op == "matrix_profiles":
            return matrix_profiles(self.cfg, args.get("persona"), keep)
        if op in ("matrix_status", "matrix_accounts", "matrix_devices", "matrix_groups"):
            return matrix_server_read(self.cfg, op, args.get("account"))
        if op == "matrix_cleanups":
            found = matrix_cleanups(self.cfg)
            if keep:      # the rows name accounts only: keep those that a profile of their own persona has
                mine = {row["account"] for item in matrix_profiles(self.cfg, keep=keep)["personas"]
                        for row in item["profiles"]}
                found["open"] = [row for row in found["open"] if row["name"] in mine]
            return found
        if op == "secrets_check":
            return read_check(self.cfg)
        if op == "job":
            job = self.jobs.get(args["id"])
            if job is None:
                raise Refused("not_found", "Unknown job id.")
            return job
        raise Refused("unknown_op", "Unknown operation.")

    def secrets_list(self):
        """Secrets and Keys to renew, plus the personas whose Hermes or Canvas key Haven does not manage yet."""
        if store_has(self.cfg, MANAGEMENT_SECRET):
            # #592: refresh key dates older than a day. The answer is not used: a failure shows in the listing.
            run(self.cfg, tool_argv(self.cfg, "refresh-expiry", "--stale"), timeout=READ_TIMEOUT)
        result = read_secrets(self.cfg)
        managed = {(row["kind"], row["persona"]) for row in result["secrets"] if row["persona"]}
        names = sorted(entry[:-4] for entry in os.listdir(declarations_dir(self.cfg)) if entry.endswith(".env"))
        for name in names:
            if PERSONA_NAME.fullmatch(name) and name not in RESERVED_PERSONAS:
                try:
                    found = read_declaration(self.cfg, name)
                except Refused:
                    continue
                apps = found[2]["apps"] if found else []
                if "hermes" in apps and ("persona", name) not in managed:
                    result["unmanaged"].append(name)
                if "canvas" in apps and ("canvas", name) not in managed:
                    result["unmanaged_canvas"].append(name)
        return result

    def secrets_write(self, op, args):
        """Run the fixed tool command for a settings change or a pasted value. Returns no value, ever."""
        cfg = self.cfg
        if op == "secret_set":
            runpod = args["secret"] == RUNPOD_SECRET
            if runpod:
                rc, _ = run(cfg, tool_argv(cfg, "set-runpod"), timeout=RUNPOD_TIMEOUT,
                            stdin_data=args["value"].encode("ascii") + b"\n")
                if rc == 0:
                    return {"stored": True}
                raise Refused("busy" if rc == 75 else "failed",
                              "A persona change is running. Try again." if rc == 75 else
                              "The RunPod key was not installed. The previous key is unchanged.")
            # The value travels on a pipe to the tool. It is not in argv, the environment, a file or a job.
            rc, _ = run(cfg, tool_argv(cfg, "set-management", "openrouter"), timeout=SECRETS_TIMEOUT,
                        stdin_data=args["value"].encode("ascii") + b"\n")
            if rc == 0:
                return {"stored": True}
            raise Refused("failed", "OpenRouter did not accept that key. Nothing was stored." if rc == 2 else
                          "The key could not be stored.")
        if op == "github_token_set":
            argv = tool_argv(cfg, "set-github", args["persona"], "--preset", args["preset"])
            for repository in args["repos"]:
                argv += ["--repo", repository]
            if args.get("take_over"):
                argv.append("--take-over")
            rc, _ = run(cfg, argv, timeout=RUNPOD_TIMEOUT, stdin_data=args["value"].encode("ascii") + b"\n")
            if rc == 0:
                return {"stored": True}
            message = {75: "A persona change is running. Try again.",
                       1: "The token was refused: it must sign in and reach every named repository. Nothing was changed.",
                       3: "GH_TOKEN was changed outside Haven. Nothing was replaced; tick take over to replace it."}
            raise Refused("busy" if rc == 75 else "failed",
                          message.get(rc, "The token was not installed. The previous value was put back."))
        if op == "secret_policy_set":
            persona = args["persona"]
            argv = tool_argv(cfg, "policy", persona, *target_args(args.get("target")))
            for field, flag in (("interval_days", "--interval-days"), ("hour", "--hour"), ("limit", "--limit")):
                if field in args:
                    argv += [flag, str(args[field])]
            if "auto" in args:
                argv += ["--auto", "on" if args["auto"] else "off"]
        elif op == "key_reminder_done":
            argv = tool_argv(cfg, "reminder-done", args["name"])
        else:
            name = args["name"]
            argv = tool_argv(cfg, "reminder-set", name, args["use"], args["date"]) if "use" in args else \
                tool_argv(cfg, "reminder-remove", name)
        rc, _ = run(cfg, argv, timeout=SECRETS_TIMEOUT)
        if rc == 75:
            raise Refused("busy", "A persona change is running. Try again later.")
        if rc != 0:
            raise Refused("failed", "The change was refused. Nothing was changed.")
        return {"done": True}

    def credential(self, op, args, caller, record=None):
        """Reveal or reset FileBrowser's admin password. The value is only returned, never stored here."""
        if op in ("user_invite", "user_reset"):
            return self.user_secret(op, args, caller, record)
        if op in MATRIX_ACCOUNT_CHANGES:
            # Add or reset (#646): a generated password is in this response only; a typed one goes to the tool
            # on standard input and is not sent back. The tool takes the Matrix lock itself.
            account, typed = args["account"], args.get("password")
            if op == "matrix_account_create":
                argv = ["account-add", account, f"--display-name={args['display_name']}"]
            else:
                matrix_changeable(self.cfg, account, keep_owner=False)
                argv = ["password-reset", account]
                self.note_matrix_reset(caller, account)
            argv = matrix_argv(self.cfg, "matrix-admin.py", *argv, *(["--password-stdin"] if typed else []))
            rc, out = run(self.cfg, argv, timeout=MATRIX_CHANGE_TIMEOUT,
                          stdin_data=typed.encode() + b"\n" if typed else None)
            answer = matrix_answer(out)
            if rc != 0 or not answer or answer.get("ok") is not True:
                raise Refused(matrix_error(rc, answer)[0], matrix_admin_report(self.cfg, op, rc, out)[1])
            if typed:
                return {"account": account}
            password = matrix_name(answer.get("password"), MATRIX_PASSWORD)
            if password is None:
                raise Refused("failed", "The password was not returned. Reset it again.")
            return {"account": account, "password": password}
        cfg, persona = self.cfg, args["persona"]
        current = read_declaration(cfg, persona)
        if current is None:
            raise Refused("not_found", "No declaration for that persona.")
        if op == "matrix_profile_code":
            lock = try_lock(cfg.lock_path)      # held from the owner check to the code, so no move comes between
            if lock is None:
                raise Refused("busy", "Another persona change is running. Try again later.")
            try:
                self.authorize(caller, op, args)
                return self.matrix_code(persona, args["profile"], args.get("pair_again", False), lock)
            finally:
                os.close(lock)
        if op == "app_credential_reveal":
            password = read_password_record(cfg, persona)
            self.authorize(caller, op, args)      # the name may have a new owner since the first check
            return {"password": password}
        if "files" not in current[2]["apps"]:
            raise Refused("conflict", "FileBrowser is not enabled for this persona.")
        lock = try_lock(cfg.lock_path)
        if lock is None:
            raise Refused("busy", "Another persona change is running. Try again later.")
        directory = stage = None
        try:
            self.authorize(caller, op, args)
            container = files_container(cfg, persona)
            directory = secrets_dir(cfg, persona, create=True)
            typed = op == "app_credential_set"
            password = args["password"] if typed else secrets.token_urlsafe(24)
            # Stage the new record first, so a failure never loses the only copy.
            stage = f".new.{secrets.token_hex(8)}"
            fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                         dir_fd=directory)
            try:
                if os.geteuid() == 0:
                    os.fchown(fd, 0, 0)
                os.write(fd, password.encode("ascii") + b"\n")
                os.fsync(fd)
            finally:
                os.close(fd)
            if not set_filebrowser_password(cfg, container, password):
                raise Refused("failed", "FileBrowser did not accept the new password. Nothing was changed.")
            os.rename(stage, "files-admin-password", src_dir_fd=directory, dst_dir_fd=directory)
            stage = None
            os.fsync(directory)
            # Re-render the persona-owned config from the new record, or a restart would revert it.
            rc, _ = run(cfg, [str(cfg.scripts / "provision-persona.sh"), "--declaration"],
                        stdin_path=declarations_dir(cfg, persona))
            # A typed value is never sent back.
            return {"config": rc == 0} if typed else {"password": password, "config": rc == 0}
        finally:
            if stage is not None:
                try:
                    os.unlink(stage, dir_fd=directory)
                except OSError:
                    pass
            if directory is not None:
                os.close(directory)
            os.close(lock)

    def matrix_code(self, persona, profile, pair_again, lock):
        """A new one-time code, returned in this response only.

        A new code ends the current pairing, so a paired profile needs pair_again. "pinned" is the persona's
        own report, read just before the code: it guards against a mistaken press and is not security.
        The tool verifies and uses the apply lock handed down.
        """
        held = {"env": {"PATH": CLEAN_PATH, "LC_ALL": "C", "HAVEN_APPLY_LOCK_FD": str(lock)}, "pass_fds": (lock,)}
        if not pair_again:
            rc, out = run(self.cfg, matrix_argv(self.cfg, "persona-matrix.py", "list", persona),
                          timeout=MATRIX_LIST_TIMEOUT, **held)
            answer = matrix_answer(out)
            rows = matrix_rows(answer) if rc == 0 and answer and answer.get("ok") is True else None
            if rows is None:
                raise Refused(*matrix_error(rc, answer))
            if any(row["profile"] == profile and row["pinned"] for row in rows[0]):
                raise Refused("already_paired", "Paired. No code is needed again. Use Pair again to replace the pairing.")
        rc, out = run(self.cfg, matrix_argv(self.cfg, "persona-matrix.py", "code", persona, profile, "--json-code"),
                      timeout=SECRETS_TIMEOUT, **held)
        answer = matrix_answer(out)
        if rc != 0 or not answer or answer.get("ok") is not True:
            raise Refused(*matrix_error(rc, answer))
        code, seconds = answer.get("code"), answer.get("expires_seconds")
        if not isinstance(code, str) or not MATRIX_CODE.fullmatch(code) or type(seconds) is not int \
                or not 0 < seconds <= 3600:
            raise Refused("failed", MATRIX_FAILED)
        return {"code": code, "expires_seconds": seconds}

    def start_write(self, op, args, record, caller):
        lock = try_lock(self.cfg.lock_path)
        if lock is None:
            raise Refused("busy", "Another persona change is running. Try again later.")
        plan = None
        try:
            # Checked again under the lock, which a move also takes: the owner cannot change before the job ends.
            self.authorize(caller, op, args)
            self.admit(caller, op, args)
            archives = args.get("archives") or ([args["archive"]] if "archive" in args else [])
            # Pairs, not a map: a batch may name two archives of one persona with different owners.
            owners = [(ARCHIVE_NAME.fullmatch(a).group(1), archive_owner(self.cfg, a)) for a in archives]
            if op == "create_persona":
                owners = [(args["persona"], caller.user)]
            elif not archives:
                names = args.get("personas") or ([args["persona"]] if "persona" in args else [])
                owners = [(name, declared_owner(self.cfg, name)) for name in names]
            plan = self.plan(op, args, caller)
            bulk = plan.get("bulk")
            by_archive, by_key = "archives" in args, op == "rotate_all_keys"
            job = self.jobs.create(op, dict(args, persona=plan.get("persona", args.get("persona"))),
                                   [name for name, _, _ in plan["steps"]],
                                   personas=[group["persona"] for group in bulk] if bulk and not by_archive and not by_key else None,
                                   archives=[group["archive"] for group in bulk] if bulk and by_archive else None,
                                   by=caller.user, owners=owners)
            if op in MATRIX_STEPS or op in MATRIX_ACCOUNT_CHANGES or op in MATRIX_GROUP_CHANGES:
                self.jobs.set(job, matrix={key: args[key] for key in ("profile", "account", "confirm_account", "group")
                                           if key in args})
            if by_key:
                self.jobs.set(job, results=[{"key": group["key"], "state": "pending"} for group in bulk]
                              + [{"key": name, "state": "skipped"} for name in plan["skipped"]])
            if args.get("remove_from_backups"):
                # One record per persona the delete names (an archive's persona, once), filled in after the delete.
                self.jobs.set(job, backup=[{"persona": name, "state": "pending", "reason": ""}
                                           for name in delete_personas(plan, job["persona"])])
            # Fail closed: nothing runs unless the request is on record. A batch has one line per persona.
            records = [record]
            if bulk:
                if by_key:
                    records = [dict(record, args={"key": group["key"]}) for group in bulk]
                elif by_archive:
                    records = [dict(record, args=dict({"archive": group["archive"]},
                                                      **({"confirm_archive": group["archive"]} if op == "delete_persona" else {})))
                               for group in bulk]
                else:
                    records = [dict(record, args=dict({"persona": group["persona"]},
                                                      **({"confirm": group["persona"]} if op in ("archive_persona", "delete_persona") else {})))
                               for group in bulk]
            if bulk and "remove_from_backups" in args:
                for each in records:
                    each["args"]["remove_from_backups"] = args["remove_from_backups"]
            for each in records:
                each["result"] = f"accepted job={job['id']}"
                self.audit(each)
        except BaseException:
            for group in (plan.get("bulk") or [plan]) if plan is not None else ():
                if group["stage"] is not None:
                    group["stage"].unlink(missing_ok=True)
            os.close(lock)
            raise
        done = [dict(each) for each in records]
        threading.Thread(target=self.run_job, args=(job, plan, lock, done), daemon=True).start()
        return {"ok": True, "result": {"job": job["id"]}}

    def start_backup(self, record):
        """Start the fixed capture unit without waiting, one at a time.

        Takes the persona-change lock and its own lock, both without waiting, so it cannot
        overlap a persona change or a second request. Refuses while the nightly (or any)
        backup is running. One audit line, written before the unit starts; fail closed.
        """
        persona_lock = try_lock(self.cfg.lock_path)
        if persona_lock is None:
            raise Refused("busy", "Another persona change is running. Try again later.")
        try:
            backup_lock = try_lock(self.cfg.backup_lock_path)
            if backup_lock is None:
                raise Refused("busy", "A backup is already being started. Try again later.")
            try:
                check_backup_units(self.cfg)
                record["result"] = "accepted"
                self.audit(record)
                # Fixed argv, no arguments from the request. --no-block returns once systemd has
                # queued the job; the capture unit then runs with its own sandbox and the upload
                # unit gets the credentials through LoadCredential=, never through this agent.
                rc, _ = run(self.cfg, self.cfg.systemctl + ["--system", "start", "--no-block", BACKUP_UNITS[0]],
                            timeout=READ_TIMEOUT)
            finally:
                os.close(backup_lock)
        finally:
            os.close(persona_lock)
        if rc != 0:
            return {"ok": False, "error": "failed", "message": "systemd could not start the backup."}
        return {"ok": True, "result": {"started": True}}

    def start_doctor(self, op, args, record):
        """Run doctor.sh as a job, one at a time on its own lock; refuse a second run."""
        lock = try_lock(self.cfg.doctor_lock_path)
        if lock is None:
            raise Refused("busy", "Doctor is already running. Try again when it finishes.")
        try:
            job = self.jobs.create(op, args, ["doctor"])
            record["result"] = f"accepted job={job['id']}"
            self.audit(record)
        except BaseException:
            os.close(lock)
            raise
        threading.Thread(target=self.run_doctor, args=(job, lock, dict(record)), daemon=True).start()
        return {"ok": True, "result": {"job": job["id"]}}

    def start_key_test(self, op, args, record):
        """Run the tool's test-keys as a job, one at a time.

        It takes its own lock, not the persona-change lock: the test writes only health results, drops
        the answer for a key that was replaced during the call, and may run beside a rotation.
        """
        lock = try_lock(self.cfg.keys_lock_path)
        if lock is None:
            raise Refused("busy", "A key test is already running. Try again when it finishes.")
        try:
            job = self.jobs.create(op, args, ["test_keys"])
            record["result"] = f"accepted job={job['id']}"
            self.audit(record)
        except BaseException:
            os.close(lock)
            raise
        threading.Thread(target=self.run_key_test, args=(job, lock, dict(record)), daemon=True).start()
        return {"ok": True, "result": {"job": job["id"]}}

    def run_key_test(self, job, lock, record):
        rc = 1
        try:
            self.jobs.set(job["steps"][0], state="running")
            # The output is dropped: the results are read again by secrets_list, from fixed fields.
            rc, _ = run(self.cfg, tool_argv(self.cfg, "test-keys"), timeout=KEY_TEST_TIMEOUT)
        finally:
            os.close(lock)
            state = "succeeded" if rc == 0 else "failed"
            self.jobs.set(job["steps"][0], state=state)
            self.jobs.set(job, state=state, finished=time.strftime(UTCNOW, time.gmtime()), message=
                          "The test finished. The Secrets page has each result." if rc == 0 else
                          "The test did not finish. Results on the Secrets page may be old or missing.")
        record.update(time=time.strftime(UTCNOW, time.gmtime()), result=f"{state} job={job['id']} exit={rc}")
        try:
            self.audit(record)
        except Exception:
            print("haven-admin-agent: could not write a job result to the audit log", file=sys.stderr, flush=True)

    def run_doctor(self, job, lock, record):
        # Fixed argv. --no-cloud skips the R2 checks, so the agent never needs
        # backup credentials. The deploy gate runs the same form.
        argv = [str(self.cfg.app_dir / "doctor.sh"), "--no-cloud"]
        rc = 1
        try:
            self.jobs.set(job["steps"][0], state="running")
            # HOME is root's home, as under sudo, so doctor resolves its default paths.
            # Nothing else comes from the caller.
            rc, out = run(self.cfg, argv, timeout=DOCTOR_TIMEOUT, env=DOCTOR_ENV)
            ran = rc in DOCTOR_OVERALL
            result = parse_doctor(out, rc) if ran else None
            self.jobs.set(job["steps"][0], state="succeeded" if ran else "failed")
            self.jobs.set(job, result=result)
            message = {0: "Doctor found no problems.", 1: "Doctor found warnings.",
                       2: "Doctor found failures."}.get(rc, "Doctor could not run to the end.")
            state = "succeeded" if ran else "failed"
        except Exception:
            state, message = "failed", "Doctor could not run to the end."
        finally:
            os.close(lock)
        self.jobs.set(job, state=state, finished=time.strftime(UTCNOW, time.gmtime()), message=message)
        # The audit line records the exit status only, never doctor output.
        record.update(time=time.strftime(UTCNOW, time.gmtime()), result=f"{state} job={job['id']} exit={rc}")
        try:
            self.audit(record)
        except Exception:
            print("haven-admin-agent: could not write a job result to the audit log", file=sys.stderr, flush=True)

    def plan(self, op, args, caller=Caller("cli", None)):
        """Check preconditions under the lock and stage any new declaration."""
        cfg = self.cfg
        if op == "matrix_link_answer":
            argv = ["python3", "-IB", str(cfg.scripts / "persona-owner.py"), "answer-link", caller.user,
                    "yes" if args["accept"] else "no", args["account"], "--restart"]
            return {"steps": [("link", argv, False)], "stage": None, "live": None, "inherit_lock": True,
                    "timeout": MATRIX_JOB_TIMEOUT}
        if op == "accept_move":
            persona = args["persona"]
            move = ((self.record_of_owners() or {}).get("moves") or {}).get(persona)
            if not move or move["from"] != caller.user:
                raise Refused("conflict", "No move of that persona is proposed.")
            argv = ["python3", "-IB", str(cfg.scripts / "persona-owner.py"), "accept-by", persona, caller.user]
            return {"steps": [("move", argv + (["--restart"] if args.get("restart") else []), False)],
                    "stage": None, "live": None, "inherit_lock": True, "timeout": MATRIX_JOB_TIMEOUT}
        if "personas" in args:
            return self.plan_bulk(op, args["personas"])
        if "archives" in args:
            return self.plan_bulk_archives(op, args["archives"])
        if op == "delete_persona":
            return self.plan_delete(args)
        if op.startswith("matrix_"):
            return self.plan_matrix(op, args)
        persona = args.get("persona")
        routes = [str(cfg.scripts / "persona-routes.sh")] + ([persona] if persona else [])
        if op == "reapply_routes":
            if persona and read_declaration(cfg, persona) is None:
                raise Refused("not_found", "No declaration for that persona.")
            return {"steps": [("routes", routes, False)], "stage": None, "live": None}
        if op == "restore_persona":
            return self.plan_restore(args["archive"])
        if op == "secret_rotate":
            return self.plan_secret_rotate(args)
        if op == "rotate_all_keys":
            return self.plan_rotate_all()
        if op == "cloudflare_rotate":
            name, command = CLOUDFLARE_KEYS[args["key"]]
            if store_has(cfg, name, "pending"):
                raise Refused("conflict", "A rotation of that key is already waiting to finish.")
            if not store_has(cfg, name):
                raise Refused("conflict", "Haven does not manage that key yet. Its first rotation is a command on the host.")
            # Fixed argv. The tool refuses an R2 rotation while a backup job runs, and never takes over a value here.
            return {"steps": [(f"cloudflare_{args['key']}", tool_argv(cfg, command), False)], "stage": None, "live": None}
        if op in ENCRYPTION_WRITES:
            return self.plan_encryption(op, args)
        current = read_declaration(cfg, persona)
        if op == "archive_persona":
            if current is None:
                raise Refused("not_found", "No declaration for that persona.")
            # Fixed argv: the script, then the validated name. No other input.
            archive = ("archive", [str(cfg.scripts / "persona-archive.sh"), persona], False)
            # The key is disabled once the data is archived (ADR-0014). A provider failure never blocks it.
            keys = key_steps(cfg, "disable", persona)
            if not current[2]["apps"]:
                return {"steps": [archive] + keys, "stage": None, "live": None}
            # An enabled persona is disabled first in the same job (#518, as delete_persona does). If any
            # disable step fails, the archive step never runs and the persona is left as it was.
            group = self.plan("disable_persona", {"persona": persona})
            return dict(group, steps=group["steps"] + [archive] + keys)
        if op == "create_persona":
            if current is not None:
                raise Refused("exists", "That persona already has a declaration.")
            # Encryption is mandatory for a new persona (#504, ADR-0011): refuse before anything is staged.
            if marker_state(cfg) != "present":
                raise Refused("unavailable", "Persona encryption is not turned on for this host. Finish the host "
                                             "steps on the Encryption page, then create the persona.")
            apps, internet, mode = args["apps"], args["internet"], 0o600
            capabilities = []
        else:
            if current is None:
                raise Refused("not_found", "No declaration for that persona.")
            _, mode, parsed = current
            capabilities = parsed["capabilities"]
            if op == "disable_persona" and not parsed["apps"]:
                raise Refused("conflict", "That persona is already disabled.")
            if op == "enable_persona" and parsed["apps"]:
                raise Refused("conflict", "That persona is already enabled.")
            if op == "disable_persona":
                apps = []
            else:
                apps = args["apps"] if op in ("set_apps", "enable_persona") else parsed["apps"]
            internet = args["internet"] if op == "set_internet" else \
                (parsed["network"] if parsed["network"] in ("lan", "tailscale") else parsed["internet"])
        # #604: an explicit selection replaces the saved one; dropping Hermes clears it; otherwise it is kept.
        if "capabilities" in args:
            capabilities = args["capabilities"]
            if capabilities and "hermes" not in apps:
                raise Refused("invalid_field", "Capabilities need the hermes app.")
        elif apps and "hermes" not in apps:
            capabilities = []
        # #684: a persona keeps its owner. A new one is its creator's; from the command line, the owner of Haven's.
        tool, owner = cfg.scripts / "persona-owner.py", None
        if current is not None:
            owner = DECLARATION.fullmatch(current[0].decode("ascii")).group(5)
        elif caller.user:
            owner = caller.user
        elif tool.is_file():
            rc, out = run(cfg, ["python3", "-IB", str(tool), "first"], timeout=READ_TIMEOUT)
            if rc != 0:
                raise Refused("failed", "The persona owner record could not be read.")
            owner = out.decode("ascii", errors="replace").strip() or None
        stage = stage_declaration(cfg, persona, apps, internet, mode, capabilities, owner)
        steps = [
            ("provision", [str(cfg.scripts / "provision-persona.sh"), "--declaration"], True),
            ("reconcile", [str(cfg.scripts / "persona-hermes.sh"), "reconcile"], True),
            ("routes", routes, False),
        ]
        if op == "create_persona" and internet is True and store_has(cfg, MANAGEMENT_SECRET):
            # Hermes and Canvas each get their own key with a monthly limit. If the provider is unreachable the
            # persona still exists and the Secrets page shows the key as missing (ADR-0014).
            steps += [key_step(cfg, step, persona) for app, step in
                      (("hermes", "key_create"), ("canvas", "canvas_key_create")) if app in apps]
        if op in ("set_apps", "enable_persona"):
            # #600: Canvas's key is disabled while the persona does not have Canvas, and enabled when it is back.
            # A persona that never had one is offered a key on the Secrets page.
            had, has = "canvas" in parsed["apps"], "canvas" in apps
            if op == "enable_persona" or had != has:
                steps += canvas_key_steps(cfg, "enable" if has else "disable", persona)
        return {
            "steps": steps,
            "stage": stage,
            "live": declarations_dir(cfg, persona),
        }

    def plan_delete(self, args):
        """Plan delete_persona (#410) for one persona or one archive. Nothing runs here.

        An enabled persona is disabled first in the same job; if any of those steps fails the delete
        step never runs. The delete step is a fixed argv: the script, the form flag and the validated
        name. Every delete is a secure delete (#505); the script has no other mode.
        """
        cfg = self.cfg
        script = str(cfg.scripts / "persona-delete.sh")
        if "archive" in args:
            archive = args["archive"]
            if cfg.data_dir is None:
                raise Refused("unavailable", "The Haven data directory is not configured.")
            try:
                st = os.lstat(cfg.data_dir / "persona-archive" / archive)
            except OSError:
                raise Refused("not_found", "No such archive.") from None
            if not stat.S_ISDIR(st.st_mode):
                raise Refused("not_found", "No such archive.")
            owner = ARCHIVE_NAME.fullmatch(archive).group(1)
            # The key goes with the last archive of a persona that no longer exists, never while it could return.
            others = [name for name in os.listdir(cfg.data_dir / "persona-archive")
                      if name != archive and ARCHIVE_NAME.fullmatch(name) and ARCHIVE_NAME.fullmatch(name).group(1) == owner]
            keys = key_steps(cfg, "delete", owner) if not others and read_declaration(cfg, owner) is None else []
            if not others and read_declaration(cfg, owner) is None and store_has(cfg, f"github-persona-{owner}"):
                keys.append(key_step(cfg, "token_delete", owner))
            return {"steps": [("delete", [script, "--archive", archive], False)] + keys, "stage": None,
                    "live": None, "persona": owner, "timeout": DELETE_TIMEOUT}
        persona = args["persona"]
        current = read_declaration(cfg, persona)
        if current is None:
            raise Refused("not_found", "No declaration for that persona.")
        delete = ("delete", [script, "--persona", persona], False)
        keys = key_steps(cfg, "delete", persona)
        if store_has(cfg, f"github-persona-{persona}"):
            keys.append(key_step(cfg, "token_delete", persona))
        if not current[2]["apps"]:
            return {"steps": [delete] + keys, "stage": None, "live": None, "timeout": DELETE_TIMEOUT}
        group = self.plan("disable_persona", {"persona": persona})
        return dict(group, steps=group["steps"] + [delete] + keys, timeout=DELETE_TIMEOUT)

    def plan_bulk(self, op, personas):
        """Plan a batch (#478): the single-persona plan for each name, one group each, run in order.

        Every precondition is checked now, under the lock. One persona that fails a check refuses
        the whole batch and nothing is staged or run. The steps are named <persona>/<step>.
        """
        groups = []
        try:
            for persona in personas:
                group = self.plan(op, {"persona": persona})
                groups.append(dict(group, persona=persona))
        except BaseException:
            for group in groups:
                if group["stage"] is not None:
                    group["stage"].unlink(missing_ok=True)
            raise
        steps = [(f"{group['persona']}/{name}", argv, from_stage)
                 for group in groups for name, argv, from_stage in group["steps"]]
        return {"steps": steps, "stage": None, "live": None, "bulk": groups}

    def plan_bulk_archives(self, op, archives):
        """Plan a batch of archives (#506): the single-archive plan for each name, one group each, in order.

        Every precondition is checked now, under the lock; one that fails refuses the whole batch.
        Two archives of one persona cannot both be rehydrated: the second would find the name in use.
        """
        groups, seen = [], set()
        for archive in archives:
            if op == "restore_persona":
                persona = ARCHIVE_NAME.fullmatch(archive).group(1)
                if persona in seen:
                    raise Refused("conflict", "Two of the archives are of the same persona. Rehydrate one at a time.")
                seen.add(persona)
                group = self.plan_restore(archive)
            else:
                group = self.plan_delete({"archive": archive})
            groups.append(dict(group, archive=archive))
        steps = [(f"{group['archive']}/{name}", argv, from_stage)
                 for group in groups for name, argv, from_stage in group["steps"]]
        return {"steps": steps, "stage": None, "live": None, "bulk": groups}

    def plan_encryption(self, op, args):
        """Check the state each encryption operation needs, then plan its one fixed step (#490)."""
        cfg = self.cfg
        if op == "enable_persona_encryption":
            host = host_readiness(cfg)
            if host["marker"] != "absent":
                raise Refused("conflict", "Encryption is already enabled, or its marker is not a plain root-owned file.")
            if not host_ready(host):
                raise Refused("conflict", "A readiness item is not met. Open the Encryption page to see which.")
            # The directory that will hold the marker must be root-controlled.
            try:
                st = os.lstat(cfg.marker.parent)
            except OSError:
                raise Refused("unsafe", "The marker directory is not available.") from None
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != cfg.owner_uid or st.st_mode & 0o022:
                raise Refused("unsafe", "The marker directory must be root-controlled.")
            # Fixed argv: an empty root-owned 0644 file, as doctor.sh tells the owner to make.
            return {"steps": [("marker", cfg.install + ["-m", "0644", "-o", str(cfg.owner_uid), "/dev/null",
                                                        str(cfg.marker)], False)],
                    "stage": None, "live": None}
        persona = args["persona"]
        if read_declaration(cfg, persona) is None:
            raise Refused("not_found", "No declaration for that persona.")
        state, leftover = persona_encryption(cfg, persona)
        script = str(cfg.scripts / "persona-encrypt.sh")
        if op == "encrypt_persona":
            if marker_state(cfg) != "present":
                raise Refused("conflict", "Encryption is not enabled on this host.")
            if state != "unencrypted":
                raise Refused("conflict", "Only an unencrypted persona can be encrypted.")
            # Fixed argv: the script, then the validated name. No other input.
            return {"steps": [("encrypt", [script, persona], False)], "stage": None, "live": None,
                    "timeout": ENCRYPT_TIMEOUT, "inherit_lock": True}
        if state != "encrypted":
            raise Refused("conflict", "The persona must be encrypted with its key present.")
        if not leftover:
            raise Refused("not_found", "That persona has no plaintext copy.")
        rc, _ = run(cfg, [str(cfg.scripts / "provision-persona.sh"), persona, "--check"], timeout=READ_TIMEOUT)
        if rc != 0:
            raise Refused("conflict", "The persona does not pass its provisioning check.")
        return {"steps": [("remove_plaintext", [script, persona, "--remove-plaintext"], False)],
                "stage": None, "live": None, "timeout": ENCRYPT_TIMEOUT, "inherit_lock": True}

    def plan_matrix(self, op, args):
        """One fixed command: persona-matrix.py with this agent's apply lock handed down, or (#646)
        matrix-admin.py or matrix-server.sh, refused here first where it can be."""
        cfg, account = self.cfg, args.get("account")
        if op == "matrix_restart" or op in MATRIX_ACCOUNT_CHANGES + MATRIX_GROUP_CHANGES:
            if op == "matrix_restart":
                found = matrix_server_read(cfg, "matrix_status")
                # Owner decision of 2026-12-29: an unhealthy, stopped or silent server may be restarted. Never
                # when Matrix is off or the directory is not unlocked: `start` would unlock it.
                if (found.get("enabled"), found.get("directory")) != (True, "encrypted"):
                    raise Refused("conflict", "Matrix is off, or its directory is not unlocked. Nothing was restarted.")
                step = ["bash", str(cfg.scripts / "matrix-server.sh"), "start"]
            elif op in MATRIX_GROUP_CHANGES:
                _group_check(cfg, op, args)
                if op == "matrix_group_create":
                    members = [f"--member={name}" for name in args["members"]]
                    argv = ["group-create", f"--admin={args['admin']}", *members, "--", args["name"]]
                elif op == "matrix_group_delete":
                    argv = ["group-delete", f"--confirm={args['confirm']}", "--", args["group"]]
                else:
                    how = "add" if "add" in args else "remove"
                    argv = [f"group-{how}", args["group"], args[how]]
                step = matrix_argv(cfg, "matrix-admin.py", *argv)
            else:
                disable = args.get("enabled") is False
                matrix_changeable(cfg, account, keep_owner=disable or op == "matrix_account_remove")
                if args.get("enabled") is True:
                    self.not_locked_for_a_person(account)
                if op == "matrix_account_remove":
                    argv = ["account-remove", account, "--confirm", args["confirm"]]
                elif op == "matrix_device_remove":
                    argv = ["device-remove", account] + (["--all"] if args.get("all") else ["--", args["device"]])
                elif "display_name" in args:
                    argv = ["account-rename", account, "--", args["display_name"]]
                elif args.get("owner"):
                    argv = ["owner", account]
                else:
                    argv = ["account-disable" if disable else "account-enable", account]
                step = matrix_argv(cfg, "matrix-admin.py", *argv)
            return {"steps": [(op, step, False)], "stage": None, "live": None, "timeout": MATRIX_CHANGE_TIMEOUT,
                    "report": lambda rc, out: matrix_admin_report(cfg, op, rc, out)}
        persona, profile = args["persona"], args["profile"]
        found = read_declaration(self.cfg, persona)
        if found is None:
            raise Refused("not_found", "No declaration for that persona.")
        if op == "matrix_profile_connect" and "hermes" not in found[2]["apps"]:
            raise Refused("conflict", MATRIX_ERRORS["no_hermes"])
        if op == "matrix_profile_connect":
            argv = ["add", persona, profile, args["account"]]
        elif op == "matrix_profile_disconnect":
            argv = ["disconnect", persona, profile]
        else:
            argv = ["remove", persona, profile, "--confirm", args["confirm_account"]]
        if args.get("restart"):
            argv.append("--restart")
        return {"steps": [(MATRIX_STEPS[op], matrix_argv(self.cfg, "persona-matrix.py", *argv), False)],
                "stage": None, "live": None, "inherit_lock": True, "timeout": MATRIX_JOB_TIMEOUT,
                "report": lambda rc, out: matrix_report(op, rc, out)}

    def plan_secret_rotate(self, args):
        """Plan one rotation, or the creation of a managed key (with take_over: Manage this key)."""
        cfg, persona, mode, target = self.cfg, args["persona"], args["mode"], args.get("target", "hermes")
        found = read_declaration(cfg, persona)
        if found is None:
            raise Refused("not_found", "No declaration for that persona.")
        if target not in found[2]["apps"]:
            raise Refused("conflict", f"The persona must have {target.capitalize()} enabled.")
        if not store_has(cfg, MANAGEMENT_SECRET):
            raise Refused("conflict", "Store the OpenRouter management key first.")
        if mode == "rotate" and not store_has(cfg, KEY_APPS[target] + persona):
            raise Refused("conflict", "That persona has no managed key yet. Create one.")
        if mode == "create" and store_has(cfg, KEY_APPS[target] + persona):
            raise Refused("conflict", "That persona already has a managed key. Rotate it.")
        argv = tool_argv(cfg, mode, persona, *target_args(target)) + (["--take-over"] if args.get("take_over") else [])
        # The tool verifies and uses this agent's apply lock, and restarts only that persona's Hermes (Canvas: nothing).
        return {"steps": [(f"canvas_{mode}" if target == "canvas" else mode, argv, False)], "stage": None, "live": None}

    def plan_rotate_all(self):
        """One group per key in use that Haven makes itself. A key that cannot start is listed as skipped, never hidden."""
        groups, skipped = [], []
        for row in read_secrets(self.cfg)["secrets"]:
            if row["kind"] not in ("persona", "canvas", "cloudflare") or row["name"] == CLOUDFLARE_MANAGEMENT or row["state"] == "disabled":
                continue
            try:
                if row["kind"] == "cloudflare":
                    group = self.plan("cloudflare_rotate", {"key": row["name"][len("cloudflare-"):]})
                else:
                    group = self.plan_secret_rotate({"persona": row["persona"], "mode": "rotate",
                                                     "target": "canvas" if row["kind"] == "canvas" else "hermes"})
                groups.append(dict(group, key=row["name"]))
            except Refused:
                skipped.append(row["name"])
        if not groups:
            raise Refused("conflict", "Haven manages no key that it can rotate now.")
        # The persona keys go first: they are the likeliest to leak. The backup key goes last, before its backup.
        groups.sort(key=lambda g: (g["key"].startswith("cloudflare-"), g["key"]))
        steps = [(f"{group['key']}/{name}", argv, soft) for group in groups for name, argv, soft in group["steps"]]
        return {"steps": steps, "stage": None, "live": None, "bulk": groups, "skipped": skipped}

    def plan_restore(self, archive):
        """Refuse an unknown archive or a persona name in use, then plan the one restore step."""
        cfg = self.cfg
        persona = ARCHIVE_NAME.fullmatch(archive).group(1)
        if cfg.data_dir is None:
            raise Refused("unavailable", "The Haven data directory is not configured.")
        try:
            st = os.lstat(cfg.data_dir / "persona-archive" / archive)
        except OSError:
            raise Refused("not_found", "No such archive.") from None
        if not stat.S_ISDIR(st.st_mode):
            raise Refused("not_found", "No such archive.")
        if read_declaration(cfg, persona) is not None:
            raise Refused("conflict", "A persona with that name already exists. Archive or rename it first.")
        # Fixed argv: the script, then the validated archive name. No other input.
        keys = key_steps(cfg, "enable", persona)
        return {"steps": [("restore", [str(cfg.scripts / "persona-restore.sh"), archive], False)] + keys,
                "stage": None, "live": None, "persona": persona}

    def run_group(self, job, group, offset, lock, bulk):
        """Run one persona's steps (or the whole single-persona plan). Return (failed, replaced)."""
        stage, live = group["stage"], group["live"]
        failed = replaced = False
        step = offset
        try:
            for step, (name, argv, from_stage) in enumerate(group["steps"], offset):
                if not from_stage and stage is not None and not replaced:
                    # Provision and reconcile succeeded: replace the live file
                    # atomically before the route step reads the live directory.
                    os.replace(stage, live)
                    replaced = True
                    directory = os.open(self.cfg.declarations, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                self.jobs.set(job["steps"][step], state="running")
                extra = {}
                soft = name in SOFT_STEPS
                if group.get("inherit_lock") or name in LOCK_STEPS:
                    # persona-encrypt.sh takes the apply lock itself: hand it this one, which it verifies.
                    extra = {"env": {"PATH": CLEAN_PATH, "LC_ALL": "C", "HAVEN_APPLY_LOCK_FD": str(lock)},
                             "pass_fds": (lock,)}
                rc, out = run(self.cfg, argv, stdin_path=stage if from_stage else None,
                              timeout=group.get("timeout", STEP_TIMEOUT), **extra)
                if "report" in group:
                    # A Matrix tool's output is never shown: the job says what its fixed words mean.
                    state, message, more = group["report"](rc, out)
                    self.jobs.set(job["steps"][step], state="failed" if state == "failed" else state)
                    self.jobs.set(job, report=(state, message), matrix=dict(job.get("matrix") or {}, **more))
                    failed = state != "succeeded"
                    continue
                note = matrix_note(rc, out) if Path(argv[0]).name in MATRIX_SCRIPTS else None
                if note:
                    self.jobs.set(job["steps"][step], matrix=note)
                self.jobs.set(job["steps"][step], state="succeeded" if rc == 0 else "failed", output=redact(out))
                if rc != 0 and soft:
                    # A provider failure never blocks a persona operation: it is reported and the job goes on.
                    self.jobs.set(job, key_note=True)
                elif rc != 0:
                    failed = True
                    break
        except Exception:
            failed = True
        finally:
            if stage is not None and not replaced:
                stage.unlink(missing_ok=True)
        if failed and bulk:
            # The persona's later steps never run; the next persona's do.
            for later in job["steps"][step + 1:offset + len(group["steps"])]:
                self.jobs.set(later, state="skipped")
        return failed, replaced

    def run_job(self, job, plan, lock, records):
        groups = plan.get("bulk")
        bulk = groups is not None
        outcomes, offset = [], 0
        try:
            for group in groups or [plan]:
                outcome = self.run_group(job, group, offset, lock, bulk)
                outcomes.append(outcome)
                offset += len(group["steps"])
                if bulk:
                    self.jobs.set(job["results"][len(outcomes) - 1], state="failed" if outcome[0] else "succeeded")
        finally:
            for group in groups or [plan]:
                if group["stage"] is not None:
                    group["stage"].unlink(missing_ok=True)
            os.close(lock)
        failed = any(f for f, _ in outcomes) or len(outcomes) < len(groups or [plan])
        deleted = list(dict.fromkeys(delete_personas(group, job["persona"])[0]
                                     for group, (bad, _) in zip(groups or [plan], outcomes) if not bad)) if job.get("backup") else []
        replaced = any(r for _, r in outcomes)
        stage = None if bulk else plan["stage"]
        if not failed:
            message = "Completed, but a key step failed. The persona change was made. See Secrets." \
                if job.get("key_note") else "Completed."
        elif bulk and job["op"] == "rotate_all_keys":
            message = "Some keys were not rotated and may still be the old ones. Each result is listed below."
        elif bulk:
            ok = sum(1 for f, _ in outcomes if not f)
            noun = "archives" if "archive" in groups[0] else "personas"
            message = (f"{ok} of {len(groups)} {noun} completed. The others failed: each result is "
                       "listed below. The rest of the batch still ran.")
        elif stage is not None and not replaced:
            message = "A step failed. The declaration was not changed."
        elif replaced:
            message = "A step failed after the declaration was replaced. The next apply or deployment reconciles it."
        else:
            message = "A step failed."
        if job["op"] == "rotate_all_keys":
            if any(result["state"] == "skipped" for result in job["results"]):
                message = "Some keys were not rotated and may still be the old ones. Each result is listed below."
            if any(group["key"] == "cloudflare-r2" and not bad for group, (bad, _) in zip(groups, outcomes)):
                # The old backup key works until a complete backup used the new one, so do not wait for the night.
                try:
                    started = self.start_backup(dict(records[0], op="backup_run", args={}))["ok"]
                except Exception:
                    started = False
                self.jobs.set(job, backup_started=started)
        state = "failed" if failed else "succeeded"
        if not failed and any(step.get("matrix", {}).get("state", "").endswith("pending") for step in job["steps"]):
            message = "Done, except the Matrix server part, which is still open."
        if job.get("report"):
            state, message = job["report"]      # "unfinished" is a removal the server has not confirmed
        # A backup removal keeps the job running until it ends, but never changes its own state (#508).
        if not job.get("backup"):
            self.jobs.set(job, state=state, finished=time.strftime(UTCNOW, time.gmtime()), message=message)
        for index, record in enumerate(records):
            one_failed = outcomes[index][0] if bulk and index < len(outcomes) else failed
            record.update(time=time.strftime(UTCNOW, time.gmtime()),
                          result=f"{state if job.get('report') else 'failed' if one_failed else 'succeeded'} job={job['id']}")
            try:
                self.audit(record)
            except Exception:
                print("haven-admin-agent: could not write a job result to the audit log", file=sys.stderr, flush=True)
        if job.get("backup"):
            try:
                self.backup_phase(job, deleted, records[0])
            except Exception:
                for entry in job["backup"]:
                    if entry["state"] in ("pending", "running"):
                        self.jobs.set(entry, state="failed", reason="internal")
            self.jobs.set(job, state="failed" if failed else "succeeded", finished=time.strftime(UTCNOW, time.gmtime()), message=message)

    def backup_phase(self, job, deleted, template):
        """Remove the personas whose Pi delete succeeded from the backups (#508): one request, one unit start.

        Runs after the persona-change lock is released. Records a state for each persona on the job and one
        audit line each; it never raises into the delete's result and the delete's own state is untouched.
        """
        cfg, entries = self.cfg, {entry["persona"]: entry for entry in job["backup"]}

        def mark(names, state, reason, audited=True):
            for name in names:
                self.jobs.set(entries[name], state=state, reason=reason)
                if audited:
                    self.audit_backup(template, job, name, f"backup={state} reason={reason}", soft=True)

        mark([n for n in entries if n not in deleted], "skipped", "delete_failed")
        todo = []
        for name in deleted:
            # Fail closed: a data directory that exists, or that cannot be checked, means the persona is not gone.
            present = cfg.data_dir is None
            if not present:
                try:
                    os.lstat(cfg.data_dir / f"{name}_data")
                    present = True
                except FileNotFoundError:
                    pass
                except OSError:
                    present = True
            if present:
                mark([name], "skipped", "persona_present")  # a live persona's history is never removed
            else:
                todo.append(name)
        if not todo:
            return
        if not self._forget_lock.acquire(blocking=False):
            return mark(todo, "busy", "removal_running")
        try:
            rc, out = run(cfg, cfg.systemctl + ["--system", "show", "--property=LoadState,ActiveState", FORGET_UNIT],
                          timeout=READ_TIMEOUT)
            state = dict(UNIT_PROPERTY.findall(out.decode("utf-8", errors="replace"))) if rc == 0 else {}
            if state.get("LoadState") != "loaded":
                return mark(todo, "failed", "unit_missing")
            if state.get("ActiveState") in BACKUP_BUSY_STATES or "ActiveState" not in state:
                return mark(todo, "busy", "unit_active")
            try:
                for name in todo:  # fail closed: the request is on record before it is written
                    self.audit_backup(template, job, name, "backup=requested")
            except Exception:
                return mark(todo, "failed", "audit", audited=False)
            for name in todo:
                self.jobs.set(entries[name], state="running")
            started = int(time.time())
            try:
                write_forget_request(cfg, todo)
            except Refused as refusal:
                return mark(todo, "busy" if refusal.args[0] == "busy" else "failed", refusal.args[1])
            # Fixed argv, no shell, cleared environment, nothing from the request. Blocks until the unit ends.
            rc, _ = run(cfg, cfg.systemctl + ["--system", "start", FORGET_UNIT], timeout=cfg.forget_timeout)
            if rc == 124:
                return mark(todo, "failed", "timeout")
            drop_forget_request(cfg)
            try:
                results = read_forget_result(cfg, todo, started)
            except (ValueError, Refused):
                results = {name: ("failed", "start_failed" if rc == 127 else "result_unreadable") for name in todo}
            for name in todo:
                mark([name], *results[name])
        finally:
            self._forget_lock.release()

    def audit_backup(self, template, job, persona, result, soft=False):
        """One audit line for a persona's backup removal. A result line is best effort; a request line is not."""
        record = dict(template, time=time.strftime(UTCNOW, time.gmtime()),
                      args={"persona": persona, "remove_from_backups": True}, result=f"{result} job={job['id']}")
        try:
            self.audit(record)
        except Exception:
            if not soft:
                raise
            print("haven-admin-agent: could not write a job result to the audit log", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# Socket server
# --------------------------------------------------------------------------

def peer_uid(sock):
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _, uid, _ = struct.unpack("3i", creds)
    return uid


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        server = self.server
        if not server.slots.acquire(blocking=False):
            self._send({"ok": False, "error": "busy", "message": "Too many connections."})
            return
        try:
            self.request.settimeout(10)
            uid = peer_uid(self.request)
            raw = b""
            # Read at most one bounded request. handle() refuses a caller that
            # is not allowed before parsing anything it sent.
            limit = MAX_REQUEST + MAX_IDENTITY
            try:
                while len(raw) <= limit and not raw.endswith(b"\n"):
                    chunk = self.request.recv(limit + 1 - len(raw))
                    if not chunk:
                        break
                    raw += chunk
            except OSError:
                return
            if len(raw) > limit:
                # Discard a bounded remainder so the refusal reaches the client.
                try:
                    self.request.settimeout(1)
                    for _ in range(16):
                        if not self.request.recv(65536):
                            break
                except OSError:
                    pass
            self._send(server.agent.handle(uid, raw))
        finally:
            server.slots.release()

    def _send(self, response):
        try:
            self.request.sendall(json.dumps(response, separators=(",", ":")).encode() + b"\n")
        except OSError:
            pass


class AgentServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, agent):
        self.agent = agent
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(str(agent.cfg.socket_path), Handler, bind_and_activate=False)


def prepare(cfg):
    """Check the private audit directory and the installer-made socket directory.

    Remove only a stale socket; refuse anything else at the socket path.
    """
    try:
        os.mkdir(cfg.audit_log.parent, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(cfg.audit_log.parent)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != cfg.owner_uid or stat.S_IMODE(st.st_mode) & 0o077:
        raise RuntimeError("audit directory must be private to root")
    directory = cfg.socket_path.parent
    st = os.lstat(directory)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != cfg.owner_uid or stat.S_IMODE(st.st_mode) & 0o027:
        raise RuntimeError("socket directory must be root-owned with no group write or other access")
    try:
        existing = os.lstat(cfg.socket_path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(existing.st_mode):
        raise RuntimeError("refusing to replace a non-socket")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        try:
            probe.connect(str(cfg.socket_path))
        except OSError:
            os.unlink(cfg.socket_path)
            return
    raise RuntimeError("another agent is already listening")


def serve(cfg, ready=None):
    prepare(cfg)
    server = AgentServer(Agent(cfg))
    old = os.umask(0o177)
    try:
        server.server_bind()
    finally:
        os.umask(old)
    if cfg.admin_gid is not None:
        # ADR-0009: the dedicated admin group needs write permission to
        # connect; other users get nothing, and the 0750 directory and
        # SO_PEERCRED check still gate every caller.
        # Under remap the console's group is the mapped GID (rootful: unchanged).
        os.chown(cfg.socket_path, cfg.owner_uid, cfg.admin_gid + cfg.userns_base)
        os.chmod(cfg.socket_path, 0o660)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
    server.server_activate()
    if ready is not None:
        ready(server)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
        try:
            os.unlink(cfg.socket_path)
        except OSError:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(description="Haven admin agent (root, Unix socket only).")
    parser.parse_args(argv)
    if os.geteuid() != 0:
        print("haven-admin-agent: run as root.", file=sys.stderr)
        return 1
    os.umask(0o077)
    cfg = config_from_environment()

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        serve(cfg)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
