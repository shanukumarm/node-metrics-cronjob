#!/usr/bin/env python3
"""Collect a bounded, human-readable snapshot from every ready node exporter."""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import hashlib
import json
import math
import os
import re
import socket
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


METRIC_LINE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|NaN|[+-]?Inf)"
    r"(?:\s+\S+)?\s*$"
)
LABEL_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
REPORT_PREFIX = "node_metrics_"
REPORT_SUFFIX = ".txt"
CPU_GUEST_MODES = {"guest", "guest_nice"}


class CollectorError(RuntimeError):
    """An expected scrape or data validation failure."""


def parse_labels(source: str) -> dict[str, str]:
    labels: dict[str, str] = {}
    position = 0
    while position < len(source):
        while position < len(source) and source[position] in " ,\t":
            position += 1
        if position == len(source):
            break

        match = LABEL_NAME.match(source, position)
        if match is None:
            raise CollectorError(f"Invalid metric label near {source[position:]!r}")
        name = match.group(0)
        position = match.end()
        while position < len(source) and source[position] in " \t":
            position += 1
        if position >= len(source) or source[position] != "=":
            raise CollectorError(f"Missing '=' after metric label {name!r}")
        position += 1
        while position < len(source) and source[position] in " \t":
            position += 1
        if position >= len(source) or source[position] != '"':
            raise CollectorError(f"Missing quoted value for metric label {name!r}")
        position += 1

        value: list[str] = []
        while position < len(source) and source[position] != '"':
            char = source[position]
            position += 1
            if char == "\\":
                if position >= len(source):
                    raise CollectorError(f"Incomplete escape in metric label {name!r}")
                escaped = source[position]
                position += 1
                value.append("\n" if escaped == "n" else escaped)
            else:
                value.append(char)
        if position >= len(source):
            raise CollectorError(f"Unterminated metric label {name!r}")
        position += 1
        if name in labels:
            raise CollectorError(f"Duplicate metric label {name!r}")
        labels[name] = "".join(value)

    return labels


