#!/usr/bin/env python3
"""Lightweight, read-only hardware and network checks for a Linux rack server."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit


MIB = 1024 ** 2
GIB = 1024 ** 3
CPU_CHIPS = {"coretemp", "k10temp", "zenpower", "peci_cputemp", "cpu_thermal"}


def read(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def integer(path):
    try:
        return int(read(path))
    except ValueError:
        return None


def command(*args, timeout=5):
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env={**os.environ, "LC_ALL": "C"},
        )
        return result.returncode, result.stdout, result.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, "", str(exc)


class Report:
    def __init__(self, log):
        self.log = log
        self.counts = dict.fromkeys(("PASS", "WARN", "FAIL", "SKIP", "INFO"), 0)

    def write(self, line):
        print(line, file=self.log, flush=True)
        print(line, flush=True)

    def add(self, level, name, detail):
        self.counts[level] += 1
        single_line = " ".join(f"{name} - {detail}".split())
        clean_line = "".join(char if char.isprintable() else "?" for char in single_line)
        self.write(f"[{level}] {clean_line}")

    def finish(self):
        status = next((level for level in ("FAIL", "WARN", "SKIP") if self.counts[level]), "PASS")
        result = "INCOMPLETE" if status == "SKIP" else status
        counts = "  ".join(f"{key}={value}" for key, value in self.counts.items())
        self.write(f"Overall: {result}  {counts}")
        return {"PASS": 0, "WARN": 1, "FAIL": 2, "SKIP": 3}[status]


def motherboard(report):
    dmi = Path("/sys/class/dmi/id")
    board = " ".join(filter(None, (read(dmi / "board_vendor"), read(dmi / "board_name"))))
    bios = read(dmi / "bios_version")
    if board:
        report.add("INFO", "Motherboard inventory", f"{board}. BIOS {bios or 'unavailable'}.")
    else:
        report.add("INFO", "Motherboard inventory", "DMI board identification is unavailable.")

    if not shutil.which("ipmitool"):
        report.add("SKIP", "BMC chassis status", "ipmitool is unavailable.")
        return
    code, output, error = command("ipmitool", "-I", "open", "chassis", "status")
    if code:
        report.add("SKIP", "BMC chassis status", error or f"ipmitool exited with code {code}.")
        return
    fields = dict(tuple(part.strip() for part in line.split(":", 1))
                  for line in output.splitlines() if ":" in line)
    fault_names = ("Power Overload", "Main Power Fault", "Power Control Fault",
                   "Drive Fault", "Cooling/Fan Fault")
    faults = [name for name in fault_names if fields.get(name) == "true"]
    seen = [name for name in fault_names if fields.get(name) in ("true", "false")]
    if fields.get("System Power") == "off":
        faults.append("BMC reports system power off")
    if faults:
        report.add("FAIL", "BMC chassis status", ", ".join(faults))
    elif seen:
        report.add("PASS", "BMC chassis status", f"No active faults among {len(seen)} reported flags.")
    else:
        report.add("SKIP", "BMC chassis status", "No recognized fault flags returned.")
    if seen and len(seen) < len(fault_names):
        report.add("SKIP", "BMC chassis coverage", "Some expected fault flags were unavailable.")


def cpu(report):
    start = time.monotonic()
    digest = hashlib.sha256(bytes(MIB)).hexdigest()
    elapsed = (time.monotonic() - start) * 1000
    expected = "30e14955ebf1352266dc2ff8067e68104607e750abb9d3b36582b8af909fcb58"
    if digest != expected:
        report.add("FAIL", "CPU smoke check", "The known-answer SHA-256 calculation did not match.")
        return
    online = read("/sys/devices/system/cpu/online") or "unavailable"
    count = len(os.sched_getaffinity(0))
    load = os.getloadavg()[0]
    report.add("PASS", "CPU smoke check",
               f"1 MiB hash verified in {elapsed:.1f} ms. "
               f"Allowed logical CPUs {count}, online CPU list {online}, 1-minute load {load:.2f}.")


def memory(report):
    fields = {}
    for line in read("/proc/meminfo").splitlines():
        key, _, value = line.partition(":")
        if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
            parts = value.split()
            if parts and parts[0].isdigit():
                fields[key] = int(parts[0])
    total = fields.get("MemTotal", 0)
    available = fields.get("MemAvailable")
    if total and available is not None:
        used_swap = max(0, fields.get("SwapTotal", 0) - fields.get("SwapFree", 0))
        percent = available / total * 100
        report.add("WARN" if percent < 5 else "PASS", "RAM availability",
                   f"{available / MIB:.2f} GiB available of {total / MIB:.2f} GiB "
                   f"({percent:.1f}%). Swap used {used_swap / MIB:.2f} GiB.")
    else:
        report.add("SKIP", "RAM availability", "MemTotal or MemAvailable is unavailable.")
    if available is None or available < 128 * 1024:
        report.add("SKIP", "RAM pattern check", "Less than 128 MiB of verified available RAM.")
    else:
        try:
            block = bytearray(8 * MIB)
            for value in (0xA5, 0x5A):
                block[:] = bytes((value,)) * len(block)
                if block.count(value) != len(block):
                    report.add("FAIL", "RAM pattern check", f"Pattern 0x{value:02X} did not match.")
                    break
            else:
                report.add("PASS", "RAM pattern check", "Two patterns verified in an 8 MiB buffer.")
        except MemoryError:
            report.add("WARN", "RAM pattern check", "Could not allocate the test buffer.")

    controllers = sorted(Path("/sys/devices/system/edac/mc").glob("mc[0-9]*"))
    readings = [(name.name, integer(name / "ce_count"), integer(name / "ue_count"))
                for name in controllers]
    if not readings:
        report.add("SKIP", "ECC memory counters", "No Linux EDAC memory controllers exposed.")
        return
    for name, corrected, uncorrected in readings:
        if uncorrected:
            level = "FAIL"
        elif corrected:
            level = "WARN"
        elif corrected is None or uncorrected is None:
            level = "SKIP"
        else:
            level = "PASS"
        report.add(level, f"ECC memory {name}", f"Corrected {corrected if corrected is not None else 'unavailable'}, "
                   f"uncorrected {uncorrected if uncorrected is not None else 'unavailable'}.")


def filesystems(report, mounts):
    mount_entries = set()
    for line in read("/proc/self/mountinfo").splitlines():
        fields = line.split()
        if len(fields) > 4:
            mount_entries.add(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4]))
    for mount in mounts:
        name = f"Filesystem {mount}"
        if not mount_entries:
            report.add("SKIP", name, "Linux mount table is unavailable.")
            continue
        if os.path.realpath(mount) not in mount_entries:
            report.add("FAIL", name, "Expected mount is missing.")
            continue
        try:
            usage = os.statvfs(mount)
        except OSError as exc:
            report.add("FAIL", name, exc)
            continue
        percent = usage.f_bavail / usage.f_blocks * 100 if usage.f_blocks else 0
        free = usage.f_bavail * usage.f_frsize / GIB
        low_inodes = usage.f_files > 0 and usage.f_favail / usage.f_files < 0.1
        level = "PASS"
        if usage.f_bavail == 0 or (usage.f_files > 0 and usage.f_favail == 0):
            level = "FAIL"
        elif percent < 10 or low_inodes:
            level = "WARN"
        inode_text = f", {usage.f_favail} free inodes" if usage.f_files else ""
        mode = "read-only" if usage.f_flag & os.ST_RDONLY else "read-write"
        report.add(level, name, f"{free:.2f} GiB available ({percent:.1f}%){inode_text}. Mounted {mode}.")


def smart_status(entry):
    # ATA standby returns the deliberately distinct status 99.
    path, transport = entry
    options = ["-n", "standby,99"] if transport in {"ata", "sata"} else []
    code, output, error = command("smartctl", "-a", "-j", *options, path, timeout=8)
    name = f"SMART {path}"
    if code == 99 and options:
        return "SKIP", name, "Drive is in standby."
    if code < 0:
        return "SKIP", name, error
    try:
        data = json.loads(output)
    except ValueError:
        return "SKIP", name, error or f"SMART data unavailable, exit code {code}."
    healthy = data.get("smart_status", {}).get("passed")
    nvme = data.get("nvme_smart_health_information_log", {})
    if healthy is False or code & 0x18 or nvme.get("critical_warning"):
        return "FAIL", name, f"SMART health failure or critical warning, exit code {code}."
    if code & 0x03 or healthy is not True:
        messages = [item.get("string", "") for item in data.get("smartctl", {}).get("messages", [])]
        return "SKIP", name, " ".join(filter(None, messages)) or f"SMART health unavailable, exit code {code}."
    attributes = data.get("ata_smart_attributes", {}).get("table", [])
    flagged = [f"{item.get('name', 'SMART attribute')}={item['raw']['value']}"
               for item in attributes if item.get("id") in (5, 197, 198)
               and item.get("raw", {}).get("value")]
    if nvme.get("media_errors"):
        flagged.append(f"NVMe media errors={nvme['media_errors']}")
    if code & 0x04:
        flagged.append("Some SMART commands did not complete")
    if code & 0xE0:
        flagged.append(f"SMART history flags, exit code {code}")
    temperature = data.get("temperature", {}).get("current")
    detail = ", ".join(flagged) if flagged else "Health status passed."
    if temperature is not None:
        detail += f" Temperature {temperature} °C."
    return ("WARN" if flagged else "PASS"), name, detail


def disks(report):
    for path in sorted(Path("/sys/block").glob("md*/md/degraded")):
        degraded = integer(path)
        level = "SKIP" if degraded is None else "FAIL" if degraded else "PASS"
        detail = ("Degraded member count is unavailable." if degraded is None
                  else f"Degraded members {degraded}.")
        report.add(level, f"Linux RAID {path.parents[1].name}", detail)
    if not shutil.which("lsblk") or not shutil.which("smartctl"):
        report.add("SKIP", "Disk SMART", "Both lsblk and smartctl are required.")
        return
    code, output, error = command("lsblk", "--nodeps", "--json", "--output", "PATH,TYPE,TRAN")
    if code:
        report.add("SKIP", "Disk SMART", error or "lsblk failed.")
        return
    try:
        devices = json.loads(output)["blockdevices"]
    except (ValueError, KeyError):
        report.add("SKIP", "Disk SMART", "Block-device inventory could not be read.")
        return
    drives = [(item["path"], item.get("tran")) for item in devices
              if item.get("type") == "disk" and item.get("path")]
    if not drives:
        report.add("SKIP", "Disk SMART", "No OS-visible whole disks found.")
        return
    with ThreadPoolExecutor(max_workers=4) as pool:
        for result in pool.map(smart_status, drives):
            report.add(*result)


def temperatures(report):
    count = 0
    for path in sorted(Path("/sys/class/hwmon").glob("hwmon*/temp[0-9]*_input")):
        sensor = path.name.removesuffix("_input")
        chip = read(path.parent / "name") or path.parent.name
        label = read(path.with_name(f"{sensor}_label")) or sensor
        raw = integer(path)
        fault = integer(path.with_name(f"{sensor}_fault"))
        name = f"Temperature {chip}/{path.parent.name}/{label}"
        if fault:
            report.add("WARN", name, "Sensor reports a measurement fault.")
            count += 1
            continue
        if raw is None or not -40000 <= raw <= 150000:
            continue
        count += 1
        maximum = integer(path.with_name(f"{sensor}_max"))
        critical = integer(path.with_name(f"{sensor}_crit"))
        maximum = maximum if maximum and 0 < maximum <= 150000 else None
        critical = critical if critical and 0 < critical <= 150000 else None
        if chip in CPU_CHIPS:
            critical = critical or 90000
            maximum = maximum or min(80000, critical - 5000)
        critical_alarm = any(integer(path.with_name(f"{sensor}_{key}_alarm"))
                             for key in ("crit", "emergency"))
        max_alarm = integer(path.with_name(f"{sensor}_max_alarm"))
        if critical_alarm or (critical is not None and raw >= critical):
            level = "FAIL"
        elif max_alarm or (maximum is not None and raw >= maximum):
            level = "WARN"
        else:
            level = "PASS" if maximum or critical else "INFO"
        limits = [f"{label} {value / 1000:.1f} °C"
                  for label, value in (("warn", maximum), ("critical", critical)) if value is not None]
        report.add(level, name, f"{raw / 1000:.1f} °C. " + (", ".join(limits) or "No reported upper thresholds."))
    if count:
        return
    for path in sorted(Path("/sys/class/thermal").glob("thermal_zone*/temp")):
        raw = integer(path)
        if raw is None or not -40000 <= raw <= 150000:
            continue
        count += 1
        chip = read(path.parent / "type") or path.parent.name
        critical_points = [integer(kind.with_name(kind.name.replace("_type", "_temp")))
                           for kind in path.parent.glob("trip_point_*_type") if read(kind) == "critical"]
        critical = min((value for value in critical_points if value and 0 < value <= 150000), default=None)
        level = "FAIL" if critical and raw >= critical else "PASS" if critical else "INFO"
        limit = f"Critical {critical / 1000:.1f} °C." if critical else "No reported critical threshold."
        report.add(level, f"Temperature {chip}", f"{raw / 1000:.1f} °C. {limit}")
    if not count:
        report.add("SKIP", "Temperature sensors", "No readable hwmon or thermal-zone sensors.")


def network_links(report, interfaces):
    base = Path("/sys/class/net")
    links = [base / name for name in interfaces or []]
    if not interfaces and base.is_dir():
        links = [path for path in sorted(base.iterdir()) if (path / "device").exists()]
    if not links:
        report.add("SKIP", "Network link", "No physical NICs detected. Use --interface for a bond or VLAN.")
        return
    any_up = False
    for link in links:
        name = f"Network link {link.name}"
        state = read(link / "operstate")
        carrier = integer(link / "carrier")
        if not state:
            report.add("FAIL" if interfaces else "SKIP", name, "Interface unavailable.")
        elif carrier == 1 or (carrier is None and state == "up"):
            speed = integer(link / "speed")
            rate = f"{speed} Mb/s negotiated." if speed and speed > 0 else "Negotiated speed unavailable."
            report.add("PASS", name, f"Up. {rate}")
            any_up = True
        else:
            report.add("FAIL" if interfaces else "INFO", name, f"No active link. Operational state {state}.")
    if not interfaces and not any_up:
        report.add("WARN", "Network link", "No active physical link detected.")


def https_probe(url, sample=0):
    def deadline(_signum, _frame):
        raise TimeoutError("HTTPS probe exceeded the 8-second deadline.")

    target = urlsplit(url)
    route = target.path or "/"
    if target.query:
        route += "?" + target.query
    headers = {"User-Agent": "rack-health/1"}
    if sample:
        headers.update({"Range": f"bytes=0-{sample - 1}", "Accept-Encoding": "identity"})
    client = http.client.HTTPSConnection(target.hostname, target.port, timeout=5)
    previous = signal.signal(signal.SIGALRM, deadline)
    signal.setitimer(signal.ITIMER_REAL, 8)
    try:
        start = time.monotonic()
        client.request("GET" if sample else "HEAD", route, headers=headers)
        with client.getresponse() as response:
            header_time = time.monotonic() - start
            if not sample:
                return response.status, header_time
            if response.status not in (200, 206):
                raise ValueError(f"Expected HTTP 200 or 206, received {response.status}.")
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise ValueError("Download endpoint returned compressed content.")
            if response.status == 206:
                content_range = response.getheader("Content-Range", "")
                if not re.fullmatch(rf"bytes 0-{sample - 1}/(?:[0-9]+|\*)", content_range):
                    raise ValueError("Download endpoint returned a different byte range.")
            received = 0
            start = time.monotonic()
            while received < sample:
                chunk = response.read1(min(65536, sample - received))
                if not chunk:
                    raise ValueError(f"Download ended after {received} of {sample} requested bytes.")
                received += len(chunk)
            return received * 8 / max(time.monotonic() - start, 0.000001) / 1_000_000
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        client.close()


def network_probes(report, args):
    if not (args.internet_url or args.speed_url):
        report.add("INFO", "Internet probes", "Use --internet-url or --speed-url to enable outbound checks.")
        return
    if args.internet_url:
        try:
            code, elapsed = https_probe(args.internet_url)
            report.add("PASS" if 200 <= code < 400 else "WARN", "Internet HTTPS",
                       f"{urlsplit(args.internet_url).hostname} returned HTTP {code} in {elapsed * 1000:.0f} ms.")
        except (OSError, ValueError, http.client.HTTPException) as exc:
            report.add("FAIL", "Internet HTTPS", exc)
    if not args.speed_url:
        report.add("INFO", "Internet download speed", "Use --speed-url to enable the capped sample.")
        return
    try:
        rate = https_probe(args.speed_url, args.speed_mib * MIB)
        level = "WARN" if args.min_download_mbps is not None and rate < args.min_download_mbps else "PASS"
        threshold = f" Minimum {args.min_download_mbps:g} Mb/s." if args.min_download_mbps is not None else ""
        report.add(level, "Internet download speed",
                   f"{rate:.1f} Mb/s from {urlsplit(args.speed_url).hostname}. "
                   f"Sample size {args.speed_mib} MiB.{threshold}")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        report.add("FAIL", "Internet download speed", exc)


def https_url(value):
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or port == 0:
        raise argparse.ArgumentTypeError("Use an HTTPS URL without embedded credentials.")
    try:
        value.encode("ascii")
    except UnicodeEncodeError as exc:
        raise argparse.ArgumentTypeError("Use an ASCII URL with percent-encoded paths.") from exc
    if any(ord(char) < 33 or ord(char) == 127 for char in value):
        raise argparse.ArgumentTypeError("The URL contains invalid whitespace.")
    return value


def interface_name(value):
    if value in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", value):
        raise argparse.ArgumentTypeError("Use a Linux interface name such as eno1 or bond0.")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log-dir", type=Path, default=Path("rack-health-logs"),
                        help="directory for timestamped logs (default: ./rack-health-logs)")
    parser.add_argument("--mount", action="append",
                        help="additional expected mounted filesystem (repeatable, / is always checked)")
    parser.add_argument("--interface", action="append", type=interface_name,
                        help="required network interface (repeatable, otherwise physical NICs are discovered)")
    parser.add_argument("--internet-url", type=https_url,
                        help="enable the HTTPS connectivity check against this endpoint")
    parser.add_argument("--offline", action="store_true", help="disable outbound probes")
    parser.add_argument("--speed-url", type=https_url, help="HTTPS URL of a static file for download sampling")
    parser.add_argument("--speed-mib", type=int, choices=range(1, 9), default=2,
                        help="sample size in MiB (1 to 8, default: 2)")
    parser.add_argument("--min-download-mbps", type=float,
                        help="warn when the configured download sample falls below this rate")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("This check requires Linux. Run it directly on the rack server.")
    if args.offline and (args.internet_url or args.speed_url):
        parser.error("--offline cannot be combined with --internet-url or --speed-url.")
    if args.min_download_mbps is not None and (
        not args.speed_url or not math.isfinite(args.min_download_mbps) or args.min_download_mbps <= 0
    ):
        parser.error("--min-download-mbps requires --speed-url and a positive, finite rate.")
    if any(not os.path.isabs(mount) for mount in args.mount or []):
        parser.error("--mount requires an absolute path.")

    start = datetime.now(timezone.utc)
    host = socket.gethostname()
    file_host = re.sub(r"[^A-Za-z0-9_.-]", "_", host) or "server"
    path = args.log_dir / f"{file_host}-{start:%Y%m%dT%H%M%S%fZ}-{os.getpid()}.log"
    try:
        args.log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        print(f"Could not create the health log: {exc}", file=sys.stderr)
        return 2
    with os.fdopen(descriptor, "w", encoding="utf-8") as log:
        report = Report(log)
        report.write(f"Rack server health check | {start.isoformat(timespec='seconds')} | {host}")
        report.write(f"Log: {path.resolve()}")
        motherboard(report)
        cpu(report)
        memory(report)
        filesystems(report, dict.fromkeys(["/", *(args.mount or [])]))
        disks(report)
        temperatures(report)
        network_links(report, args.interface)
        network_probes(report, args)
        return report.finish()


if __name__ == "__main__":
    sys.exit(main())
