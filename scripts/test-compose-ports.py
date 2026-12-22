#!/usr/bin/env python3
"""Offline check: only the Caddy proxy may publish host ports off loopback.

Parses every Compose file in the repository (no Docker needed) and fails if a
service other than ``proxy`` publishes a port without a 127.0.0.1/::1 host IP,
or if ``proxy`` publishes anything but 80 and 443. Also pins the #555 closures:
8642 is not published, 8501 and 3000 are loopback-only. A self-test proves the
checker rejects bad inputs.
"""
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FILES = [
    "docker-compose.yml",
    "docker-compose.yml.tmpl",
    "hermes/docker-compose.hermes.yml",
    "admin/docker-compose.admin.yml",
    "persona-apps/files/compose.yml",
    "persona-apps/hermes/compose.yml",
    "persona-apps/sample-web/compose.yml",
]
LOOPBACK = {"127.0.0.1", "::1", "[::1]", "localhost"}
PROXY_PORTS = {"80", "443"}


def parse(entry):
    """Return (host_ip, published_port, target) for a short or long entry."""
    if isinstance(entry, dict):
        return (str(entry.get("host_ip", "")), str(entry.get("published", "")),
                str(entry.get("target", "")))
    spec = re.sub(r"\$\{[^}]*\}", "VAR", str(entry)).split("/")[0]
    m = re.match(r"^(?:(\[[^\]]+\]|[^:]+):)?(?:([^:]*):)?([^:]+)$", spec)
    if not m:
        return ("?", "?", "?")
    a, b, c = m.groups()
    if b is None:  # "8080" or "3000:8080" with no ip
        if a is None:
            return ("", "", c)  # container port only: not published
        return ("", a, c)
    return (a, b, c)


def violations(doc, label):
    out = []
    for name, svc in (doc.get("services") or {}).items():
        for entry in svc.get("ports") or []:
            ip, pub, target = parse(entry)
            if not pub and not ip:
                continue  # container port only, ephemeral/unpublished
            if name == "proxy":
                if pub not in PROXY_PORTS:
                    out.append(f"{label}: proxy publishes {pub!r} (only 80/443 allowed)")
            elif ip not in LOOPBACK:
                out.append(f"{label}: service {name} publishes {entry!r} off loopback")
            if "8642" in (pub, target):
                out.append(f"{label}: {name} publishes the Hermes API port 8642")
    return out


def load(rel):
    """Minimal line parser (no PyYAML on the CI runner): services -> ports.

    Handles block-style ``ports:`` lists of short-syntax strings, which every
    Compose file here uses; a long-form mapping entry is kept verbatim so the
    check rejects it rather than silently skipping it.
    """
    services, name, in_ports = {}, None, False
    in_services = False
    for raw in (REPO / rel).read_text().splitlines():
        line = raw.split(" #")[0].rstrip() if not raw.lstrip().startswith("#") else ""
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            in_services = line.strip() == "services:"
            name, in_ports = None, False
        elif in_services and indent == 2 and line.strip().endswith(":"):
            name, in_ports = line.strip()[:-1], False
            services[name] = {"ports": []}
        elif in_services and name and indent == 4:
            in_ports = line.strip() == "ports:"
        elif in_ports and name and line.strip().startswith("- "):
            services[name]["ports"].append(line.strip()[2:].strip().strip("\"'"))
    return {"services": services}


def published(doc, svc):
    return [parse(e) for e in doc["services"][svc].get("ports") or []]


def selftest():
    bad = {"services": {"x": {"ports": ["3000:8080"]},
                        "y": {"ports": ["0.0.0.0:9:9"]},
                        "proxy": {"ports": ["80:80", "8080:80"]}}}
    assert len(violations(bad, "t")) == 3, violations(bad, "t")
    good = {"services": {"x": {"ports": ["127.0.0.1:3000:8080", "8080"]},
                         "y": {"ports": [{"target": 1, "published": "2", "host_ip": "::1"}]},
                         "proxy": {"ports": ["80:80", "443:443/udp"]}}}
    assert violations(good, "t") == [], violations(good, "t")
    assert violations({"services": {"h": {"ports": ["127.0.0.1:8642:8642"]}}}, "t")


def main():
    selftest()
    problems = []
    for rel in FILES:
        problems += violations(load(rel), rel)
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    for rel in ("docker-compose.yml", "docker-compose.yml.tmpl"):
        assert ("127.0.0.1", "3000", "8080") in published(load(rel), "open-webui"), rel
    hermes = published(load("hermes/docker-compose.hermes.yml"), "hermes")
    assert hermes == [("127.0.0.1", "VAR", "8501")], hermes
    print("ok: only the proxy publishes off loopback")
    return 0


if __name__ == "__main__":
    sys.exit(main())
