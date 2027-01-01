"""Unit tests for PR Preview Platform Exporter (T-6.2)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.error import URLError

import pytest

from exporter import (
    K8sClient,
    PreviewCollector,
    PreviewMetrics,
    format_prometheus,
    parse_rfc3339,
)


class MockK8sClient(K8sClient):
    """Mock Kubernetes API client returning pre-configured fixture data."""

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        super().__init__(api_server="http://mock-k8s")
        self.routes = routes or {}

    def get(self, path: str) -> dict[str, Any]:
        if path in self.routes:
            val = self.routes[path]
            if isinstance(val, Exception):
                raise val
            return val
        return {"items": []}


def test_parse_rfc3339() -> None:
    dt = parse_rfc3339("2026-10-26T10:00:00Z")
    assert dt.year == 2026
    assert dt.month == 10
    assert dt.day == 26
    assert dt.hour == 10
    assert dt.tzinfo == timezone.utc

    dt_offset = parse_rfc3339("2026-10-26T17:00:00+07:00")
    assert dt_offset.hour == 17


def test_format_prometheus() -> None:
    metrics = PreviewMetrics(
        active_total=2,
        age_seconds={"15": 3600.0, "26": 120.5},
        ready_seconds={"15": 45.2, "26": 38.0},
        reaped_total=3,
        scrape_duration_seconds=0.012345,
        scrape_success=True,
    )
    rendered = format_prometheus(metrics)

    assert "# HELP preview_active_total Total number of active PR preview environments" in rendered
    assert "# TYPE preview_active_total gauge" in rendered
    assert "preview_active_total 2" in rendered
    assert 'preview_age_seconds{pr="15"} 3600.0' in rendered
    assert 'preview_age_seconds{pr="26"} 120.5' in rendered
    assert 'preview_ready_seconds{pr="15"} 45.2' in rendered
    assert 'preview_ready_seconds{pr="26"} 38.0' in rendered
    assert "preview_reaped_total 3" in rendered
    assert "preview_exporter_scrape_duration_seconds 0.012345" in rendered
    assert "preview_exporter_up 1" in rendered


def test_preview_collector_empty() -> None:
    client = MockK8sClient(
        {
            "/api/v1/namespaces": {
                "items": [
                    {"metadata": {"name": "default"}},
                    {"metadata": {"name": "kube-system"}},
                    {"metadata": {"name": "shared"}},
                ]
            }
        }
    )
    collector = PreviewCollector(client)
    metrics = collector.collect()

    assert metrics.active_total == 0
    assert metrics.age_seconds == {}
    assert metrics.ready_seconds == {}
    assert metrics.scrape_success is True


def test_preview_collector_active_previews() -> None:
    now = datetime(2026, 10, 26, 10, 10, 0, tzinfo=timezone.utc)
    client = MockK8sClient(
        {
            "/api/v1/namespaces": {
                "items": [
                    {
                        "metadata": {
                            "name": "pr-42",
                            "creationTimestamp": "2026-10-26T10:00:00Z",
                        }
                    },
                    {
                        "metadata": {
                            "name": "pr-99",
                            "creationTimestamp": "2026-10-26T10:05:00Z",
                        }
                    },
                    {"metadata": {"name": "shared"}},
                ]
            },
            "/apis/apps/v1/namespaces/pr-42/deployments": {
                "items": [
                    {
                        "metadata": {
                            "name": "pr-42-app",
                            "labels": {"app.kubernetes.io/component": "app"},
                        },
                        "status": {
                            "conditions": [
                                {
                                    "type": "Available",
                                    "status": "True",
                                    "lastTransitionTime": "2026-10-26T10:00:45Z",
                                }
                            ]
                        },
                    }
                ]
            },
            "/apis/apps/v1/namespaces/pr-99/deployments": {
                "items": [
                    {
                        "metadata": {
                            "name": "pr-99-app",
                            "labels": {"app.kubernetes.io/component": "app"},
                        },
                        "status": {
                            "conditions": [
                                # Still progressing, not yet Available
                                {
                                    "type": "Progressing",
                                    "status": "True",
                                    "lastTransitionTime": "2026-10-26T10:05:10Z",
                                }
                            ]
                        },
                    }
                ]
            },
        }
    )

    collector = PreviewCollector(client)
    collector.record_reaped(5)
    metrics = collector.collect(now=now)

    assert metrics.active_total == 2
    # pr-42: 10:10:00 - 10:00:00 = 600s
    assert metrics.age_seconds["42"] == pytest.approx(600.0, 0.1)
    # pr-42 time to ready: 10:00:45 - 10:00:00 = 45s
    assert metrics.ready_seconds["42"] == pytest.approx(45.0, 0.1)
    # pr-99: 10:10:00 - 10:05:00 = 300s
    assert metrics.age_seconds["99"] == pytest.approx(300.0, 0.1)
    # pr-99 not yet Available -> omitted from ready_seconds
    assert "99" not in metrics.ready_seconds
    assert metrics.reaped_total == 5
    assert metrics.scrape_success is True


def test_preview_collector_api_failure_fallback() -> None:
    client = MockK8sClient(
        {
            "/api/v1/namespaces": URLError("Connection refused"),
        }
    )
    collector = PreviewCollector(client)
    metrics = collector.collect()

    assert metrics.active_total == 0
    assert metrics.scrape_success is False


def test_preview_collector_configmap_sync() -> None:
    client = MockK8sClient(
        {
            "/api/v1/namespaces": {"items": []},
            "/api/v1/namespaces/monitoring/configmaps/preview-exporter-stats": {
                "data": {"reaped_total": "14"}
            },
        }
    )
    collector = PreviewCollector(client)
    metrics = collector.collect()

    assert metrics.reaped_total == 14


def test_collector_multi_project_metrics_and_ignores_long_lived() -> None:
    now = datetime(2026, 10, 26, 10, 10, 0, tzinfo=timezone.utc)
    client = MockK8sClient(
        {
            "/api/v1/namespaces": {
                "items": [
                    {
                        "metadata": {
                            "name": "auction-pr-12",
                            "creationTimestamp": "2026-10-26T10:00:00Z",
                            "labels": {
                                "preview": "true",
                                "pr": "12",
                                "platform.pr-preview/project": "auction-web",
                            },
                        }
                    },
                    {
                        "metadata": {
                            "name": "preview-5",
                            "creationTimestamp": "2026-10-26T10:05:00Z",
                            "labels": {"app.kubernetes.io/part-of": "pr-preview-platform"},
                        }
                    },
                    {
                        "metadata": {
                            "name": "auction-dev",
                            "creationTimestamp": "2026-10-26T09:00:00Z",
                            "labels": {
                                "preview": "true",
                                "platform.pr-preview/project": "auction-web",
                            },
                        }
                    },
                    {
                        "metadata": {
                            "name": "auction-prod",
                            "creationTimestamp": "2026-10-26T09:00:00Z",
                        }
                    },
                    {
                        "metadata": {
                            "name": "auction-staging",
                            "creationTimestamp": "2026-10-26T09:00:00Z",
                        }
                    },
                    {"metadata": {"name": "shared"}},
                    {"metadata": {"name": "auction-pr-99"}},
                ]
            },
        }
    )

    collector = PreviewCollector(client)
    metrics = collector.collect(now=now)
    rendered = format_prometheus(metrics)

    assert metrics.active_total == 2
    assert metrics.project_active_total == {"auction-web": 1, "demo-app": 1}
    assert metrics.project_by_key == {"auction-web:12": "auction-web", "5": "demo-app"}
    assert metrics.age_seconds["auction-web:12"] == pytest.approx(600.0, 0.1)
    assert metrics.age_seconds["5"] == pytest.approx(300.0, 0.1)
    assert 'preview_project_active_total{project="auction-web"} 1' in rendered
    assert 'preview_project_active_total{project="demo-app"} 1' in rendered
    assert 'preview_age_seconds{project="auction-web",pr="12"} 600.0' in rendered
    assert 'preview_age_seconds{project="demo-app",pr="5"} 300.0' in rendered
    assert "auction-dev" not in rendered
    assert "auction-prod" not in rendered
    assert "auction-staging" not in rendered
    assert 'pr="99"' not in rendered


def test_collector_same_pr_number_across_projects() -> None:
    now = datetime(2026, 10, 26, 10, 10, 0, tzinfo=timezone.utc)
    client = MockK8sClient(
        {
            "/api/v1/namespaces": {
                "items": [
                    {
                        "metadata": {
                            "name": "auction-pr-12",
                            "creationTimestamp": "2026-10-26T10:00:00Z",
                            "labels": {
                                "preview": "true",
                                "platform.pr-preview/project": "auction-web",
                            },
                        }
                    },
                    {
                        "metadata": {
                            "name": "blog-pr-12",
                            "creationTimestamp": "2026-10-26T10:05:00Z",
                            "labels": {
                                "preview": "true",
                                "app.kubernetes.io/part-of": "blog",
                            },
                        }
                    },
                ]
            }
        }
    )

    collector = PreviewCollector(client)
    metrics = collector.collect(now=now)
    rendered = format_prometheus(metrics)

    assert metrics.active_total == 2
    assert metrics.project_active_total == {"auction-web": 1, "blog": 1}
    assert metrics.age_seconds["auction-web:12"] == pytest.approx(600.0, 0.1)
    assert metrics.age_seconds["blog:12"] == pytest.approx(300.0, 0.1)
    assert 'preview_age_seconds{project="auction-web",pr="12"} 600.0' in rendered
    assert 'preview_age_seconds{project="blog",pr="12"} 300.0' in rendered


def test_collector_custom_preview_label() -> None:
    now = datetime(2026, 10, 26, 10, 10, 0, tzinfo=timezone.utc)
    client = MockK8sClient(
        {
            "/api/v1/namespaces": {
                "items": [
                    {
                        "metadata": {
                            "name": "auction-pr-21",
                            "creationTimestamp": "2026-10-26T10:00:00Z",
                            "labels": {
                                "deploy-preview": "true",
                                "platform.pr-preview/project": "auction-web",
                            },
                            "annotations": {
                                "platform.pr-preview/label": "deploy-preview",
                            },
                        }
                    },
                    {
                        "metadata": {
                            "name": "other-pr-22",
                            "creationTimestamp": "2026-10-26T10:00:00Z",
                            "labels": {
                                "deploy-preview": "true",
                            },
                        }
                    },
                    {
                        "metadata": {
                            "name": "auction-staging",
                            "creationTimestamp": "2026-10-26T09:00:00Z",
                            "labels": {
                                "deploy-preview": "true",
                            },
                            "annotations": {
                                "platform.pr-preview/label": "deploy-preview",
                            },
                        }
                    },
                ]
            }
        }
    )

    collector = PreviewCollector(client)
    metrics = collector.collect(now=now)
    rendered = format_prometheus(metrics)

    assert metrics.active_total == 1
    assert metrics.project_active_total == {"auction-web": 1}
    assert metrics.age_seconds["auction-web:21"] == pytest.approx(600.0, 0.1)
    assert 'preview_age_seconds{project="auction-web",pr="21"} 600.0' in rendered
    assert 'pr="22"' not in rendered
    assert "auction-staging" not in rendered
