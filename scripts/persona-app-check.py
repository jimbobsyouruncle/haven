#!/usr/bin/env python3
"""Check enabled persona app definitions against Haven's persona boundary.

Reads the effective `docker compose config --format json` for one persona on
stdin. Prints only fixed messages, app names and Compose keys, never values.
With --routes, prints the reviewed browser routes of the enabled apps instead.
"""
from ipaddress import IPv4Network
from pathlib import Path
import json
import os
import re
import stat
import sys

APPS_DIR = Path(__file__).resolve().parent.parent / "persona-apps"
REPO = APPS_DIR.parent
APP_NAME = re.compile(r"[a-z][a-z0-9-]{0,15}")
RESERVED_DIRS = {"persona", "projects"}
# Rendered, persona-owned secret files an app may mount: .secrets/<app>-<kind>.
SECRET_KINDS = ("config.yaml", "env")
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
# Hermes WebUI switches that open its local-only gate (first-run setup, first
# password and the embedded terminal) to any client behind Caddy. Any value,
# even an empty one, is refused.
FORBIDDEN_ENV = {"HERMES_WEBUI_ONBOARDING_OPEN", "HERMES_WEBUI_TRUST_FORWARDED_FOR"}
BIND_KEYS = {"type", "source", "target", "read_only", "bind"}
TMPFS_KEYS = {"type", "target", "tmpfs"}
# A route's host label has no hyphen, so <persona>-<host> names one pair only.
ROUTE = re.compile(r"host=([a-z][a-z0-9]{0,15}) slot=([2-7]) port=([1-9][0-9]{0,4})")
# Each reserved, non-reused UID owns one /28. persona-firewall.py derives the
# same addresses independently; the launcher refuses any disagreement.
ROUTE_RANGE = IPv4Network("10.231.64.0/18")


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


def routes(apps, uid):
    """Return {app: (host, slot, address, port)} for enabled apps with a reviewed route."""
    found = {}
    for app in apps:
        path = APPS_DIR / app / "route"
        if not path.exists() and not path.is_symlink():
            continue
        lines = [line for line in path.read_text().splitlines()
                 if line.strip() and not line.startswith("#")] if path.is_file() else []
        match = ROUTE.fullmatch(lines[0]) if len(lines) == 1 and not path.is_symlink() else None
        if not match or int(match[3]) > 65535:
            raise Rejected(f"app {app} has an invalid browser route")
        slot = int(match[2])
        address = ROUTE_RANGE.network_address + int(uid) * 16 + slot
        found[app] = (match[1], slot, str(address), match[3])
    for field in (0, 1):
        values = [route[field] for route in found.values()]
        if len(set(values)) != len(values):
            raise Rejected("enabled apps share a browser route host or address")
    return found


def within(path, root):
    return path == root or root in path.parents


def check_volume(app, volume, data, uid, gid, base=0):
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
    # A rendered, persona-owned file under the root-only secrets directory,
    # named <app>-config.yaml or <app>-env. The launcher passes it only when
    # provisioning created it; refuse links and any other owner or mode. The
    # provisioner chowns it to the mapped owner (uid + base, #532); base is 0
    # on a rootful runtime. Exactly that owner, never the unmapped one (#587).
    secret = next((data / ".secrets" / f"{app}-{kind}" for kind in SECRET_KINDS
                   if source == data / ".secrets" / f"{app}-{kind}"), None)
    if secret and volume.get("read_only") is True:
        try:
            directory, config = (data / ".secrets").lstat(), secret.lstat()
        except OSError:
            raise Rejected(f"app {app} secret config is unreadable")
        if (stat.S_ISDIR(directory.st_mode) and directory.st_uid == 0
                and stat.S_IMODE(directory.st_mode) == 0o700 and stat.S_ISREG(config.st_mode)
                and config.st_uid == int(uid) + base and config.st_gid == int(gid) + base
                and stat.S_IMODE(config.st_mode) == 0o400 and config.st_nlink == 1):
            return
        raise Rejected(f"app {app} secret config has unsafe ownership or mode")
    raise Rejected(f"app {app} mounts a path outside its persona storage")


