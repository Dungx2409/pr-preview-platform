"""Unit tests for the Reaper safety-net worker (T-5.1)."""

from __future__ import annotations

import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from reaper import K8sClient, get_open_preview_prs, parse_rfc3339, reap_cycle


def test_parse_rfc3339() -> None:
    ts = "2026-10-25T05:46:02Z"
    dt = parse_rfc3339(ts)
    assert dt.year == 2026
    assert dt.month == 10
    assert dt.day == 25
    assert dt.hour == 5
    assert dt.minute == 46
    assert dt.second == 2
    assert dt.tzinfo == timezone.utc


def test_get_open_preview_prs() -> None:
    mock_response = [
        {"number": 10, "labels": [{"name": "preview"}, {"name": "bug"}]},
        {"number": 11, "labels": [{"name": "documentation"}]},
        {"number": 12, "labels": [{"name": "preview"}]},
    ]
    json_bytes = json.dumps(mock_response).encode("utf-8")

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_resp = MagicMock()
        mock_resp.read.return_value = json_bytes
        mock_resp.headers.get.return_value = None  # no Link header => single page
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        prs = get_open_preview_prs("Dungx2409/pr-preview-platform", "mock-token")
        assert prs == {10, 12}


def test_reap_cycle_dry_run_orphan() -> None:
    recent_ts = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mock_k8s = MagicMock(spec=K8sClient)
    # Cluster has pr-10 (valid open PR) and pr-99 (closed/orphan PR)
    mock_k8s.list_namespaces.return_value = [
        {"metadata": {"name": "default"}},
        {"metadata": {"name": "pr-10", "creationTimestamp": recent_ts}},
        {"metadata": {"name": "pr-99", "creationTimestamp": recent_ts}},
    ]
    mock_k8s.list_argo_applications.return_value = [
        {"metadata": {"name": "preview-pr-10"}},
        {"metadata": {"name": "preview-pr-99"}},
    ]
    mock_k8s.list_tailscale_proxy_pods.return_value = []

    with patch("reaper.get_open_preview_prs", return_value={10}):
        summary = reap_cycle(
            k8s=mock_k8s,
            github_repo="test/repo",
            github_token="fake",
            ttl_hours=24.0,
            dry_run=True,
        )

    assert summary["scanned"] == 2
    assert summary["candidates"] == 1
    assert summary["reaped"] == 1
    # Verify no deletions in dry-run
    mock_k8s.delete_namespace.assert_not_called()
    mock_k8s.delete_argo_application.assert_not_called()


def test_reap_cycle_active_delete_orphan() -> None:
    recent_ts = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mock_k8s = MagicMock(spec=K8sClient)
    mock_k8s.list_namespaces.return_value = [
        {"metadata": {"name": "pr-99", "creationTimestamp": recent_ts}},
    ]
    mock_k8s.list_argo_applications.return_value = [
        {"metadata": {"name": "preview-pr-99"}},
    ]
    mock_k8s.list_tailscale_proxy_pods.return_value = []

    with patch("reaper.get_open_preview_prs", return_value=set()):
        summary = reap_cycle(
            k8s=mock_k8s,
            github_repo="test/repo",
            github_token="fake",
            ttl_hours=24.0,
            dry_run=False,
        )

    assert summary["scanned"] == 1
    assert summary["candidates"] == 1
    assert summary["reaped"] == 1
    # Verify deletions executed in active mode
    mock_k8s.delete_argo_application.assert_called_once_with("preview-pr-99", namespace="argocd")
    mock_k8s.delete_namespace.assert_called_once_with("pr-99")


def test_reap_cycle_ttl_expired() -> None:
    expired_ts = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mock_k8s = MagicMock(spec=K8sClient)
    # PR 10 is open, but created 48 hours ago (TTL is 24h)
    mock_k8s.list_namespaces.return_value = [
        {"metadata": {"name": "pr-10", "creationTimestamp": expired_ts}},
    ]
    mock_k8s.list_argo_applications.return_value = []
    mock_k8s.list_tailscale_proxy_pods.return_value = []

    with patch("reaper.get_open_preview_prs", return_value={10}):
        summary = reap_cycle(
            k8s=mock_k8s,
            github_repo="test/repo",
            github_token="fake",
            ttl_hours=24.0,
            dry_run=True,
        )

    assert summary["scanned"] == 1
    assert summary["candidates"] == 1
    assert summary["reaped"] == 1


