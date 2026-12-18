#!/usr/bin/env python3
"""Linux system health check.

Collects basic host, CPU, memory, uptime and disk metrics using only the
Python standard library, compares them to configurable thresholds and reports
the result as colorful human-readable text or JSON.

Exit codes (Nagios-style, handy for cron and monitoring):
    0 - OK
    1 - WARNING
    2 - CRITICAL
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import platform
import shutil
import socket
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

__version__ = "1.1.0"

LOG = logging.getLogger("health_check")

OK, WARNING, CRITICAL = 0, 1, 2
STATUS_LABELS = {OK: "OK", WARNING: "WARNING", CRITICAL: "CRITICAL"}
GIB = 1024**3


# --------------------------------------------------------------------------- #
# Terminal Colors & Styling (Zero external dependencies)
# --------------------------------------------------------------------------- #


class Style:
    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled

    def _code(self, code: str) -> str:
        return code if self.enabled else ""

    @property
    def reset(self) -> str:
        return self._code("\033[0m")

    @property
    def bold(self) -> str:
        return self._code("\033[1m")

    @property
    def dim(self) -> str:
        return self._code("\033[2m")

    @property
    def cyan(self) -> str:
        return self._code("\033[96m")

    @property
    def blue(self) -> str:
        return self._code("\033[94m")

    @property
    def green(self) -> str:
        return self._code("\033[92m")

    @property
    def yellow(self) -> str:
        return self._code("\033[93m")

    @property
    def red(self) -> str:
        return self._code("\033[91m")

    @property
    def white(self) -> str:
        return self._code("\033[97m")

    def status_color(self, status: str) -> str:
        if status == "CRITICAL":
            return self.red
        if status == "WARNING":
            return self.yellow
        return self.green

    def badge(self, status: str) -> str:
        color = self.status_color(status)
        icon = {"OK": "✔", "WARNING": "⚠", "CRITICAL": "✖"}.get(status, "•")
        return f"{self.bold}{color}[{icon} {status}]{self.reset}"

    def progress_bar(self, percent: float, status: str, width: int = 18) -> str:
        clamped = max(0.0, min(100.0, percent))
        filled = int(round(width * clamped / 100))
        empty = width - filled
        color = self.status_color(status)
        bar = f"{color}{'█' * filled}{self.dim}{'░' * empty}{self.reset}"
        return f"[{bar}]"


# --------------------------------------------------------------------------- #
# Data models
# --------------------------------------------------------------------------- #


@dataclass
class DiskInfo:
    mount: str
    total_gb: float
    used_gb: float
    free_gb: float
    used_percent: float
    status: str = "OK"


@dataclass
class MemoryInfo:
    total_gb: float
    available_gb: float
    used_percent: float
    status: str = "OK"


@dataclass
class HealthReport:
    timestamp: str
    hostname: str
    fqdn: str
    os_name: str
    kernel: str
    architecture: str
    python_version: str
    uptime: str
    cpu_count: int
    load_avg: tuple[float, float, float]
    load_percent: float
    load_status: str
    memory: MemoryInfo | None
    disks: list[DiskInfo] = field(default_factory=list)
    overall_status: str = "OK"


# --------------------------------------------------------------------------- #
# Collectors
# --------------------------------------------------------------------------- #


def get_os_name() -> str:
    """Return the distribution's pretty name from /etc/os-release."""
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError as exc:
        LOG.debug("Could not read /etc/os-release: %s", exc)
    return f"{platform.system()} {platform.release()}"


def get_uptime() -> str:
    """Return system uptime as a human-readable string."""
    try:
        seconds = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError) as exc:
        LOG.debug("Could not read /proc/uptime: %s", exc)
        return "unknown"
    delta = timedelta(seconds=int(seconds))
    hours, rem = divmod(delta.seconds, 3600)
    return f"{delta.days}d {hours}h {rem // 60}m"


