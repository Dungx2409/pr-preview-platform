#!/usr/bin/env python3
"""PR Preview Platform - Custom Prometheus Exporter (T-6.2, SPEC §6.8).

Exposes metrics about active PR preview environments:
- preview_active_total: Total active PR preview namespaces
- preview_age_seconds{pr}: Age of each preview namespace
- preview_ready_seconds{pr}: Time taken from namespace creation to Deployment Available
- preview_reaped_total: Counter of reaped previews
- preview_exporter_scrape_duration_seconds: Internal collection latency
- preview_exporter_up: Health status of K8s API scraper
"""

from __future__ import annotations

import http.server
import json
import logging
import os
import re
import signal
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("preview-exporter")


_PREFIX = os.environ.get("PREVIEW_NAMESPACE_PREFIX", "preview")
PR_NS_PATTERN = (
    re.compile(rf"^(?:{re.escape(_PREFIX)}|pr|preview)-(\d+)$")
    if _PREFIX not in ("pr", "preview")
    else re.compile(r"^(?:preview|pr)-(\d+)$")
)
EXCLUDED_NAMESPACES = frozenset(
    {"shared", "default", "argocd", "tailscale", "monitoring", "cloudflared"}
)
EXCLUDED_NS_SUFFIXES = ("-dev", "-staging", "-prod")
PREVIEW_LABEL_NS_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*-(\d+)$")


def _is_excluded_namespace(name: str) -> bool:
    """Return True for platform or long-lived namespaces excluded from preview metrics."""
    return (
        not name
        or name in EXCLUDED_NAMESPACES
        or name.startswith("kube-")
        or name.endswith(EXCLUDED_NS_SUFFIXES)
    )


def _extract_preview_pr(metadata: dict[str, Any]) -> str | None:
    """Return the PR number string for a preview namespace, or None to ignore."""
    ns_name = metadata.get("name", "")
    if _is_excluded_namespace(ns_name):
        return None
    labels = metadata.get("labels") or {}
    annotations = metadata.get("annotations") or {}
    preview_label = (annotations.get("platform.pr-preview/label") or "").strip() or "preview"
    if labels.get("preview") == "true" or labels.get(preview_label) == "true":
        match = PREVIEW_LABEL_NS_PATTERN.match(ns_name)
        if match:
            return match.group(1)
    match = PR_NS_PATTERN.match(ns_name)
    return match.group(1) if match else None


def _resolve_project(metadata: dict[str, Any]) -> str:
    """Resolve the owning project name for a preview namespace."""
    labels = metadata.get("labels") or {}
    annotations = metadata.get("annotations") or {}
    project = (labels.get("platform.pr-preview/project") or "").strip() or (
        annotations.get("platform.pr-preview/project") or ""
    ).strip()
    if project:
        return project
    part_of = (labels.get("app.kubernetes.io/part-of") or "").strip()
    if part_of and part_of != "pr-preview-platform":
        return part_of
    return "demo-app"


