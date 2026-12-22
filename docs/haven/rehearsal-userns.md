# ADR-0013 option B, stage 1: the userns-remap rehearsal harness

Implements [#535](https://github.com/jimbobsyouruncle/haven/issues/535) under
[ADR-0013](adr/0013-rootless-container-runtime.md) ("Option B plan", "Second-daemon
rehearsal", criteria R1 to R12). **This page and the harness change nothing in
production.** Merging them deploys a script that only runs when the host owner
starts it. Running it on Jarvis is an **owner host step** (below); nothing here
claims the rehearsal has been run or that any criterion passes.

## What it is

`scripts/rehearsal-userns.sh` starts a **second, isolated `dockerd`** with
`userns-remap`, brings up one synthetic persona stack, runs R1 to R12 as
sanitized pass/fail rows, tears everything down, and prints a block the owner
pastes into ADR-0013. Helpers: `scripts/lib/rehearsal-firewall.py` (runs the
real `scripts/persona-firewall.py` policy against the rehearsal daemon) and
`scripts/lib/rehearsal-fscrypt.py` (a synthetic fscrypt directory).

## Design decision: the second daemon lives in its own network namespace

ADR-0013 decision 5 asks for the second daemon to be as isolated as the live
one, with its own firewall rules, and for the harness to stop and report if it
cannot be isolated from the production chains. Two `dockerd` processes in the
**same** network namespace both program `DOCKER`, `DOCKER-USER`, `FORWARD` and
NAT, and a starting `dockerd` rebuilds its chains. That cannot be isolated
safely, so the harness does not attempt it. Instead the second daemon runs with
`ip netns exec haven-rehearsal dockerd ...`:

- its iptables tables, bridges, routes and `docker0` equivalent are private to
  that namespace. The real persona firewall policy (`persona-firewall.py`: the
  `INPUT`/`OUTPUT`/`FORWARD` hooks, the `-out`/`-in` chains, the raw
  `PREROUTING` accept, the uplink and blocked-destination rules) is applied
  there, so the production chains are never written;
- the namespace has **no path to the host, the LAN or the internet**: its
  default route leads to a black-hole dummy link. The only other attachment is a
  veth between it and a second throwaway namespace used as the R4 client. The
  harness adds no interface, address, route or rule to the host namespace;
- the daemon's mounts live in its own mount namespace and vanish with it.
  `ip netns exec` replaces `/sys` and so loses the cgroup mount, which `dockerd`
  needs ("Devices cgroup isn't mounted"); the harness binds the host's cgroup tree
  back. It is a bind and not a new cgroup2 mount, because a new mount would reset
  the host-wide cgroup2 options;
- production's `containerd` is **hidden** from the second daemon by an empty tmpfs
  over `/run/containerd` in that mount namespace. `dockerd` otherwise adopts a
  containerd it finds there. With it hidden, it starts its own under its exec root;
- the harness **proves isolation before it runs any check**: `/proc/<pid>/ns/net`
  of `dockerd` must differ from PID 1's, and the `DOCKER`/`DOCKER-USER` chains must
  be found inside the namespace. Otherwise it records `R1 FAIL` and stops;
- R1 compares the production side before the run, after the daemon starts, at the
  end and after teardown: `iptables-save` and `ip6tables-save` (counters
  removed), host link names, and the production daemon's container and network
  lists. Any change records `R1 FAIL`. An unrelated change on the host during the
  run (a production container restarting) also appears there; read the category
  it names before concluding.

**What this does not test.** Because the namespace is separate, the harness does
not exercise two daemons *sharing* host chains. That is deliberate: cutover
(stage 4) replaces the single production daemon's mode and never runs two. The
rehearsal tests the real chains and the real policy code on a private copy.

Other isolation, all by construction in the script: its own `--data-root`,
`--exec-root` (which also gives the managed containerd its own state), socket
and pidfile under `/run/haven-rehearsal` and `/var/lib/haven-rehearsal`; its own
`--config-file` (the production `/etc/docker/daemon.json` is never read); a
non-overlapping `bip` and address pool in `10.238.0.0/15`; the cgroup parent
`haven-rehearsal`; and a dedicated remap account `haven-rehearsal` with its own
65536-ID range that the harness picks above every existing `/etc/subuid`,
`/etc/subgid`, `passwd` and `group` entry. Preflight refuses if the host already
uses addresses in `10.238.0.0/15`.

## Safety rules the script enforces

- Refuses unless run by **root**, with the explicit `--i-am-the-owner` flag, with
  `DOCKER_HOST`/`DOCKER_CONTEXT` unset and a base directory whose name contains
  `haven-rehearsal`. The offline tests use stubs and a test-only flag that
  relocates host paths; production runs cannot set it.
- The production daemon is queried **only** with `docker ps -a` and
  `docker network ls` (IDs and names), through a wrapper that refuses any other
  command. Every other docker call names the rehearsal socket explicitly.
- **No production secret or record is used.** No device key, no
  `/etc/haven/persona-keys`, no reservation ledger, no persona account, no R2, no
  backup repository. `provision-persona.sh` is deliberately **not** run, because it
  writes the production ledger and host accounts. The synthetic fscrypt key is
  random, kept in a `0600` file under `/run/haven-rehearsal` (tmpfs) and removed
  at teardown.
- No new egress: the namespace cannot reach the network, so images are built from
  a static `busybox` with `docker import`. Nothing is pulled.
- Teardown runs on **every exit** (also an abort, Ctrl-C or error), is idempotent
  and can be run alone. A run first removes leftovers of an earlier crashed run.
  It removes only what carries the rehearsal names or sits under the marked
  base directory, and refuses a base directory that is not empty and not marked.
  The remap account is removed only if its comment shows the harness made it.

## What each criterion tests, and what it does not

| ID | Tested by the harness | Not tested here |
| --- | --- | --- |
| R1 | Remap on (`SecurityOptions`), isolation proved, production chains, links, containers and networks identical at four points | Two daemons sharing chains (by design) |
| R2 | Container uid 998 shows as host uid base+998; writes outside mounts refused; image built on the rehearsal data-root by `docker import` | Registry pull path and the pinned production images (no egress) |
| R3 | Real `persona-firewall.py` policy on the rehearsal bridges: named bridge, fixed address pin, tagged chains, same-persona control, then persona-to-persona and host-gateway blocked | `canvas-firewall.py` and `sandbox-firewall.sh` (not in R1 to R12; stage 4 live checks) |
| R4 | Source address survives DNAT for a trusted and an untrusted client; `Caddyfile.tmpl` `trusted_only` ranges applied to what the container saw | Caddy itself (cannot be pulled); it is a stand-in responder, so this is the DNAT and range model |
| R5 | `0:0:700` parents; mapped child writable by its persona; the other persona's child unreadable | |
| R6 | Read-only repo bind, `0444` marker, measured read-only mount, a missing source refused (`create_host_path: false` behavior) | The real status measured paths (need the real stack) |
| R7 | `pause`/`unpause` effect, and `memory.max`, `pids.max`, `cpu.max` read back inside the container | Skipped (not passed) on a host without cgroup v2 |
| R8 | A capture-style account holding only `CAP_DAC_READ_SEARCH` reads a mapped-owner file; without the capability it cannot (control); the `read-probe.sh` walk is clean | The real `haven-backup` unit and `backup.sh` (they write production state and R2) |
| R9 | Pre-migration tree captured with `tar`, restored into the mapped layout with the mapping step (opens as the persona in a container) and back with the inverse (original owners) | `backup/restore.sh`, restic, and a real unmapped daemon (tracked with #523 and stage 3) |
| R10 | Ledger-based re-ownership then reversal, symlinks included, listing diff identical | The production tooling (stage 3, #533) |
| R11 | The old `uid:DOCKER_GID` socket arrangement fails closed under remap (with a positive control); with `--python-image-tar`, `SO_PEERCRED` shows the mapped host uid | The read-only status proxy (stage 2, #532); `SO_PEERCRED` is skipped without an image that has `python3` (`--python-image-tar`, or the status image in `--real-images-tar`, see below) |
| R12 | Locked boot (key removed): the guard refuses, an unguarded start also fails and creates nothing; after unlock it starts; teardown leaves no process, socket, namespace, cgroup, account or data | Needs a filesystem with fscrypt; skipped otherwise |

A **SKIP is not a pass.** The overall verdict is `PASS` only if every row passes,
`INCOMPLETE` (exit 3) if nothing failed but something was skipped, and `FAIL`
(exit 1) otherwise. Exit 0 means every row passed.

A `FAIL` report ends with the last 60 lines of the second daemon's log, plus the
errors of the harness's own probes, because teardown deletes the log. IP addresses
and the host name are masked. Leave that block out when pasting results into the ADR.

## Owner steps on Jarvis (not done by this PR)

Run from the deployed checkout of `main` after the PR is merged and deployed.
The commands change the host (a namespace, one system account with a subordinate
ID range, one running `dockerd`), all removed again by teardown; none changes the
production daemon. If you want a maintenance window, take one: the harness is
designed not to disturb production, and that is exactly what R1 checks.

```bash
cd /path/to/haven   # the deployed checkout
# 1. Needs a static busybox (the harness checks and refuses a dynamic one).
sudo apt-get install -y busybox-static            # if /bin/busybox is not static
# 2. Read-only checks; creates nothing. Shows the ID range it would use.
sudo bash scripts/rehearsal-userns.sh preflight --i-am-the-owner
# 3. The rehearsal. Prints the results block and writes it to a 0600 file.
sudo bash scripts/rehearsal-userns.sh run --i-am-the-owner --report /root/rehearsal-r1-r12.md
# 4. Only if a run was interrupted or you want to be sure nothing remains:
sudo bash scripts/rehearsal-userns.sh teardown --i-am-the-owner
```

Optional, for the `SO_PEERCRED` half of R11 (skipped without it): the simplest
route is the real-image run below, which uses the stack's own `haven-status`
image (python base, already on the host). Alternatively provide any image that
has `python3`, for example the pinned sample-web one. Creating the tar
adds a local tag in the production image store, so skip it if you prefer; R11 then
stays `SKIP`.

```bash
docker pull python:3.15.2-alpine@sha256:5958ff510401d845cd39ae2c4a56503425026b4a9b344d86df5454918adbee79
docker tag  python:3.15.2-alpine@sha256:5958ff510401d845cd39ae2c4a56503425026b4a9b344d86df5454918adbee79 haven-rehearsal/python:1
docker save haven-rehearsal/python:1 -o /root/rehearsal-python.tar
sudo bash scripts/rehearsal-userns.sh run --i-am-the-owner \
  --python-image-tar /root/rehearsal-python.tar --python-image-ref haven-rehearsal/python:1
docker rmi haven-rehearsal/python:1 && rm /root/rehearsal-python.tar   # afterwards
```

### Optional: real images under remap (#545)

R1 to R12 use a static busybox, so Caddy, Ollama and Open WebUI were never
started under remap. `--real-images-tar FILE` adds three rows, `IMG-caddy`,
`IMG-ollama` and `IMG-open-webui`, and lets R11's `SO_PEERCRED` half use the
status image from the same tar. **Without the flag nothing changes**: the run
is the offline one, with twelve rows, and no image is loaded.

What each `IMG-` row does, per service, on the second daemon only:

1. loads the owner's tar into the rehearsal daemon's own image store (never the
   production store) and takes each image reference from the pinned default in
   `docker-compose.yml` (digest removed, because `docker save` keeps tags);
2. gives the service a data directory **owned `base:base` by the harness**. The
   real services run as container root, which under remap is host uid `base`, and
   cannot write `0:0` directories. `persona-reown.py apply-root` (#543) is the
   production step for that; this harness deliberately does **not** call it, so
   the check does not depend on it or vouch for it. The harness does the same
   ownership change itself so the check is meaningful, and the harness step can
   be swapped for the tool later;
3. runs a **control**: the same image as container root against a `0:0`
   directory must be refused. A control that succeeds means remap is not in
   effect and the row FAILs; a Docker error (exit 125 and up) is not a refusal;
4. starts the image `--network none`, publishing nothing, with the compose
   memory ceiling and (for Caddy) `no-new-privileges`, no extra capability,
   device, socket or host mount beyond its data directory (and a minimal
   rehearsal `Caddyfile` for Caddy);
5. waits (`--real-image-timeout`, default 600 s) for the service's **own
   compose healthcheck command**, run inside it; checks that its process is host
   uid `base` (container root, not host root); has container root write a file
   in the data directory and sees it arrive as `base:base` on the host; and reports
   how many entries the service created there itself (information, not a pass
   criterion).

Row meaning: PASS = started, healthy, root mapped, data directory writable and
the control refused. FAIL = any of them not. SKIP = that image is not in the tar
(not a pass). A FAIL report appends the last 20 log lines of the failed container
to the existing masked log tail; leave that block out when pasting.

**Not covered:** `status` (the app), Canvas and Hermes. They need
the real stack (the Docker socket, the Caddy ingress, the Hermes overlay) and
their remap behavior belongs to the stage 2 seams and the cutover. Open WebUI runs
with `HF_HUB_OFFLINE=1` and `ENABLE_OLLAMA_API=false` because the container has
no network, so first-start model downloads and an Ollama connection are not
exercised. Ollama runs with no model loaded. The `Caddyfile` is a minimal
rehearsal one, so this shows that Caddy starts and writes `/data` under remap, not
that the production Caddyfile is valid. Healthy here is not the cutover.

**No registry opt-in is offered.** The rehearsal network namespace has no route
out by design, and giving it one would weaken the isolation this harness proves
first. Instead, `docker save` copies images that are already in the production
image store; it only reads them and adds no tag. If an image is not there under
the pinned tag, the save fails and you decide what to pull, outside the harness.
The images are large (Open WebUI and Ollama together are several GB, loaded again
into the rehearsal store under `--base`), so check the free space first.

```bash
cd /path/to/haven   # the deployed checkout
IMAGES="ollama/ollama:0.40.17 ghcr.io/open-webui/open-webui:v0.13.4 caddy:2.11.9-alpine haven-status:3.12.16-zlib1"
# Read-only on the production daemon: shows the images exist under these tags.
docker image inspect --format '{{index .RepoTags 0}} {{.Id}}' $IMAGES
df -h /var/lib/haven-rehearsal /var/lib 2>/dev/null
( umask 077; docker save $IMAGES -o /root/rehearsal-real-images.tar )
sudo bash scripts/rehearsal-userns.sh preflight --i-am-the-owner --real-images-tar /root/rehearsal-real-images.tar
sudo bash scripts/rehearsal-userns.sh run --i-am-the-owner --real-images-tar /root/rehearsal-real-images.tar --report /root/rehearsal-real.md
sudo bash scripts/rehearsal-userns.sh teardown --i-am-the-owner   # only if a run was interrupted
sudo rm -f /root/rehearsal-real-images.tar
```

Two things to adjust on a deployed host. With TLS on, the rendered
`docker-compose.yml` pins the proxy as `haven-caddy:2.11.9-dns`, so save that
name instead of `caddy:2.11.9-alpine` or `IMG-caddy` is skipped. Images pulled
by digest have no tag: run `docker tag <repo>@<digest> <repo>:<tag>` first, and
remove the tag afterwards.

The `IMAGES` tags must equal the pins in `docker-compose.yml` (an offline test
checks this page against them; an `.env` override of `OLLAMA_IMAGE` or
`WEBUI_IMAGE` is not used by the harness). Paste the new rows with the rest of the
block under "Rehearsal results" on #535.

Use `--base DIR` to put the rehearsal data on a specific filesystem (the name must
contain `haven-rehearsal`). The fscrypt part of R12 needs a filesystem with the
`encrypt` feature, as the persona data directory uses; point `--base` at one if
the default `/var/lib/haven-rehearsal` is not.

Then paste the printed block (or `/root/rehearsal-r1-r12.md`) into ADR-0013 under
a new "Rehearsal results" heading, using the template below, and report back so
the follow-up stages can be unblocked. Review it first: it holds only fixed words,
counts, synthetic numeric IDs, the Docker and kernel versions and the harness
hash, and no host names, addresses of your network, paths or secrets.

### Rollback

Stop and remove the second daemon: `sudo bash scripts/rehearsal-userns.sh teardown --i-am-the-owner`.
Nothing else was changed. To remove the harness, revert the PR (ADR-0006).

## Results template for ADR-0013

````markdown
### Rehearsal results (stage 1, #535)

Run by the owner on <date>, from <full SHA of the deployed checkout>, harness
hash as printed below. Mechanism: second `dockerd` in its own network namespace
(see docs/haven/rehearsal-userns.md); the production daemon and chains were only
read.

<paste the harness block here: header lines, the R1 to R12 table and the
"Overall:" line, unchanged>

Owner notes: <any row that surprised you; whether production services were
disturbed (R1 says not); the filesystem used for --base; whether R11 peer
credentials were run>.

Decision: <all rows PASS: proceed to stage 2 | INCOMPLETE: which skips are
accepted or re-run | FAIL: stop and stay on option D, or rework>.
Stage 4 still needs its own separate approval.
````

## Not covered, and limits worth knowing

- The `IMG-` rows are the remap and ownership behavior of three images with the
  data directory ownership the harness chose; they are not the cutover and not a
  test of #543's tool.
- Everything above is the harness's own reading of the kernel and Docker on the
  host. The offline tests (`scripts/test-rehearsal-userns.sh`,
  `scripts/test-rehearsal-helpers.py`) use stubs and prove the harness's
  decisions, ordering, safety rules and teardown, not Docker, the kernel or
  Raspberry Pi behavior. Until the owner runs it on Jarvis, every R-criterion is
  unverified.
- The second daemon uses the `cgroupfs` driver with its own cgroup parent to keep
  clear of the production slice; production may use the `systemd` driver. A
  mismatch there is a rehearsal artifact, not a cutover finding.
- Docker 29.x with the containerd image store and `userns-remap` on the Pi 5
  16K-page kernel is one of the ADR's open questions; the report prints the
  Docker version and storage driver so the result is traceable.
- The synthetic persona is `sample-web`'s real Compose definition with only its
  image and command replaced by the synthetic busybox image, so the Compose
  hardening (`read_only`, `cap_drop`, `mem_limit`, `pids_limit`, the
  `create_host_path: false` mounts and the external persona network) is what is
  run.

## Stage 3 tooling: re-ownership, reversal and restore mapping (#533)

`scripts/persona-reown.py` is the production form of R9 and R10. It is
**dormant**: nothing installs, schedules or calls it, and merging changes no
host data. The owner uses it at the cutover (#534) or on a rehearsal tree, with
the stack stopped and the persona's fscrypt key loaded. Every command has a
dry run, which needs no root and changes nothing.

```
persona-reown.py apply ROOT... --base N --ledger FILE --dry-run   # then without --dry-run
persona-reown.py reverse --ledger FILE [--dry-run]                 # rollback
# Restore mapping, run on the restored tree (snapshots are never rewritten):
persona-reown.py apply ROOT --base N --ledger FILE                       # rootful-era snapshot into a remapped system
persona-reown.py apply ROOT --base N --ledger FILE --direction to-unmapped  # mapped-era snapshot onto an unmapped system
```

`ROOT` is each persona data child or volume directory (never the `0:0:700`
parent, which stays root). `N` is the daemon's subuid base. The tool refuses,
before any `chown`: a caller that is not root, a running container or an
unreadable daemon (`docker ps`), a root that is relative, symlinked or
overlapping, a ledger inside a root or already present, mount points,
setuid/setgid files, pipes and devices, files with a hard link outside the given
trees, and ids outside the expected range (already mapped). Symlinks and leftover
sockets in a tree are re-owned themselves; links are never followed. The ledger (`0600`, created exclusively) is written and synced
first. `reverse` refuses paths outside the ledger's roots, a replaced inode, or
an owner that is neither the recorded old nor new one, and finishes a part-applied
run. Offline tests: `scripts/test-persona-reown.py`. Not tested offline: real
`chown` on a mapped daemon and `backup/restore.sh`; the owner's rehearsal run
covers those.

### Root-written data directories (#543, ADR-0013 "What changes" items 1 and 5)

`persona-reown.py apply` never moves id 0. Images that run as container root
(Ollama, Open WebUI, Caddy, and Hermes when `HAVEN_UID` is unset) write
`0:0` data, which a remapped container root (host uid `<base>`) cannot write.
`apply-root` is the separate, explicit step. It is **dormant** like the rest of
the tool, and the same ledger, dry run, `reverse` and refusals apply.

```
persona-reown.py apply-root DIR/ollama_data DIR/webui_data DIR/caddy --data-dir DIR --base N --ledger FILE --dry-run
persona-reown.py apply-root DIR/... --data-dir DIR --base N --ledger NEWFILE --direction to-unmapped   # rollback
```

It also shifts any other id by N, so a directory with mixed owners looks the same
to the container as before. **Roll back with `--direction to-unmapped`, for `apply`
and `apply-root` alike, once any container has run.** `reverse` refuses as soon as
one file in the ledger was replaced, and it never knows files created later.
`to-unmapped` reads the tree as it is and leaves unmapped ids alone, so it also
finishes a part-applied run.

`DIR` is `HAVEN_DATA_DIR` (absolute, no symlink). The one list of directories it
accepts, each exactly `DIR/<name>` (kept in `ROOT_OWNED_DIRS` in the script, and
checked by `scripts/test-persona-reown.py` against the compose bind sources):

| Directory | Written by | Compose source |
| --- | --- | --- |
| `ollama_data` | Ollama (container root) | `docker-compose.yml` |
| `webui_data` | Open WebUI (container root) | `docker-compose.yml` |
| `caddy` | Caddy (container root) | `docker-compose.yml` |
| `hermes_data` | Hermes (root when `HAVEN_UID` is unset; otherwise refused, use `apply`) | `hermes/docker-compose.hermes.yml` |

Not in the list, by design: persona parents (`<p>_data`), the key store, the
archives directory and the ledger (all stay `0:0:700`), `status-verifier`,
`admin-agent` and `canvas_data` (owned by non-root ids, so plain `apply`). Pass
only the directories that exist on the host. The tool refuses any other path, a
nested directory, a symlink, a mount point and an already-mapped id, all before
any `chown`. Root-written directories not in compose (none known) need
the list and the test updated together.

## Stage 4 tool: the cutover itself (#534)

`scripts/userns-cutover.sh` runs the switch and the way back. It is owner-run
only: nothing installs, schedules or calls it, and #534 still needs its own
approval.

```
sudo bash /opt/haven/scripts/userns-cutover.sh check      # read-only, nothing stops
sudo bash /opt/haven/scripts/userns-cutover.sh switch     # check, ask, cut over
sudo bash /opt/haven/scripts/userns-cutover.sh rollback   # ask, go back
sudo bash /opt/haven/scripts/userns-cutover.sh finish     # after the reboot either one asks for
```

- `check` lists every blocker at once: the id range, free disk, a backup from the
  last 24 hours, the last restore test, and a dry run over every data directory,
  archived personas included.
- `switch` stops Haven, re-owns the data and turns the remap on. `rollback` is the
  inverse. Both then ask for a reboot: the other daemon does not know the first
  one's networks, so their bridges and firewall rules stay behind, and Canvas
  refuses to start on them ("existing Canvas firewall policy drift", seen on
  Jarvis on 2026-12-22).
- `finish`, after that reboot, runs the same `deploy-remote.sh` step as a deploy.
  It does not start `haven-deploy@.service`, which only accepts a commit with a
  live GitHub deploy run and stops after 45 minutes; the first start pulls and
  builds every image.
- `switch`, `rollback` and `finish` run in the transient unit `haven-cutover`, so a dropped
  SSH session does not stop them: `journalctl -fu haven-cutover`. They hold the
  deploy locks, so a merge in that window fails its deploy instead of mixing in.
- `rollback` works after a switch that stopped at any step and after containers
  have written new data. The old image store is kept.

Tests: `scripts/test-userns-cutover.sh`, with real files and owners and stub
Docker, systemd and deploy steps. Not covered: a real reboot, daemon restart and
image pulls. The switch ran on Jarvis on 2026-12-22; `rollback` never has.