def get_memory(warn: float, crit: float) -> MemoryInfo | None:
    """Parse /proc/meminfo and return memory usage."""
    try:
        meminfo = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            meminfo[key] = int(value.split()[0]) * 1024  # kB -> bytes
        total = meminfo["MemTotal"]
        available = meminfo["MemAvailable"]
    except (OSError, KeyError, ValueError) as exc:
        LOG.warning("Memory information unavailable: %s", exc)
        return None

    used_pct = (total - available) / total * 100
    return MemoryInfo(
        total_gb=round(total / GIB, 2),
        available_gb=round(available / GIB, 2),
        used_percent=round(used_pct, 1),
        status=STATUS_LABELS[classify(used_pct, warn, crit)],
    )


def get_disks(paths: list[str], warn: float, crit: float) -> list[DiskInfo]:
    """Return usage information for each requested mount point."""
    disks = []
    for path in paths:
        try:
            total, used, free = shutil.disk_usage(path)
        except OSError as exc:
            LOG.warning("Cannot read disk usage for %s: %s", path, exc)
            continue
        used_pct = used / total * 100 if total else 0.0
        disks.append(
            DiskInfo(
                mount=path,
                total_gb=round(total / GIB, 2),
                used_gb=round(used / GIB, 2),
                free_gb=round(free / GIB, 2),
                used_percent=round(used_pct, 1),
                status=STATUS_LABELS[classify(used_pct, warn, crit)],
            )
        )
    return disks


def classify(value: float, warn: float, crit: float) -> int:
    """Map a metric to OK / WARNING / CRITICAL."""
    if value >= crit:
        return CRITICAL
    if value >= warn:
        return WARNING
    return OK


# --------------------------------------------------------------------------- #
# Report building and rendering
# --------------------------------------------------------------------------- #


def build_report(args: argparse.Namespace) -> tuple[HealthReport, int]:
    cpu_count = os.cpu_count() or 1
    load = os.getloadavg()
    load_pct = load[0] / cpu_count * 100
    load_code = classify(load_pct, args.load_warn, args.load_crit)

    memory = get_memory(args.mem_warn, args.mem_crit)
    disks = get_disks(args.path, args.disk_warn, args.disk_crit)

    worst = max(
        [load_code]
        + [
            CRITICAL if d.status == "CRITICAL" else WARNING if d.status == "WARNING" else OK
            for d in disks
        ]
        + (
            [{"OK": OK, "WARNING": WARNING, "CRITICAL": CRITICAL}[memory.status]]
            if memory
            else []
        )
    )

    report = HealthReport(
        timestamp=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        hostname=platform.node(),
        fqdn=socket.getfqdn(),
        os_name=get_os_name(),
        kernel=platform.release(),
        architecture=platform.machine(),
        python_version=platform.python_version(),
        uptime=get_uptime(),
        cpu_count=cpu_count,
        load_avg=tuple(round(x, 2) for x in load),
        load_percent=round(load_pct, 1),
        load_status=STATUS_LABELS[load_code],
        memory=memory,
        disks=disks,
        overall_status=STATUS_LABELS[worst],
    )
    return report, worst