def environment_names(environment):
    """Variable names from Compose's map form or the raw KEY[=VALUE] list form."""
    if isinstance(environment, dict):
        return set(environment)
    if isinstance(environment, list):
        return {str(item).split("=", 1)[0] for item in environment}
    if environment is None:
        return set()
    raise Rejected("app environment must be a map or a list")


def check_service(app, service, uid, gid, data, route, base=0):
    extra = unexpected(service, SERVICE_KEYS)
    if extra:
        raise Rejected(f"app {app} requests unsupported settings: {', '.join(extra)}")
    if environment_names(service.get("environment")) & FORBIDDEN_ENV:
        raise Rejected(f"app {app} may not open the Hermes WebUI local-only gate")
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
    if route:
        # The firewall admits Caddy only to this address and port.
        if attachment.get("ipv4_address") != route[2]:
            raise Rejected(f"app {app} must use its reserved route address")
        if any(str(port) != route[3] for port in service.get("expose") or []):
            raise Rejected(f"app {app} may expose only its route port")
    elif present(attachment.get("ipv4_address")):
        # Only apps with a reviewed browser route have an ingress address.
        raise Rejected(f"app {app} may not reserve a network address")
    build = service.get("build")
    if build:
        context = Path(os.path.normpath(build.get("context") or ""))
        if unexpected(build, BUILD_KEYS) or not context.is_absolute() or not within(context, REPO):
            raise Rejected(f"app {app} must build only from the reviewed checkout")
    elif not DIGEST.fullmatch(service.get("image") or ""):
        raise Rejected(f"app {app} must pin its image by digest")
    for volume in service.get("volumes") or []:
        check_volume(app, volume, data, uid, gid, base)


def check(config, apps, uid, gid, data, network, base=0):
    check_names(apps)
    reserved = routes(apps, uid)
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
        check_service(app, services[app], uid, gid, data, reserved.get(app), base)


def main(argv):
    uid = re.compile(r"[1-9][0-9]{2}")
    if argv[1:2] == ["--routes"]:
        if len(argv) != 4 or not uid.fullmatch(argv[3]):
            sys.exit("usage: persona-app-check.py --routes APPS UID")
        try:
            check_names(argv[2].split(","))
            found = routes(argv[2].split(","), argv[3])
        except (Rejected, OSError) as error:
            sys.exit(f"Persona apps: {error if isinstance(error, Rejected) else 'unreadable route'}")
        for app, (host, slot, address, port) in sorted(found.items(), key=lambda item: item[1][1]):
            print(app, host, slot, address, port)
        return
    if len(argv) != 7 or not all(uid.fullmatch(value) for value in argv[2:4]):
        sys.exit("usage: persona-app-check.py APPS UID GID DATA_DIR NETWORK BASE < config.json")
    try:
        apps = argv[1].split(",")
        if not argv[4].startswith("/"):
            raise Rejected("data directory must be absolute")
        # The mapped-ID offset the launcher validated with haven_userns_base
        # (ADR-0013, #532): 0, or a decimal 65536..4294901759. Required, so an
        # omitted value is an error and never read as 0.
        if not re.fullmatch(r"0|[1-9][0-9]{0,9}", argv[6]) or 0 < int(argv[6]) < 65536 \
                or int(argv[6]) > 4294901759:
            raise Rejected("invalid mapped-ID offset")
        check(json.load(sys.stdin), apps, argv[2], argv[3], Path(argv[4]), argv[5], int(argv[6]))
    except (Rejected, json.JSONDecodeError, AttributeError, TypeError, OSError) as error:
        reason = str(error) if isinstance(error, Rejected) else "unreadable configuration"
        sys.exit(f"Persona apps: {reason}")


if __name__ == "__main__":
    main(sys.argv)
