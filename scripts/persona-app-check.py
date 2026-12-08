#!/usr/bin/env python3
"""Check enabled persona app definitions against Haven's persona boundary.

Reads the effective `docker compose config --format json` for one persona on
stdin. Prints only fixed messages, app names and Compose keys, never values.
"""
from pathlib import Path
import json
import os
import re
import sys

APPS_DIR = Path(__file__).resolve().parent.parent / "persona-apps"
REPO = APPS_DIR.parent
APP_NAME = re.compile(r"[a-z][a-z0-9-]{0,15}")
RESERVED_DIRS = {"persona", "projects"}
DIGEST = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
NO_NEW_PRIVILEGES = {"no-new-privileges:true", "no-new-privileges=true", "no-new-privileges"}
# Keys Compose reads from other host files before this check sees the result.
RAW_FORBIDDEN = re.compile(
    r"(^|[\s{,])[\"']?(env_file|label_file|extends|include|secrets|configs)[\"']?\s*:", re.M)
SERVICE_KEYS = {
    "build", "image", "user", "security_opt", "cap_drop", "restart", "dns",
    "dns_search", "networks", "volumes", "environment", "healthcheck",
    "mem_limit", "memswap_limit", "mem_reservation", "cpus", "pids_limit",
    "command", "entrypoint", "working_dir", "read_only", "tmpfs", "init",
    "labels", "stop_grace_period", "stop_signal", "expose", "depends_on",
    "ulimits", "shm_size", "logging", "tty", "stdin_open", "hostname",
    "platform", "pull_policy",
}
BUILD_KEYS = {"context", "dockerfile", "args", "target"}
BIND_KEYS = {"type", "source", "target", "read_only", "bind"}
TMPFS_KEYS = {"type", "target", "tmpfs"}


class Rejected(ValueError):
    pass


def present(value):
    return value not in (None, False, "", [], {}, 0)


def unexpected(mapping, allowed):
    return sorted(key for key, value in mapping.items() if key not in allowed and present(value))


def state_dir(app):
    """Hermes keeps its established private directory; other apps own one named after them."""
    return "persona" if app == "hermes" else app


def definition(app):
    return APPS_DIR / app / "compose.yml"


def check_names(apps):
    if not apps or len(set(apps)) != len(apps):
        raise Rejected("declare each app once")
    for app in apps:
        if (not APP_NAME.fullmatch(app) or (app != "hermes" and app in RESERVED_DIRS)
                or not definition(app).is_file()):
            raise Rejected(f"no reviewed definition for app {app}")
        if RAW_FORBIDDEN.search(definition(app).read_text()):
            raise Rejected(f"app {app} reads host files outside its definition")


def within(path, root):
    return path == root or root in path.parents


def check_volume(app, volume, data):
    kind = volume.get("type")
    if kind == "tmpfs":
        if unexpected(volume, TMPFS_KEYS):
            raise Rejected(f"app {app} has an unsupported tmpfs option")
        return
    if kind != "bind" or unexpected(volume, BIND_KEYS):
        raise Rejected(f"app {app} may use only persona bind mounts and tmpfs")
    # Compose omits create_host_path when false. The launcher has already
    # verified that every allowed persona directory exists.
    bind = volume.get("bind") or {}
    if unexpected(bind, {"create_host_path"}) or bind.get("create_host_path") is True:
        raise Rejected(f"app {app} bind mounts must not create host paths")
    raw = volume.get("source") or ""
    source = Path(os.path.normpath(raw))
    if not source.is_absolute() or ".." in Path(raw).parts:
        raise Rejected(f"app {app} has an unsafe mount source")
    if source in (data / "projects", data / state_dir(app)):
        return
    # Reviewed app-owned settings ship beside the definition, read-only.
    own = APPS_DIR / app
    if (within(source, own) and source != own and volume.get("read_only") is True
            and not Path(raw).is_symlink() and Path(raw).is_file()):
        return
    raise Rejected(f"app {app} mounts a path outside its persona storage")


def check_service(app, service, uid, gid, data, files_ip):
    extra = unexpected(service, SERVICE_KEYS)
    if extra:
        raise Rejected(f"app {app} requests unsupported settings: {', '.join(extra)}")
    if service.get("user") != f"{uid}:{gid}":
        raise Rejected(f"app {app} must run as the persona UID/GID")
    if "ALL" not in [str(cap).upper() for cap in service.get("cap_drop") or []]:
        raise Rejected(f"app {app} must drop all capabilities")
    options = service.get("security_opt") or []
    if not set(options) & NO_NEW_PRIVILEGES or set(options) - NO_NEW_PRIVILEGES:
        raise Rejected(f"app {app} must set only no-new-privileges")
    if service.get("restart") != "no":
        raise Rejected(f"app {app} must not restart outside the launcher")
    networks = service.get("networks") or {}
    if set(networks) != {"persona"}:
        raise Rejected(f"app {app} must join only the persona network")
    attachment = networks["persona"] or {}
    if unexpected(attachment, {"aliases", "ipv4_address"}):
        raise Rejected(f"app {app} has an unsupported network option")
    if present(attachment.get("ipv4_address")) and (
            app != "files" or attachment["ipv4_address"] != files_ip):
        # Only the existing FileBrowser route has an approved ingress address.
        raise Rejected(f"app {app} may not reserve a network address")
    build = service.get("build")
    if build:
        context = Path(os.path.normpath(build.get("context") or ""))
        if unexpected(build, BUILD_KEYS) or not context.is_absolute() or not within(context, REPO):
            raise Rejected(f"app {app} must build only from the reviewed checkout")
    elif not DIGEST.fullmatch(service.get("image") or ""):
        raise Rejected(f"app {app} must pin its image by digest")
    for volume in service.get("volumes") or []:
        check_volume(app, volume, data)


def check(config, apps, uid, gid, data, network, files_ip):
    check_names(apps)
    services = config.get("services") or {}
    if set(services) != set(apps):
        raise Rejected("each app definition must contain exactly its own service")
    if unexpected(config, {"name", "services", "networks"}):
        raise Rejected("app definitions may not declare volumes, secrets or configs")
    networks = config.get("networks") or {}
    persona = networks.get("persona") or {}
    if (set(networks) != {"persona"} or persona.get("name") != network
            or persona.get("external") is not True or unexpected(persona, {"name", "external"})):
        raise Rejected("app definitions must use the external persona network")
    for app in apps:
        check_service(app, services[app], uid, gid, data, files_ip)


def main(argv):
    if len(argv) != 7 or not all(re.fullmatch(r"[1-9][0-9]{2}", value) for value in argv[2:4]):
        sys.exit("usage: persona-app-check.py APPS UID GID DATA_DIR NETWORK FILES_IP < config.json")
    try:
        apps = argv[1].split(",")
        if not argv[4].startswith("/"):
            raise Rejected("data directory must be absolute")
        check(json.load(sys.stdin), apps, argv[2], argv[3], Path(argv[4]), argv[5], argv[6])
    except (Rejected, json.JSONDecodeError, AttributeError, TypeError, OSError) as error:
        reason = str(error) if isinstance(error, Rejected) else "unreadable configuration"
        sys.exit(f"Persona apps: {reason}")


if __name__ == "__main__":
    main(sys.argv)
