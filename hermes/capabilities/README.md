# Hermes capabilities

A capability is a reviewed local MCP server that a Hermes image can carry
([ADR-0008](../../docs/haven/adr/0008-persona-runtime-isolation.md), #602). One directory per capability:

| File | Holds |
| --- | --- |
| `capability.json` | `label`, `subject` (`Finance`), `description`, `network` (`none` or `internet`), `command` |
| `requirements.in` | The one pinned package |
| `requirements.txt` | Every dependency, pinned with hashes |
| `build-requirements.txt` | Only when a dependency ships source only |

Unknown fields and unknown ids are refused. Nothing is selected by default, and an image without a
selection is unchanged. Selecting one per persona is #603; until then an owner builds with
`--build-arg HAVEN_CAPABILITIES="finance-calc owl-retirement"`.

A capability runs inside the persona's Hermes container, as the persona's user, with the persona's
files and network. It does not receive the environment's API keys. `network` records what it needs;
it does not grant or block anything, because the persona firewall decides that.

| Capability | Package | Notes |
| --- | --- | --- |
| `finance-calc` | `finance-calc-mcp==0.3.0` | No source repository is linked on PyPI. Read the wheel on every bump. Accepts tax years 2024 to 2026 only |
| `owl-retirement` | `owlplanner==2026.11.19` | About 700 MB installed. `mosek` is a dependency but unused without a license; Owl uses HiGHS |

## Changing a pin

Dependabot proposes bumps to these lock files. By hand, edit `requirements.in` and run in the capability's
directory, then read the diff and the new package:

```bash
uv pip compile --universal --python-version 3.11 --generate-hashes requirements.in -o requirements.txt
```
