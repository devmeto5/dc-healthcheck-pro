# Rack server health check

Run this on the physical Linux server with Python 3.9 or later. The script prints an English report and saves a timestamped copy under `rack-health-logs` in the working directory. No Python packages are required. Install `smartmontools` for disk SMART data and `ipmitool` for local BMC status. Disk discovery also uses `lsblk` from `util-linux`.

```bash
python3 rack_health.py
```

Use an account with access to the disk devices and local IPMI. If you need `sudo`, run a trusted copy and choose a directory writable only by the account running the script. Log files are created with owner-only permissions. Logs contain hostnames and hardware details. Copy them to your workstation over SSH using an account that can read them.

```bash
scp 'operator@rack-server:/path/to/rack-health-logs/*.log' .
```

## Checks

| Area | What the report checks |
| --- | --- |
| Motherboard and chassis | DMI board and BIOS identification plus local BMC fault flags for power, drives and cooling. |
| CPU | A known-answer SHA-256 calculation over 1 MiB, visible logical CPU count and one-minute load. |
| RAM | Available RAM, swap use, two byte patterns in an 8 MiB buffer and Linux EDAC corrected and uncorrected ECC counters when exposed. |
| Disks and storage | SMART health and error indicators on OS-visible whole disks, degraded Linux software RAID members, and space and inodes on `/` and any additional mounts. |
| Temperature | Linux hwmon readings and alarms, with thermal zones as a fallback. Reported sensor limits are used when available. Recognized CPU hwmon sensors use 80 °C warning and 90 °C critical fallbacks where limits are missing. |
| Network and internet | NIC carrier and negotiated link rate, HTTPS response status and time to response headers, plus optional sampled HTTPS download throughput. |

The script does not write test data to disks, launch SMART self-tests, reboot the server, or run a stress test. The CPU and RAM samples exercise a small amount of computation and memory. Physical drive health behind some hardware RAID controllers, vendor-specific BMC sensors and ECC counters not exposed by Linux require separate vendor diagnostics. Unavailable data is marked `SKIP` where it prevents a check. Temperature readings without usable limits are reported as `INFO`.

## Site settings

```bash
python3 rack_health.py \
  --log-dir "$PWD/rack-health-logs" \
  --mount /srv/data \
  --interface bond0 \
  --internet-url https://example.com/ \
  --speed-url https://files.example.net/network-test.bin \
  --speed-mib 2 \
  --min-download-mbps 20
```

Replace the mount, interface, file URL and minimum rate with values for your server. Repeat `--mount` or `--interface` as needed. Specify mounted local volumes you expect to be present. An explicitly named NIC must have a link. With automatic discovery, disconnected extra ports are informational as long as at least one physical port is up.

Outbound requests are opt-in. Set `--internet-url` to send a single HTTPS HEAD request to the specified endpoint. The default run and `--offline` check local hardware and links. HTTPS requests use direct connections and certificate validation, with an eight-second timer per probe.

The optional download test reads 2 MiB by default, configurable from 1 to 8 MiB. Use a static HTTPS file at least that large on an endpoint you control or have permission to test. The rate measures the sample body over that path and excludes connection setup. The NIC link rate is reported separately. A small sample gives a rough estimate and can vary with the endpoint, caching and network conditions.

## Exit codes for automation

| Code | Outcome |
| --- | --- |
| `0` | All enabled checks with a health verdict passed. |
| `1` | At least one warning and no failure. |
| `2` | At least one failure, or the log could not be created. Invalid command-line arguments also use this code. |
| `3` | At least one check was skipped, with no warnings or failures. |

A failure takes precedence over a warning or skip. The log summary reports counts for every status.

For a daily run at 03:15 in the server's time zone, add a line to the crontab of an account with hardware access. Replace the example paths with your installation paths.

```cron
15 3 * * * /usr/bin/python3 /opt/rack-health/rack_health.py --log-dir /var/log/rack-health
```