def render_text(r: HealthReport, use_color: bool = True) -> str:
    s = Style(enabled=use_color)
    width = 74
    top_border = f"{s.cyan}╔{'═' * (width - 2)}╗{s.reset}"
    mid_border = f"{s.cyan}╟{'─' * (width - 2)}╢{s.reset}"
    bot_border = f"{s.cyan}╚{'═' * (width - 2)}╝{s.reset}"

    def section_title(title: str) -> str:
        return f"\n{s.bold}{s.blue}▸ {title.upper()}{s.reset}"

    def kv_line(key: str, val: str) -> str:
        return f"  {s.dim}{key:<14}:{s.reset} {s.white}{val}{s.reset}"

    out = [
        top_border,
        f"{s.cyan}║{s.reset}  {s.bold}{s.white}LINUX SYSTEM HEALTH REPORT{s.reset}"
        f"{' ' * 25}OVERALL: {s.badge(r.overall_status)}",
        mid_border,
        kv_line("Timestamp", r.timestamp),
        kv_line("Hostname", f"{r.hostname} ({r.fqdn})"),
        kv_line("OS", r.os_name),
        kv_line("Kernel", f"{r.kernel} ({r.architecture})"),
        kv_line("Python", r.python_version),
        kv_line("Uptime", f"{s.green}{r.uptime}{s.reset}"),
    ]

    # CPU Section
    out.append(section_title("CPU & Load"))
    cpu_bar = s.progress_bar(r.load_percent, r.load_status)
    out.append(f"  {s.dim}{'Cores':<14}:{s.reset} {s.white}{r.cpu_count} vCPU{s.reset}")
    out.append(
        f"  {s.dim}{'Load (1/5/15)':<14}:{s.reset} "
        f"{s.white}{r.load_avg[0]} / {r.load_avg[1]} / {r.load_avg[2]}{s.reset}  "
        f"{cpu_bar} {r.load_percent:>5.1f}%  {s.badge(r.load_status)}"
    )

    # Memory Section
    out.append(section_title("Memory"))
    if r.memory:
        mem_bar = s.progress_bar(r.memory.used_percent, r.memory.status)
        used_gb = round(r.memory.total_gb - r.memory.available_gb, 2)
        out.append(
            f"  {s.dim}{'Usage':<14}:{s.reset} "
            f"{s.white}{used_gb} GB / {r.memory.total_gb} GB{s.reset} "
            f"({s.cyan}{r.memory.available_gb} GB free{s.reset})"
        )
        out.append(
            f"  {s.dim}{'Utilization':<14}:{s.reset} "
            f"{mem_bar} {r.memory.used_percent:>5.1f}%  {s.badge(r.memory.status)}"
        )
    else:
        out.append(f"  {s.yellow}Memory information unavailable{s.reset}")

    # Disk Section
    out.append(section_title("Disk Usage"))
    header = (
        f"  {s.bold}{s.dim}{'Mount':<14}{'Total':>8}{'Used':>8}{'Free':>8}"
        f"  {'Usage Bar':<20}{'Use%':>7}  Status{s.reset}"
    )
    out.append(header)
    out.append(f"  {s.dim}{'─' * (width - 4)}{s.reset}")

    for d in r.disks:
        disk_bar = s.progress_bar(d.used_percent, d.status, width=16)
        out.append(
            f"  {s.white}{d.mount:<14}{s.reset}"
            f"{d.total_gb:>7.1f}G"
            f"{d.used_gb:>7.1f}G"
            f"{d.free_gb:>7.1f}G"
            f"  {disk_bar} "
            f"{d.used_percent:>5.1f}%  {s.badge(d.status)}"
        )

    out.append("")
    out.append(bot_border)
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Linux system health check (CPU, memory, disk, uptime).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "-p", "--path", action="append", default=None, help="mount point to check (repeatable); default: /"
    )
    p.add_argument("--disk-warn", type=float, default=80, help="disk used %% warning")
    p.add_argument("--disk-crit", type=float, default=90, help="disk used %% critical")
    p.add_argument("--mem-warn", type=float, default=80, help="memory used %% warning")
    p.add_argument("--mem-crit", type=float, default=90, help="memory used %% critical")
    p.add_argument("--load-warn", type=float, default=70, help="1-min load per core, in %%, warning")
    p.add_argument("--load-crit", type=float, default=100, help="1-min load per core, in %%, critical")
    p.add_argument("--json", action="store_true", help="output JSON instead of text")
    p.add_argument("--no-color", action="store_true", help="disable ANSI colors in output")
    p.add_argument("-o", "--output", type=Path, help="also write the report to this file (plain text)")
    p.add_argument("-v", "--verbose", action="store_true", help="enable debug logging")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    args = p.parse_args(argv)
    args.path = args.path or ["/"]
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    if platform.system() != "Linux":
        LOG.error("This tool supports Linux only (detected: %s).", platform.system())
        return CRITICAL

    report, code = build_report(args)

    if args.json:
        term_output = json.dumps(asdict(report), indent=2)
        file_output = term_output
    else:
        use_color = sys.stdout.isatty() and not args.no_color
        term_output = render_text(report, use_color=use_color)
        file_output = render_text(report, use_color=False)

    print(term_output)

    if args.output:
        try:
            args.output.write_text(file_output + "\n")
        except OSError as exc:
            LOG.error("Could not write %s: %s", args.output, exc)
            return CRITICAL

    return code


if __name__ == "__main__":
    sys.exit(main())