def parse_metrics(payload: str) -> dict[str, list[tuple[dict[str, str], float]]]:
    metrics: dict[str, list[tuple[dict[str, str], float]]] = {}
    for line_number, line in enumerate(payload.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = METRIC_LINE.match(line)
        if match is None:
            raise CollectorError(f"Invalid Prometheus sample on line {line_number}")
        name, raw_labels, raw_value = match.groups()
        try:
            value = float(raw_value)
        except ValueError as error:
            raise CollectorError(f"Invalid value for metric {name!r}") from error
        if not math.isfinite(value):
            continue
        labels = parse_labels(raw_labels or "")
        metrics.setdefault(name, []).append((labels, value))
    return metrics


def required_samples(
    metrics: dict[str, list[tuple[dict[str, str], float]]], name: str
) -> list[tuple[dict[str, str], float]]:
    samples = metrics.get(name, [])
    if not samples:
        raise CollectorError(f"Required metric {name!r} is missing")
    return samples


def single_value(
    metrics: dict[str, list[tuple[dict[str, str], float]]], name: str
) -> float:
    samples = required_samples(metrics, name)
    if len(samples) != 1:
        raise CollectorError(f"Expected one {name!r} sample, found {len(samples)}")
    value = samples[0][1]
    if value <= 0:
        raise CollectorError(f"Metric {name!r} must be greater than zero")
    return value


def node_name(metrics: dict[str, list[tuple[dict[str, str], float]]]) -> str:
    samples = required_samples(metrics, "node_uname_info")
    names = {labels.get("nodename", "").strip() for labels, _ in samples}
    names.discard("")
    if len(names) != 1:
        raise CollectorError("Could not determine one node name from node_uname_info")
    return names.pop()


def cpu_counters(
    metrics: dict[str, list[tuple[dict[str, str], float]]]
) -> dict[str, dict[str, float]]:
    counters: dict[str, dict[str, float]] = {}
    for labels, value in required_samples(metrics, "node_cpu_seconds_total"):
        cpu = labels.get("cpu")
        mode = labels.get("mode")
        if cpu is None or mode is None:
            raise CollectorError("CPU samples must include 'cpu' and 'mode' labels")
        if value < 0:
            raise CollectorError("CPU counters cannot be negative")
        if mode in counters.setdefault(cpu, {}):
            raise CollectorError(f"Duplicate CPU counter for cpu={cpu!r}, mode={mode!r}")
        counters[cpu][mode] = value
    if not counters or any("idle" not in modes for modes in counters.values()):
        raise CollectorError("CPU metrics must include an idle counter for every CPU")
    return counters


def memory_values(metrics: dict[str, list[tuple[dict[str, str], float]]]) -> tuple[float, float]:
    total = single_value(metrics, "node_memory_MemTotal_bytes")
    available_samples = required_samples(metrics, "node_memory_MemAvailable_bytes")
    if len(available_samples) != 1:
        raise CollectorError(
            "Expected one 'node_memory_MemAvailable_bytes' sample, "
            f"found {len(available_samples)}"
        )
    available = available_samples[0][1]
    if available < 0 or available > total:
        raise CollectorError("Available memory must be between zero and total memory")
    return total, available


def root_filesystem_values(
    metrics: dict[str, list[tuple[dict[str, str], float]]]
) -> tuple[float, float]:
    size_samples = [
        (labels, value)
        for labels, value in required_samples(metrics, "node_filesystem_size_bytes")
        if labels.get("mountpoint") == "/"
    ]
    available_samples = [
        (labels, value)
        for labels, value in required_samples(metrics, "node_filesystem_avail_bytes")
        if labels.get("mountpoint") == "/"
    ]
    if len(size_samples) != 1 or len(available_samples) != 1:
        raise CollectorError(
            "Expected one root filesystem size and available-bytes sample; "
            f"found {len(size_samples)} and {len(available_samples)}"
        )
    size_labels, size = size_samples[0]
    available_labels, available = available_samples[0]
    if size_labels != available_labels:
        raise CollectorError("Root filesystem size and available samples have different labels")
    if size <= 0 or available < 0 or available > size:
        raise CollectorError("Root filesystem size or available bytes are invalid")
    return size, available


def resolve_exporters(host: str, port: int) -> list[str]:
    try:
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise CollectorError(f"Could not resolve node-exporter service {host!r}: {error}") from error
    families = {record[0] for record in records if record[0] in (socket.AF_INET, socket.AF_INET6)}
    preferred_family = socket.AF_INET if socket.AF_INET in families else socket.AF_INET6
    addresses = sorted(
        {record[4][0] for record in records if record[0] == preferred_family}
    )
    if not addresses:
        raise CollectorError(f"Node-exporter service {host!r} has no ready endpoints")
    return addresses


def fetch_endpoint(address: str, port: int, timeout: float) -> tuple[str, dict[str, list[tuple[dict[str, str], float]]]]:
    display_address = f"[{address}]" if ":" in address else address
    url = f"http://{display_address}:{port}/metrics"
    request = urllib.request.Request(url, headers={"User-Agent": "node-metrics-cronjob/0.0.5"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                raise CollectorError(f"Exporter {address} returned HTTP {response.status}")
            payload = response.read().decode("utf-8")
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise CollectorError(f"Could not scrape exporter {address}: {error}") from error
    try:
        return address, parse_metrics(payload)
    except CollectorError as error:
        raise CollectorError(f"Invalid metrics from exporter {address}: {error}") from error


def state_path(directory: Path, name: str) -> Path:
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()
    return directory / ".state" / f"{digest}.json"


def read_cpu_state(path: Path) -> dict[str, Any] | None:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or not isinstance(state.get("counters"), dict):
            return None
        timestamp = float(state["timestamp"])
        if not math.isfinite(timestamp):
            return None
        for modes in state["counters"].values():
            if not isinstance(modes, dict):
                return None
            for value in modes.values():
                if not math.isfinite(float(value)) or float(value) < 0:
                    return None
        return state
    except (OSError, TypeError, ValueError):
        return None


def cpu_utilization(
    counters: dict[str, dict[str, float]], previous: dict[str, Any] | None, now: float
) -> tuple[float | None, str]:
    if previous is None:
        return None, "warming up: first sample"
    try:
        previous_time = float(previous["timestamp"])
        previous_counters = previous["counters"]
    except (KeyError, TypeError, ValueError):
        return None, "warming up: previous state is invalid"
    elapsed = now - previous_time
    if elapsed <= 0:
        return None, "warming up: sample interval is invalid"
    if set(counters) != set(previous_counters):
        return None, "warming up: CPU set changed"

    total_delta = 0.0
    idle_delta = 0.0
    for cpu, current_modes in counters.items():
        old_modes = previous_counters.get(cpu)
        if not isinstance(old_modes, dict) or set(current_modes) != set(old_modes):
            return None, "warming up: CPU modes changed"
        if any(current_modes[mode] < float(old_modes[mode]) for mode in current_modes):
            return None, "warming up: CPU counter reset"
        for mode, current_value in current_modes.items():
            if mode in CPU_GUEST_MODES:
                continue
            delta = current_value - float(old_modes[mode])
            total_delta += delta
            if mode == "idle":
                idle_delta += delta
    if total_delta <= 0:
        return None, "warming up: CPU counters did not advance"
    return min(100.0, max(0.0, (total_delta - idle_delta) * 100.0 / total_delta)), "ok"


def collect_node(
    metrics: dict[str, list[tuple[dict[str, str], float]]],
    directory: Path,
    now: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    name = node_name(metrics)
    counters = cpu_counters(metrics)
    previous = read_cpu_state(state_path(directory, name))
    cpu_percent, cpu_status = cpu_utilization(counters, previous, now)
    memory_total, memory_available = memory_values(metrics)
    filesystem_size, filesystem_available = root_filesystem_values(metrics)
    report = {
        "name": name,
        "cpu_percent": cpu_percent,
        "cpu_status": cpu_status,
        "memory_total": memory_total,
        "memory_available": memory_available,
        "filesystem_size": filesystem_size,
        "filesystem_available": filesystem_available,
    }
    state = {"timestamp": now, "counters": counters}
    return report, state


def atomic_write(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as temporary:
            temporary_name = temporary.name
            temporary.write(contents)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.chmod(temporary_name, 0o640)
        os.replace(temporary_name, path)
    finally:
        if temporary_name is not None and os.path.exists(temporary_name):
            os.unlink(temporary_name)


def percentage(used: float, total: float) -> float:
    if total <= 0:
        raise CollectorError("Percentage denominator must be greater than zero")
    return min(100.0, max(0.0, used * 100.0 / total))


def format_report(scraped_at: dt.datetime, nodes: list[dict[str, Any]]) -> str:
    lines = [
        f"Scrape time (UTC): {scraped_at.isoformat(timespec='seconds')}",
        f"Ready node exporters scraped: {len(nodes)}",
        "",
    ]
    for node in sorted(nodes, key=lambda item: item["name"]):
        cpu = (
            f"{node['cpu_percent']:.2f}%"
            if node["cpu_percent"] is not None
            else node["cpu_status"]
        )
        memory_used = node["memory_total"] - node["memory_available"]
        filesystem_used = node["filesystem_size"] - node["filesystem_available"]
        lines.extend(
            [
                f"Node: {node['name']}",
                f"  CPU utilization since previous scrape: {cpu}",
                "  Memory used: "
                f"{memory_used:.0f} / {node['memory_total']:.0f} bytes "
                f"({percentage(memory_used, node['memory_total']):.2f}%)",
                "  Root filesystem used: "
                f"{filesystem_used:.0f} / {node['filesystem_size']:.0f} bytes "
                f"({percentage(filesystem_used, node['filesystem_size']):.2f}%)",
                "",
            ]
        )
    return "\n".join(lines)


def prune_expired_files(directory: Path, retention_days: int, now: float) -> None:
    if retention_days <= 0:
        raise CollectorError("METRICS_RETENTION_DAYS must be greater than zero")
    cutoff = now - retention_days * 24 * 60 * 60
    for path in directory.glob(f"{REPORT_PREFIX}*{REPORT_SUFFIX}"):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError as error:
            raise CollectorError(f"Could not prune old report {path.name}: {error}") from error
    for path in (directory / ".state").glob("*.json"):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError as error:
            raise CollectorError(f"Could not prune old CPU state {path.name}: {error}") from error


def run() -> Path:
    directory = Path(os.environ.get("METRICS_DIR", "/metrics"))
    host = os.environ.get("NODE_EXPORTER_SERVICE", "node-exporter")
    port = int(os.environ.get("NODE_EXPORTER_PORT", "9100"))
    timeout = float(os.environ.get("SCRAPE_TIMEOUT_SECONDS", "10"))
    retention_days = int(os.environ.get("METRICS_RETENTION_DAYS", "7"))
    if not 1 <= port <= 65535 or timeout <= 0:
        raise CollectorError("Exporter port and scrape timeout must be positive and valid")
    if retention_days <= 0:
        raise CollectorError("METRICS_RETENTION_DAYS must be greater than zero")

    addresses = resolve_exporters(host, port)
    now = dt.datetime.now(dt.timezone.utc)
    timestamp = now.timestamp()
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(addresses))) as pool:
        futures = [pool.submit(fetch_endpoint, address, port, timeout) for address in addresses]
        endpoint_metrics = [future.result() for future in futures]

    nodes_and_states = [collect_node(metrics, directory, timestamp) for _, metrics in endpoint_metrics]
    nodes = [item[0] for item in nodes_and_states]
    names = [node["name"] for node in nodes]
    if len(set(names)) != len(names):
        raise CollectorError("Multiple exporter endpoints reported the same node name")

    directory.mkdir(parents=True, exist_ok=True)
    filename = f"{REPORT_PREFIX}{now.strftime('%Y%m%dT%H%M%S.%fZ')}{REPORT_SUFFIX}"
    report_path = directory / filename
    atomic_write(report_path, format_report(now, nodes))
    for node, state in nodes_and_states:
        atomic_write(
            state_path(directory, node["name"]),
            json.dumps(state, sort_keys=True) + "\n",
        )
    prune_expired_files(directory, retention_days, timestamp)
    return report_path


if __name__ == "__main__":
    try:
        report_file = run()
        print(f"Wrote metrics report to {report_file}")
    except (CollectorError, OSError, ValueError) as error:
        print(f"node-metric-collector: {error}", file=sys.stderr)
        sys.exit(1)
