# Host network resilience and recovery

This runbook covers the Haven host's own network link: Wi-Fi or Ethernet,
the default route and Tailscale. It is for the operator of the host. It is
separate from application health. `/opt/haven/doctor.sh` checks Haven, not
the host's wireless association, and Haven's deploy and doctor paths never
change host network settings.

Tracked by #306. Canvas recovery after the same incident is #305, fixed by
PR #307; see
[Canvas recovery after a supervisor failure](../openhands/README.md#public-deployment-acceptance).

## Incident 2026-11-27 (host `jarvis`)

The host is a Raspberry Pi 5 running Debian 13. NetworkManager manages its
interfaces, and Netplan stores the connection profiles.

**Known facts**, as recorded in #305 and #306:

- At 14:48 EST `wlan0` lost association. It then failed to associate
  repeatedly, across several access-point BSSIDs.
- NetworkManager then reported that the profile had no secrets, although the
  credentials were still saved.
- Around 17:15 Tailscale had no usable underlying route. The host was still
  running and writing logs.
- At 14:49 the Canvas firewall check failed and its unit exited. Canvas was
  recovered separately (#305).
- The owner power-cycled the host to restore connectivity. After recovery,
  `/opt/haven/doctor.sh` reported 96 passed, 3 warnings and 0 failures.

**Not established:**

- What triggered the wireless failure, and how long the outage lasted in
  total. Wall-clock times across that boot are inconsistent, so compare
  durations with monotonic timestamps inside one boot.
- Why NetworkManager gave up. One hypothesis is an access-point or mesh event,
  such as a channel change, a roaming or rekey problem, or a node restart.
  Another is that the failed attempts used up NetworkManager's autoconnect
  retries, or that the no-secrets state blocked autoconnect until someone
  activated the profile by hand. Neither has been confirmed.

## Existing host reliability controls

The owner applied or confirmed these on the host on 2026-11-27. Haven does not
install, manage or verify them.

| Control | State reported | What it covers |
| --- | --- | --- |
| Wi-Fi profile autoconnect | `autoconnect yes`, `autoconnect-retries 0` (retry forever), persisted in the Netplan YAML | NetworkManager keeps retrying after failed attempts. Unattended reconnection after a real outage is **untested**, and the retry count may not clear a no-secrets block. |
| Wi-Fi power saving | Off | Removes one source of dropped associations |
| Hardware watchdog | 60 seconds | Reboots a hung system. It does not act on network loss, because the host keeps running. |
| Persistent journal | Present | Logs from the previous boot survive a power cycle |

The command the owner ran, with the profile name replaced by a placeholder:

```bash
sudo nmcli connection modify <wifi-connection> \
  connection.autoconnect yes connection.autoconnect-retries 0
```

### Prefer wired Ethernet, keep Wi-Fi as fallback

Where a cable run is practical, connect Ethernet and keep the Wi-Fi profile
as fallback. NetworkManager gives wired connections a lower default route
metric than Wi-Fi (100 against 600), so traffic uses Ethernet whenever it is
up and moves to Wi-Fi when it is not. Tailscale follows the default route.
Ethernet also gives you an alternate path for the
[reconnection test](#verify-native-reconnection-controlled-optional).

Changing the host's cabling or profiles is an owner operation on live
infrastructure. Nothing in Haven does it.

## Check the link (read-only)

Run these locally or over SSH. None of them changes state. Some print your
network name, access-point addresses or tailnet addresses. Redact those
before you paste the output anywhere.

Do **not** run `nmcli --show-secrets`, `netplan get`, or `cat` on files in
`/etc/netplan/` or `/etc/NetworkManager/system-connections/` to share their
output. They contain the Wi-Fi passphrase.

**Device and association**

```bash
nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device status
nmcli -t -f NAME,TYPE,DEVICE,AUTOCONNECT connection show
iw dev wlan0 link              # "Not connected." means no association
iw dev wlan0 get power_save    # expect: Power save: off
```

**Profile persistence**

Use the profile name from `connection show` for `<wifi-connection>`:

```bash
nmcli -g connection.autoconnect,connection.autoconnect-retries \
  connection show <wifi-connection>
# expect: yes:0

# The setting must also be in the Netplan YAML, or it is lost on the next
# netplan apply or reboot. This prints only the matching keys, not the file.
sudo grep -rhoE 'connection\.autoconnect[a-z-]*: *"?[^"[:space:]]*"?' /etc/netplan/
```

The exact key layout in the YAML depends on the Netplan version. If the grep
prints nothing, compare with `nmcli`: a value that `nmcli` shows but the YAML
lacks will not survive.

**Routing**

```bash
ip route show default
ip -6 route show default
ping -c 3 "$(ip route show default | awk '/default/ {print $3; exit}')"
```

No default route, or no reply from the gateway, means the problem is below
Tailscale.

**Tailscale**

```bash
tailscale status --self=true --peers=false
tailscale status --json | jq .Health
tailscale netcheck
```

For DNS on this host, read
[who owns `/etc/resolv.conf`](TROUBLESHOOTING.md#who-owns-etcresolvconf-on-the-pi-tailscaled-in-direct-file-mode)
before you change anything.

**Previous boot**

After a power cycle the evidence is in the previous boot's journal. Use
monotonic timestamps:

```bash
journalctl --list-boots | tail -3
journalctl -b -1 -u NetworkManager -o short-monotonic | grep -iE 'wlan0|state change|no-secrets|autoconnect'
journalctl -b -1 -u wpa_supplicant -o short-monotonic | tail -50
journalctl -b -1 -k -o short-monotonic | grep -iE 'brcmfmac|wlan0'
journalctl -b -1 -u tailscaled -o short-monotonic | tail -50
```

The journal can record the network name and access-point addresses. Share a
summary or redacted lines, not raw logs.

**Host controls**

```bash
systemctl show -p RuntimeWatchdogUSec   # expect 1min
ls -d /var/log/journal                  # present means a persistent journal
```

**Haven**

```bash
sudo /opt/haven/doctor.sh
```

Doctor is diagnostics, not security assurance. Its existing unrelated warnings
are outside this runbook.

## Recover

Work from the least disruptive step upward. If you are on SSH over the link
you are repairing, the session can drop. Use the local console, or SSH over
Ethernet, for anything that may interrupt the link.

1. **Confirm the host is alive.** Use the local console or a wired session.
   Run the read-only checks above to see whether the fault is association,
   routing or Tailscale.
2. **Activate the profile by hand.**

   ```bash
   sudo nmcli connection up <wifi-connection>
   ```

   A manual activation also clears an autoconnect block.
3. **If it still asks for secrets**, re-enter the passphrase at the local
   console with an interactive prompt. That keeps it out of the shell history
   and the process list:

   ```bash
   sudo nmcli --ask connection up <wifi-connection>
   ```

   Do not put the passphrase on the command line.
4. **If Tailscale stays down** after the link and default route are back:

   ```bash
   sudo systemctl restart tailscaled
   tailscale status --self=true --peers=false
   ```

5. **Power-cycle the host only as a last resort.** Save the previous boot's
   journal findings first, if you can reach the console.
6. **After recovery**, run `sudo /opt/haven/doctor.sh`. If Canvas is not
   healthy, follow
   [Canvas recovery](../openhands/README.md#public-deployment-acceptance)
   rather than starting its container directly.

## Verify native reconnection (controlled, optional)

Whether the host reconnects unattended after a real outage is untested. Test
it only with the owner's approval, in a maintenance window. It is not
required for normal operation.

- Keep a path that does not depend on Wi-Fi: the local console, or SSH over
  Ethernet.
- Expect Haven services that need the network to fail and recover during the
  window. systemd retries Canvas every 30 seconds through its full
  startup gate (#305). Do not
  merge or deploy during the test.
- Simulate the outage on the access-point side, for example by taking the
  nearest mesh node or the network offline for a few minutes. This matches
  the incident better than a host-side disconnect. `nmcli device disconnect`
  in particular blocks autoconnect, so it tests nothing.

On the host, watch NetworkManager while the outage runs and after it ends:

```bash
journalctl -fu NetworkManager -o short-monotonic
```

Pass: `wlan0` returns to `connected`, the default route returns, and
`tailscale status` is healthy, all with no manual command. Record the
monotonic time from link loss to reconnection. If the host does not reconnect,
recover by the steps above and record which state it stopped in.

## If it happens again

- **Look at the access point or mesh** when association fails across several
  BSSIDs, or the journal shows deauthentication or authentication timeouts.
  Check its logs around the same time for channel or DFS changes, node
  restarts, band steering or roaming decisions.
- **Look at the driver** when the kernel log shows `brcmfmac` errors or
  firmware crashes, or the interface disappears.
- **Look at NetworkManager** when the access point looks healthy but the
  profile stays disconnected or reports no secrets.

Do not downgrade the network's security globally, for example by turning off
WPA3 or protected management frames for every client, to work around a
single host. Any compatibility change is a separate owner decision.

## Boundaries

Host connectivity is managed on the host, outside Haven's application and
security boundaries. This runbook adds no recovery timers, automatic reboots,
monitoring services or firewall exceptions, and Haven's deploy and doctor
paths do not change host network settings. Any of those would need its own
justification and owner approval.