def _escape_prom_label(value: str) -> str:
    """Escape a value for Prometheus text exposition format labels."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _metric_sort_key(item: tuple[str, float]) -> tuple[str, int, str]:
    key = item[0]
    if ":" in key:
        project_prefix, pr_part = key.rsplit(":", 1)
        return (project_prefix, int(pr_part) if pr_part.isdigit() else 0, key)
    return ("", int(key) if key.isdigit() else 0, key)


def _format_metric_labels(key: str, project_by_key: dict[str, str]) -> str:
    pr_val = _escape_prom_label(key.rsplit(":", 1)[-1] if ":" in key else key)
    project = project_by_key.get(key)
    if project:
        return f'project="{_escape_prom_label(project)}",pr="{pr_val}"'
    return f'pr="{pr_val}"'


def parse_rfc3339(ts_str: str) -> datetime:
    """Parse an RFC3339 / ISO-8601 UTC timestamp string to datetime."""
    # Replace Z with +00:00 for python 3.10 fromisoformat compatibility
    clean_ts = ts_str.replace("Z", "+00:00")
    dt = datetime.fromisoformat(clean_ts)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


@dataclass
class PreviewMetrics:
    """Snapshot of gathered preview environment metrics."""

    active_total: int = 0
    age_seconds: dict[str, float] = field(default_factory=dict)
    ready_seconds: dict[str, float] = field(default_factory=dict)
    reaped_total: int = 0
    scrape_duration_seconds: float = 0.0
    scrape_success: bool = True
    project_active_total: dict[str, int] = field(default_factory=dict)
    project_by_key: dict[str, str] = field(default_factory=dict)


class K8sClient:
    """Lightweight Kubernetes API client using standard library urllib."""

    def __init__(
        self,
        api_server: str = "",
        token: str = "",
        ca_file: str = "",
        timeout: float = 10.0,
    ) -> None:
        self.api_server = (api_server or "https://kubernetes.default.svc").rstrip("/")
        self.token = token or os.environ.get("K8S_TOKEN", "")
        self.ca_file = ca_file or os.environ.get("K8S_CA_FILE", "")
        self.timeout = timeout

        if not self.token and os.path.exists("/var/run/secrets/kubernetes.io/serviceaccount/token"):
            try:
                with open("/var/run/secrets/kubernetes.io/serviceaccount/token") as f:
                    self.token = f.read().strip()
            except OSError as err:
                logger.warning("Could not read in-cluster service account token: %s", err)

        if not self.ca_file and os.path.exists(
            "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
        ):
            self.ca_file = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"

        self.ssl_context = ssl.create_default_context()
        if self.ca_file and os.path.exists(self.ca_file):
            self.ssl_context.load_verify_locations(cafile=self.ca_file)
        elif os.environ.get("INSECURE_SKIP_TLS_VERIFY", "").lower() in ("1", "true", "yes"):
            # Explicit opt-in for local development without a CA bundle.
            self.ssl_context.check_hostname = False
            self.ssl_context.verify_mode = ssl.CERT_NONE

    def get(self, path: str) -> dict[str, Any]:
        """Perform a GET request to the Kubernetes API."""
        url = f"{self.api_server}{path}"
        req = urllib.request.Request(url)
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", "pr-preview-platform-exporter")

        with urllib.request.urlopen(req, timeout=self.timeout, context=self.ssl_context) as resp:
            data = resp.read().decode("utf-8")
            return json.loads(data)


class PreviewCollector:
    """Collects preview environment metrics from Kubernetes API."""

    def __init__(self, k8s_client: K8sClient | None = None) -> None:
        self.client = k8s_client or K8sClient()
        self.reaped_total = int(os.environ.get("PREVIEW_REAPED_TOTAL", "0"))
        self._last_metrics = PreviewMetrics()

    def record_reaped(self, count: int = 1) -> None:
        """Increment the reaped counter."""
        self.reaped_total += count

    def collect(self, now: datetime | None = None) -> PreviewMetrics:
        """Query Kubernetes API and compute current metrics."""
        start_time = time.time()
        current_dt = now or datetime.now(timezone.utc)

        try:
            ns_list_resp = self.client.get("/api/v1/namespaces")
            items = ns_list_resp.get("items", [])

            active_total = 0
            age_seconds: dict[str, float] = {}
            ready_seconds: dict[str, float] = {}
            project_active_total: dict[str, int] = {}
            project_by_key: dict[str, str] = {}

            for item in items:
                metadata = item.get("metadata") or {}
                ns_name = metadata.get("name", "")
                pr_num = _extract_preview_pr(metadata)
                if pr_num is None:
                    continue

                project = _resolve_project(metadata)
                metric_key = (
                    pr_num
                    if (project == "demo-app" and PR_NS_PATTERN.match(ns_name))
                    else f"{project}:{pr_num}"
                )
                active_total += 1
                project_active_total[project] = project_active_total.get(project, 0) + 1
                project_by_key[metric_key] = project

                # 1. Namespace age
                creation_ts = metadata.get("creationTimestamp")
                if creation_ts:
                    try:
                        creation_dt = parse_rfc3339(creation_ts)
                        age = max(0.0, (current_dt - creation_dt).total_seconds())
                        age_seconds[metric_key] = age
                    except Exception as err:
                        logger.warning("Failed to parse creationTimestamp for %s: %s", ns_name, err)
                        creation_dt = None
                else:
                    creation_dt = None

                # 2. Time-to-ready from Deployment Available condition
                if creation_dt:
                    try:
                        dep_path = f"/apis/apps/v1/namespaces/{ns_name}/deployments"
                        dep_resp = self.client.get(dep_path)
                        dep_items = dep_resp.get("items", [])
                        ready_time = self._extract_ready_duration(dep_items, creation_dt)
                        if ready_time is not None:
                            ready_seconds[metric_key] = ready_time
                    except Exception as err:
                        logger.warning("Failed to fetch deployments for %s: %s", ns_name, err)

            # Check ConfigMap for reaped total updates if available
            self._sync_reaped_from_configmap()

            scrape_duration = max(0.0001, time.time() - start_time)
            metrics = PreviewMetrics(
                active_total=active_total,
                age_seconds=age_seconds,
                ready_seconds=ready_seconds,
                reaped_total=self.reaped_total,
                scrape_duration_seconds=scrape_duration,
                scrape_success=True,
                project_active_total=project_active_total,
                project_by_key=project_by_key,
            )
            self._last_metrics = metrics
            return metrics

        except Exception as err:
            logger.error("Scrape failed: %s", err)
            scrape_duration = max(0.0001, time.time() - start_time)
            # Retain cached counts if API is temporarily unavailable
            return PreviewMetrics(
                active_total=self._last_metrics.active_total,
                age_seconds=self._last_metrics.age_seconds,
                ready_seconds=self._last_metrics.ready_seconds,
                reaped_total=self.reaped_total,
                scrape_duration_seconds=scrape_duration,
                scrape_success=False,
                project_active_total=self._last_metrics.project_active_total,
                project_by_key=self._last_metrics.project_by_key,
            )

    def _sync_reaped_from_configmap(self) -> None:
        """Optionally sync reaped counter from monitoring/preview-exporter-stats ConfigMap."""
        try:
            cm = self.client.get("/api/v1/namespaces/monitoring/configmaps/preview-exporter-stats")
            data = cm.get("data", {})
            if "reaped_total" in data:
                self.reaped_total = int(data["reaped_total"])
        except Exception:
            # ConfigMap is optional, ignore 404 or missing permissions
            pass

    @staticmethod
    def _extract_ready_duration(
        deployments: list[dict[str, Any]], creation_dt: datetime
    ) -> float | None:
        """Find the main app deployment and calculate time to reach Available status."""
        for dep in deployments:
            labels = dep.get("metadata", {}).get("labels", {})
            dep_name = dep.get("metadata", {}).get("name", "")
            # Look for app component or primary deployment
            is_app = labels.get("app.kubernetes.io/component") == "app" or dep_name.endswith("-app")
            if not is_app and len(deployments) > 1:
                continue

            status = dep.get("status", {})
            conditions = status.get("conditions", [])
            for cond in conditions:
                if cond.get("type") == "Available" and cond.get("status") == "True":
                    transition_ts = cond.get("lastTransitionTime")
                    if transition_ts:
                        transition_dt = parse_rfc3339(transition_ts)
                        ready_sec = max(0.0, (transition_dt - creation_dt).total_seconds())
                        return ready_sec
        return None


def format_prometheus(metrics: PreviewMetrics) -> str:
    """Render PreviewMetrics in standard Prometheus text exposition format (version 0.0.4)."""
    lines: list[str] = [
        "# HELP preview_active_total Total number of active PR preview environments",
        "# TYPE preview_active_total gauge",
        f"preview_active_total {metrics.active_total}",
    ]

    if metrics.project_active_total:
        lines.extend(
            [
                "",
                "# HELP preview_project_active_total Active PR preview environments per project",
                "# TYPE preview_project_active_total gauge",
            ]
        )
        for project, count in sorted(metrics.project_active_total.items()):
            lines.append(
                f'preview_project_active_total{{project="{_escape_prom_label(project)}"}} {count}'
            )

    lines.extend(
        [
            "",
            "# HELP preview_age_seconds Age of active preview environment in seconds",
            "# TYPE preview_age_seconds gauge",
        ]
    )

    for key, age in sorted(metrics.age_seconds.items(), key=_metric_sort_key):
        labels = _format_metric_labels(key, metrics.project_by_key)
        lines.append(f"preview_age_seconds{{{labels}}} {age:.1f}")

    lines.extend(
        [
            "",
            "# HELP preview_ready_seconds Time in seconds for preview to become available",
            "# TYPE preview_ready_seconds gauge",
        ]
    )

    for key, ready in sorted(metrics.ready_seconds.items(), key=_metric_sort_key):
        labels = _format_metric_labels(key, metrics.project_by_key)
        lines.append(f"preview_ready_seconds{{{labels}}} {ready:.1f}")

    lines.extend(
        [
            "",
            "# HELP preview_reaped_total Total number of preview environments reaped",
            "# TYPE preview_reaped_total counter",
            f"preview_reaped_total {metrics.reaped_total}",
            "",
            "# HELP preview_exporter_scrape_duration_seconds Time taken to scrape Kubernetes API",
            "# TYPE preview_exporter_scrape_duration_seconds gauge",
            f"preview_exporter_scrape_duration_seconds {metrics.scrape_duration_seconds:.6f}",
            "",
            "# HELP preview_exporter_up Whether the last scrape of Kubernetes API succeeded",
            "# TYPE preview_exporter_up gauge",
            f"preview_exporter_up {1 if metrics.scrape_success else 0}",
            "",
        ]
    )

    return "\n".join(lines)


class ExporterHandler(http.server.BaseHTTPRequestHandler):
    """HTTP Request Handler exposing /metrics and /healthz."""

    collector: PreviewCollector | None = None

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/metrics":
            if self.collector is None:
                self.send_error(500, "Collector not initialized")
                return

            metrics = self.collector.collect()
            payload = format_prometheus(metrics).encode("utf-8")

            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        elif self.path in ("/healthz", "/health"):
            body = json.dumps({"status": "ok"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        else:
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Not Found\n")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Custom log format suppressing high-frequency /metrics log spam."""
        if args and "/metrics" in args[0]:
            return
        logger.info("%s - %s", self.client_address[0], format % args)


def run_server(port: int = 8000, collector: PreviewCollector | None = None) -> None:
    """Run the exporter HTTP server until interrupted."""
    collector = collector or PreviewCollector()
    ExporterHandler.collector = collector

    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), ExporterHandler)
    logger.info("Starting PR Preview Platform Exporter on port %d...", port)

    def shutdown_handler(signum: int, frame: Any) -> None:
        logger.info("Received signal %d, shutting down exporter...", signum)
        # shutdown() must run in a thread other than the one blocked in
        # serve_forever() (the main thread here), otherwise it deadlocks.
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown_handler)
    signal.signal(signal.SIGINT, shutdown_handler)

    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    port_env = int(os.environ.get("EXPORTER_PORT", "8000"))
    run_server(port=port_env)
