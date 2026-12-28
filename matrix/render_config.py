#!/usr/bin/env python3
"""Print the Matrix server's config for one server name. No secrets (#629).

Usage: render_config.py SERVER_NAME
Secrets come from a second config file in the server's encrypted directory.
The output is JSON, which Synapse reads as YAML.
"""
import json
import re
import sys
from pathlib import Path

TEMPLATE = Path(__file__).with_name("homeserver.yaml.tmpl")
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
SERVER_NAME = re.compile(rf"(?:{LABEL}\.)+[a-z]{{2,63}}")


def render(server_name):
    if not isinstance(server_name, str) or len(server_name) > 230 or not SERVER_NAME.fullmatch(server_name):
        raise ValueError("the server name must be a lowercase domain name")
    text = TEMPLATE.read_text().replace("@SERVER_NAME@", server_name)
    left = re.search(r"@[A-Z_]+@", text)
    if left:
        raise ValueError(f"no value for {left.group()}")
    return json.dumps(json.loads(text), indent=2) + "\n"


def main(argv):
    try:
        if len(argv) != 1:
            raise ValueError("usage: render_config.py SERVER_NAME")
        sys.stdout.write(render(argv[0]))
    except (OSError, ValueError) as error:
        print(f"render_config: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