def test_reap_cycle_stale_tailscale_proxy() -> None:
    recent_ts = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mock_k8s = MagicMock(spec=K8sClient)
    mock_k8s.list_namespaces.return_value = [
        {"metadata": {"name": "pr-10", "creationTimestamp": recent_ts}},
    ]
    mock_k8s.list_argo_applications.return_value = []
    # Proxy pod for pr-88 exists even though namespace pr-88 is completely gone
    mock_k8s.list_tailscale_proxy_pods.return_value = [
        {"metadata": {"name": "ts-preview-pr-10-app-abc-0"}},
        {"metadata": {"name": "ts-preview-pr-88-app-xyz-0"}},
    ]

    with patch("reaper.get_open_preview_prs", return_value={10}):
        summary = reap_cycle(
            k8s=mock_k8s,
            github_repo="test/repo",
            github_token="fake",
            ttl_hours=24.0,
            dry_run=True,
        )

    assert summary["scanned"] == 1
    assert summary["candidates"] == 0
    assert summary["stale_proxies"] == 1


def test_reap_cycle_multi_project_queries_annotated_repo() -> None:
    recent_ts = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mock_k8s = MagicMock(spec=K8sClient)
    mock_k8s.list_namespaces.return_value = [
        {
            "metadata": {
                "name": "auction-pr-42",
                "creationTimestamp": recent_ts,
                "labels": {"preview": "true", "pr": "42"},
            }
        },
        {
            "metadata": {
                "name": "auction-pr-43",
                "creationTimestamp": recent_ts,
                "labels": {"preview": "true", "pr": "43"},
            }
        },
        {
            "metadata": {
                "name": "preview-10",
                "creationTimestamp": recent_ts,
            }
        },
    ]
    mock_k8s.list_argo_applications.return_value = [
        {
            "metadata": {
                "name": "auction-web-pr-42",
                "labels": {"preview": "true"},
                "annotations": {
                    "platform.pr-preview/project": "auction-web",
                    "platform.pr-preview/repo": "Dungx2409/auction-Web",
                },
            },
            "spec": {"destination": {"namespace": "auction-pr-42"}},
        },
        {
            "metadata": {
                "name": "auction-web-pr-43",
                "labels": {"preview": "true"},
                "annotations": {
                    "platform.pr-preview/project": "auction-web",
                    "platform.pr-preview/repo": "Dungx2409/auction-Web",
                },
            },
            "spec": {"destination": {"namespace": "auction-pr-43"}},
        },
        {
            "metadata": {
                "name": "preview-preview-10",
                "labels": {"preview": "true"},
            },
            "spec": {"destination": {"namespace": "preview-10"}},
        },
    ]
    mock_k8s.list_tailscale_proxy_pods.return_value = []

    # PR 42 is closed in auction-Web even though PR 42 is open in the default repo;
    # PR 43 is open in auction-Web; PR 10 is closed in the default repo.
    open_by_repo = {
        "Dungx2409/auction-Web": {43},
        "Dungx2409/pr-preview-platform": {42},
    }

    with patch(
        "reaper.get_open_preview_prs",
        side_effect=lambda repo, token: open_by_repo[repo],
    ) as mock_gh:
        summary = reap_cycle(
            k8s=mock_k8s,
            github_repo="Dungx2409/pr-preview-platform",
            github_token="fake",
            ttl_hours=24.0,
            dry_run=False,
        )

    assert mock_gh.call_count == 2
    mock_gh.assert_any_call("Dungx2409/auction-Web", "fake")
    mock_gh.assert_any_call("Dungx2409/pr-preview-platform", "fake")
    assert summary["scanned"] == 3
    assert summary["candidates"] == 2
    assert summary["reaped"] == 2
    mock_k8s.delete_argo_application.assert_any_call("auction-web-pr-42", namespace="argocd")
    mock_k8s.delete_argo_application.assert_any_call("preview-preview-10", namespace="argocd")
    assert mock_k8s.delete_argo_application.call_count == 2
    mock_k8s.delete_namespace.assert_any_call("auction-pr-42")
    mock_k8s.delete_namespace.assert_any_call("preview-10")
    assert mock_k8s.delete_namespace.call_count == 2


def test_reap_cycle_orphan_namespace_without_argo_app() -> None:
    recent_ts = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mock_k8s = MagicMock(spec=K8sClient)
    mock_k8s.list_namespaces.return_value = [
        {
            "metadata": {
                "name": "auction-pr-55",
                "creationTimestamp": recent_ts,
                "labels": {
                    "preview": "true",
                    "platform.pr-preview/project": "auction-web",
                },
                "annotations": {"platform.pr-preview/repo": "Dungx2409/auction-Web"},
            }
        },
    ]
    mock_k8s.list_argo_applications.return_value = []
    mock_k8s.list_tailscale_proxy_pods.return_value = []

    with patch("reaper.get_open_preview_prs", return_value=set()) as mock_gh:
        summary = reap_cycle(
            k8s=mock_k8s,
            github_repo="Dungx2409/pr-preview-platform",
            github_token="fake",
            ttl_hours=24.0,
            dry_run=False,
        )

    mock_gh.assert_called_once_with("Dungx2409/auction-Web", "fake")
    assert summary["scanned"] == 1
    assert summary["candidates"] == 1
    assert summary["reaped"] == 1
    mock_k8s.delete_argo_application.assert_not_called()
    mock_k8s.delete_namespace.assert_called_once_with("auction-pr-55")


