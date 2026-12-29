# openhands/ — retired-service notes

> **The legacy OpenHands 1.10 service is retired** ([ADR-0012](../docs/haven/adr/0012-retire-legacy-openhands.md)).
> Its compose overlay, derived agent-server image build, control script, sandbox git
> config and prompt templates are removed from the tree. The published images are not
> deleted from the registry. `OPENHANDS_STATE_DIR` holds a key nothing uses: delete it
> as `./doctor.sh` describes (#650). `${OPENHANDS_WORKSPACE}/conversations/` stays on the
> host until a separately approved deletion (ADR-0012 step 4). To bring the service back,
> revert the retirement PRs.

## Agent Canvas

Canvas runs only as a persona app: see
[Agent Canvas first use](../persona-apps/GUIDE.md#agent-canvas-first-use).

The standalone Canvas (`canvas.<TLS_DOMAIN>`, `haven-canvas.service`) is retired
(#566). The next deploy removes its unit, container, networks and firewall rules.
It never deletes `$HAVEN_DATA_DIR/canvas_data` or `CANVAS_STATE_KEY`; backups keep
copying the data while it exists ([backup README](../backup/README.md#retired-standalone-canvas-data)).
Delete both yourself once you have moved anything you still need, including unpushed
work in `canvas_data/projects`. Then remove `CANVAS_UID`, `CANVAS_GID` and
`CANVAS_STATE_KEY` from the stack environment, `canvas.<TLS_DOMAIN>` from DNS, and
revoke any provider or GitHub credential that only the standalone Canvas used.
The `haven-canvas` account and the persona name `canvas` stay reserved.

[`AGENTS.md`](AGENTS.md) holds standing instructions for maintenance agents.