def test_reap_cycle_never_touches_long_lived_or_unlabeled_namespaces() -> None:
    expired_ts = (datetime.now(timezone.utc) - timedelta(hours=96)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mock_k8s = MagicMock(spec=K8sClient)
    mock_k8s.list_namespaces.return_value = [
        {
            "metadata": {
                "name": "auction-dev",
                "creationTimestamp": expired_ts,
                "labels": {"preview": "true"},
            }
        },
        {"metadata": {"name": "auction-staging", "creationTimestamp": expired_ts}},
        {"metadata": {"name": "auction-prod", "creationTimestamp": expired_ts}},
        {"metadata": {"name": "shared", "creationTimestamp": expired_ts}},
        {"metadata": {"name": "default", "creationTimestamp": expired_ts}},
        {"metadata": {"name": "argocd", "creationTimestamp": expired_ts}},
        {"metadata": {"name": "kube-system", "creationTimestamp": expired_ts}},
        {"metadata": {"name": "tailscale", "creationTimestamp": expired_ts}},
        {"metadata": {"name": "monitoring", "creationTimestamp": expired_ts}},
        {"metadata": {"name": "cloudflared", "creationTimestamp": expired_ts}},
        {"metadata": {"name": "auction-pr-99", "creationTimestamp": expired_ts}},
    ]
    mock_k8s.list_argo_applications.return_value = []
    mock_k8s.list_tailscale_proxy_pods.return_value = []

    with patch("reaper.get_open_preview_prs", return_value=set()):
        summary = reap_cycle(
            k8s=mock_k8s,
            github_repo="Dungx2409/pr-preview-platform",
            github_token="fake",
            ttl_hours=24.0,
            dry_run=False,
        )

    assert summary["scanned"] == 0
    assert summary["candidates"] == 0
    assert summary["reaped"] == 0
    mock_k8s.delete_namespace.assert_not_called()
    mock_k8s.delete_argo_application.assert_not_called()


def test_reap_cycle_stale_tailscale_proxy_multi_prefix() -> None:
    recent_ts = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mock_k8s = MagicMock(spec=K8sClient)
    mock_k8s.list_namespaces.return_value = [
        {
            "metadata": {
                "name": "auction-pr-42",
                "creationTimestamp": recent_ts,
                "labels": {"preview": "true"},
            }
        },
    ]
    mock_k8s.list_argo_applications.return_value = []
    mock_k8s.list_tailscale_proxy_pods.return_value = [
        {"metadata": {"name": "ts-auction-pr-42-app-xyz-0"}},
        {"metadata": {"name": "ts-auction-pr-42-app-12345-0"}},
        {"metadata": {"name": "ts-auction-pr-77-app-abc-0"}},
    ]

    with patch("reaper.get_open_preview_prs", return_value={42}):
        summary = reap_cycle(
            k8s=mock_k8s,
            github_repo="Dungx2409/pr-preview-platform",
            github_token="fake",
            ttl_hours=24.0,
            dry_run=True,
        )

    assert summary["scanned"] == 1
    assert summary["candidates"] == 0
    assert summary["stale_proxies"] == 1


def test_get_open_preview_prs_custom_label() -> None:
    mock_response = [
        {"number": 20, "labels": [{"name": "preview"}]},
        {"number": 21, "labels": [{"name": "deploy-preview"}]},
        {"number": 22, "labels": [{"name": "deploy-preview"}, {"name": "bug"}]},
    ]
    json_bytes = json.dumps(mock_response).encode("utf-8")

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_resp = MagicMock()
        mock_resp.read.return_value = json_bytes
        mock_resp.headers.get.return_value = None
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        prs = get_open_preview_prs(
            "Dungx2409/auction-Web",
            "mock-token",
            label="deploy-preview",
        )
        assert prs == {21, 22}


def test_reap_cycle_custom_preview_label() -> None:
    recent_ts = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mock_k8s = MagicMock(spec=K8sClient)
    mock_k8s.list_namespaces.return_value = [
        {
            "metadata": {
                "name": "auction-pr-7",
                "creationTimestamp": recent_ts,
                "labels": {"deploy-preview": "true"},
                "annotations": {
                    "platform.pr-preview/repo": "Dungx2409/auction-Web",
                    "platform.pr-preview/label": "deploy-preview",
                },
            }
        },
        {
            "metadata": {
                "name": "auction-pr-8",
                "creationTimestamp": recent_ts,
                "labels": {"preview": "true"},
            }
        },
    ]
    mock_k8s.list_argo_applications.return_value = [
        {
            "metadata": {
                "name": "auction-web-pr-7",
                "labels": {"preview": "true"},
                "annotations": {
                    "platform.pr-preview/repo": "Dungx2409/auction-Web",
                    "platform.pr-preview/label": "deploy-preview",
                },
            },
            "spec": {"destination": {"namespace": "auction-pr-7"}},
        },
        {
            "metadata": {
                "name": "auction-web-pr-8",
                "labels": {"preview": "true"},
                "annotations": {
                    "platform.pr-preview/repo": "Dungx2409/auction-Web",
                    "platform.pr-preview/label": "deploy-preview",
                },
            },
            "spec": {"destination": {"namespace": "auction-pr-8"}},
        },
    ]
    mock_k8s.list_tailscale_proxy_pods.return_value = []

    with patch("reaper.get_open_preview_prs", return_value={7}) as mock_gh:
        summary = reap_cycle(
            k8s=mock_k8s,
            github_repo="Dungx2409/pr-preview-platform",
            github_token="fake",
            ttl_hours=24.0,
            dry_run=False,
        )

    mock_gh.assert_called_once_with(
        "Dungx2409/auction-Web",
        "fake",
        label="deploy-preview",
    )
    assert summary["scanned"] == 2
    assert summary["candidates"] == 1
    assert summary["reaped"] == 1
    mock_k8s.delete_argo_application.assert_called_once_with("auction-web-pr-8", namespace="argocd")
    mock_k8s.delete_namespace.assert_called_once_with("auction-pr-8")

    # Once PR #7 is closed/unlabeled, it is reaped cleanly.
    mock_k8s.reset_mock()
    with patch("reaper.get_open_preview_prs", return_value=set()) as mock_gh:
        summary_closed = reap_cycle(
            k8s=mock_k8s,
            github_repo="Dungx2409/pr-preview-platform",
            github_token="fake",
            ttl_hours=24.0,
            dry_run=False,
        )

    mock_gh.assert_called_once_with(
        "Dungx2409/auction-Web",
        "fake",
        label="deploy-preview",
    )
    assert summary_closed["scanned"] == 2
    assert summary_closed["candidates"] == 2
    assert summary_closed["reaped"] == 2
    mock_k8s.delete_namespace.assert_any_call("auction-pr-7")
    mock_k8s.delete_namespace.assert_any_call("auction-pr-8")


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("connection timed out"),
        urllib.error.HTTPError(
            "https://api.github.com/repos/org/broken/pulls",
            404,
            "Not Found",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b"not found"),
        ),
    ],
)
def test_reap_cycle_isolates_per_repo_github_errors(error: Exception) -> None:
    recent_ts = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mock_k8s = MagicMock(spec=K8sClient)
    mock_k8s.list_namespaces.return_value = [
        {
            "metadata": {
                "name": "broken-pr-1",
                "creationTimestamp": recent_ts,
                "labels": {"preview": "true"},
                "annotations": {"platform.pr-preview/repo": "org/broken"},
            }
        },
        {
            "metadata": {
                "name": "broken-pr-2",
                "creationTimestamp": recent_ts,
                "labels": {"preview": "true"},
                "annotations": {"platform.pr-preview/repo": "org/broken"},
            }
        },
        {
            "metadata": {
                "name": "healthy-pr-9",
                "creationTimestamp": recent_ts,
                "labels": {"preview": "true"},
                "annotations": {"platform.pr-preview/repo": "org/healthy"},
            }
        },
    ]
    mock_k8s.list_argo_applications.return_value = []
    mock_k8s.list_tailscale_proxy_pods.return_value = [
        {"metadata": {"name": "ts-healthy-pr-77-app-abc-0"}},
    ]

    def fake_gh(repo: str, token: str, label: str = "preview") -> set[int]:
        if repo == "org/broken":
            raise error
        return set()

    with patch("reaper.get_open_preview_prs", side_effect=fake_gh) as mock_gh:
        summary = reap_cycle(
            k8s=mock_k8s,
            github_repo="Dungx2409/pr-preview-platform",
            github_token="fake",
            ttl_hours=24.0,
            dry_run=False,
        )

    assert mock_gh.call_count == 2
    assert summary["scanned"] == 1
    assert summary["candidates"] == 1
    assert summary["reaped"] == 1
    assert summary["stale_proxies"] == 1
    mock_k8s.delete_namespace.assert_called_once_with("healthy-pr-9")
