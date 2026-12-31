"""Helm rendering tests for charts/app v2 networking, sync-wave hooks, and schema validity."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CHART_DIR = REPO_ROOT / "charts" / "app"


def _render_raw(
    values: dict[str, Any] | None = None,
    *,
    release: str = "test-app",
    tmp_path: Path | None = None,
) -> str:
    """Render charts/app and return the raw YAML output string."""
    cmd = ["helm", "template", release, str(CHART_DIR)]
    if values is not None:
        assert tmp_path is not None
        values_file = tmp_path / f"{release}-values.yaml"
        values_file.write_text(yaml.safe_dump(values, sort_keys=False), encoding="utf-8")
        cmd.extend(["-f", str(values_file)])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return proc.stdout


def _render_chart(
    values: dict[str, Any] | None = None,
    *,
    release: str = "test-app",
    tmp_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Render charts/app with the given values dict and return parsed YAML documents."""
    stdout = _render_raw(values, release=release, tmp_path=tmp_path)
    return [doc for doc in yaml.safe_load_all(stdout) if doc]


def _by_kind_and_name(docs: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs}


def _env_map(container: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["name"]: entry for entry in container.get("env", [])}


def _assert_hardened_job(job: dict[str, Any]) -> None:
    pod_spec = job["spec"]["template"]["spec"]
    assert pod_spec["restartPolicy"] == "Never"
    assert pod_spec["automountServiceAccountToken"] is False
    pod_sec = pod_spec["securityContext"]
    assert pod_sec["runAsNonRoot"] is True
    assert pod_sec["runAsUser"] == 10001
    assert pod_sec["seccompProfile"] == {"type": "RuntimeDefault"}

    container = pod_spec["containers"][0]
    sec = container["securityContext"]
    assert sec["allowPrivilegeEscalation"] is False
    assert sec["readOnlyRootFilesystem"] is True
    assert sec["runAsNonRoot"] is True
    assert sec["runAsUser"] == 10001
    assert sec["capabilities"]["drop"] == ["ALL"]
    assert sec["seccompProfile"] == {"type": "RuntimeDefault"}

    assert {"name": "tmp", "mountPath": "/tmp"} in container["volumeMounts"]
    assert {"name": "tmp", "emptyDir": {}} in pod_spec["volumes"]


def _kubeconform_cmd() -> list[str]:
    binary = shutil.which("kubeconform")
    if binary:
        return [binary, "-summary", "-strict"]
    docker = shutil.which("docker")
    if docker:
        return [
            docker,
            "run",
            "--rm",
            "-i",
            "ghcr.io/yannh/kubeconform:v0.6.7",
            "-summary",
            "-strict",
        ]
    pytest.skip("Neither kubeconform nor docker is available")


def test_multipath_and_disabled_and_public_ingress(tmp_path: Path) -> None:
    multi_docs = _render_chart(
        {
            "services": [
                {
                    "name": "backend",
                    "image": "ghcr.io/dungx2409/auction-web-backend",
                    "port": 3000,
                    "paths": ["/api", "/uploads"],
                },
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                    "paths": ["/"],
                },
            ],
        },
        tmp_path=tmp_path,
    )
    ingress = _by_kind_and_name(multi_docs)[("Ingress", "test-app")]
    paths = ingress["spec"]["rules"][0]["http"]["paths"]
    assert [
        (p["path"], p["backend"]["service"]["name"], p["backend"]["service"]["port"]["number"])
        for p in paths
    ] == [
        ("/api", "test-app-backend", 80),
        ("/uploads", "test-app-backend", 80),
        ("/", "test-app-frontend", 80),
    ]

    disabled_docs = _render_chart(
        {
            "ingress": {"enabled": False},
            "services": [
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                }
            ],
        },
        tmp_path=tmp_path,
    )
    assert [doc for doc in disabled_docs if doc["kind"] == "Ingress"] == []

    public_docs = _render_chart(
        {
            "ingress": {
                "enabled": True,
                "className": "nginx",
                "hostname": "auction.example.com",
                "tlsSecretName": "auction-tls",
            },
            "services": [
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                    "paths": ["/"],
                }
            ],
        },
        tmp_path=tmp_path,
    )
    public_ing = _by_kind_and_name(public_docs)[("Ingress", "test-app")]
    assert public_ing["spec"]["ingressClassName"] == "nginx"
    assert public_ing["spec"]["rules"][0]["host"] == "auction.example.com"
    assert public_ing["spec"]["tls"] == [
        {
            "hosts": ["auction.example.com"],
            "secretName": "auction-tls",
        }
    ]

    multi_host_docs = _render_chart(
        {
            "ingress": {
                "enabled": True,
                "className": "nginx",
                "hosts": ["auction.example.com", "www.auction.example.com"],
                "tlsSecretName": "auction-tls",
            },
        },
        tmp_path=tmp_path,
    )
    multi_host_ing = _by_kind_and_name(multi_host_docs)[("Ingress", "test-app")]
    assert [r["host"] for r in multi_host_ing["spec"]["rules"]] == [
        "auction.example.com",
        "www.auction.example.com",
    ]
    assert multi_host_ing["spec"]["tls"] == [
        {
            "hosts": ["auction.example.com", "www.auction.example.com"],
            "secretName": "auction-tls",
        }
    ]


def test_networkpolicy_cloudflared_and_hooks(tmp_path: Path) -> None:
    docs = _render_chart(
        {
            "networkPolicy": {
                "enabled": True,
                "allowExternalEgress": True,
                "ingressControllers": [
                    {
                        "namespace": "cloudflared",
                        "podSelector": {
                            "matchLabels": {"app.kubernetes.io/name": "cloudflared"},
                        },
                    }
                ],
                "extraEgressCIDRs": ["203.0.113.10/32"],
            },
            "hooks": {
                "migration": {
                    "enabled": True,
                    "serviceRef": "backend",
                    "command": ["npm", "run", "migrate:wait"],
                },
            },
            "services": [
                {
                    "name": "backend",
                    "image": "ghcr.io/dungx2409/auction-web-backend",
                    "port": 3000,
                },
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                },
            ],
        },
        tmp_path=tmp_path,
    )
    objs = _by_kind_and_name(docs)

    allow_app = objs[("NetworkPolicy", "test-app-allow-app")]
    first_ingress = allow_app["spec"]["ingress"][0]
    assert first_ingress["from"] == [
        {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "cloudflared"}},
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": "cloudflared"}},
        }
    ]
    assert first_ingress["ports"] == [
        {"protocol": "TCP", "port": 3000},
        {"protocol": "TCP", "port": 8080},
    ]
    assert "tailscale" not in yaml.safe_dump(allow_app)

    allow_app_egress = allow_app["spec"]["egress"]
    assert any(
        peer.get("ipBlock", {}).get("cidr") == "203.0.113.10/32"
        for rule in allow_app_egress
        for peer in rule.get("to", [])
    )

    hook_netpol = objs.get(("NetworkPolicy", "test-app-allow-hook"))
    assert hook_netpol is not None, "Expected dedicated allow-hook NetworkPolicy when hooks enabled"
    assert hook_netpol["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == (
        "hook"
    )
    hook_egress = hook_netpol["spec"]["egress"]
    assert any(
        {"protocol": "UDP", "port": 53} in rule.get("ports", [])
        and {"protocol": "TCP", "port": 53} in rule.get("ports", [])
        for rule in hook_egress
    )
    assert any(
        {"protocol": "TCP", "port": 5432} in rule.get("ports", [])
        and any(
            peer.get("podSelector", {}).get("matchLabels", {}).get("app.kubernetes.io/component")
            == "database"
            for peer in rule.get("to", [])
        )
        for rule in hook_egress
    )
    assert any(
        peer.get("ipBlock", {}).get("cidr") == "0.0.0.0/0"
        for rule in hook_egress
        for peer in rule.get("to", [])
    )
    assert any(
        peer.get("ipBlock", {}).get("cidr") == "203.0.113.10/32"
        for rule in hook_egress
        for peer in rule.get("to", [])
    )

    allow_pg = objs[("NetworkPolicy", "test-app-allow-postgres")]
    assert any(
        peer.get("podSelector", {}).get("matchLabels", {}).get("app.kubernetes.io/component")
        == "hook"
        for peer in allow_pg["spec"]["ingress"][0]["from"]
    )
    assert allow_pg["spec"]["ingress"][0]["ports"] == [{"protocol": "TCP", "port": 5432}]

    # postSync enabled alone also grants hook NetworkPolicy and Postgres access.
    postsync_only = _render_chart(
        {
            "hooks": {
                "postSync": {
                    "enabled": True,
                    "image": "curlimages/curl:8.10.1",
                    "command": ["curl", "-fsS", "http://test-app/healthz"],
                }
            }
        },
        tmp_path=tmp_path,
    )
    ps_objs = _by_kind_and_name(postsync_only)
    assert ("NetworkPolicy", "test-app-allow-hook") in ps_objs
    assert any(
        peer.get("podSelector", {}).get("matchLabels", {}).get("app.kubernetes.io/component")
        == "hook"
        for peer in ps_objs[("NetworkPolicy", "test-app-allow-postgres")]["spec"]["ingress"][0][
            "from"
        ]
    )


def test_sync_waves_and_migration_job(tmp_path: Path) -> None:
    default_docs = _render_chart()
    for doc in default_docs:
        annotations = doc["metadata"].get("annotations", {})
        assert "argocd.argoproj.io/sync-wave" not in annotations

    backend_digest = "sha256:" + "a" * 64
    docs = _render_chart(
        {
            "namespace": {"create": True, "name": "auction-prod"},
            "configMap": {"enabled": True, "data": {"NODE_ENV": "production"}},
            "secrets": {"existingSecretName": "auction-prod-secrets"},
            "postgres": {"enabled": True, "envMapping": "split"},
            "persistence": {"claims": [{"name": "uploads", "size": "10Gi"}]},
            "pdb": {"enabled": True, "minAvailable": 1},
            "hooks": {
                "migration": {
                    "enabled": True,
                    "serviceRef": "backend",
                    "command": ["npm", "run", "migrate:wait"],
                    "args": ["--strict"],
                    "backoffLimit": 4,
                    "activeDeadlineSeconds": 180,
                }
            },
            "services": [
                {
                    "name": "backend",
                    "image": "ghcr.io/dungx2409/auction-web-backend",
                    "port": 3000,
                    "digest": backend_digest,
                    "useConfigMap": True,
                    "useExistingSecret": True,
                },
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                    "replicas": 2,
                },
            ],
        },
        tmp_path=tmp_path,
    )
    objs = _by_kind_and_name(docs)

    for key in (
        ("Namespace", "auction-prod"),
        ("ServiceAccount", "test-app"),
        ("ConfigMap", "test-app-config"),
        ("NetworkPolicy", "test-app-default-deny"),
        ("NetworkPolicy", "test-app-allow-app"),
        ("NetworkPolicy", "test-app-allow-hook"),
        ("NetworkPolicy", "test-app-allow-postgres"),
        ("PersistentVolumeClaim", "test-app-uploads"),
        ("Secret", "test-app-postgres"),
        ("Service", "test-app-postgres"),
        ("Deployment", "test-app-postgres"),
    ):
        assert objs[key]["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "-2"

    job = objs[("Job", "test-app-migration")]
    assert job["apiVersion"] == "batch/v1"
    assert job["metadata"]["annotations"] == {
        "argocd.argoproj.io/hook": "Sync",
        "argocd.argoproj.io/sync-wave": "-1",
        "argocd.argoproj.io/hook-delete-policy": "BeforeHookCreation",
    }
    assert job["spec"]["backoffLimit"] == 4
    assert job["spec"]["activeDeadlineSeconds"] == 180
    _assert_hardened_job(job)

    container = job["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == f"ghcr.io/dungx2409/auction-web-backend@{backend_digest}"
    assert container["command"] == ["npm", "run", "migrate:wait"]
    assert container["args"] == ["--strict"]
    assert container["envFrom"] == [
        {"configMapRef": {"name": "test-app-config"}},
        {"secretRef": {"name": "auction-prod-secrets"}},
    ]
    envs = _env_map(container)
    for key in (
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
        "DATABASE_URL",
        "DATABASE_HOST",
        "DATABASE_PORT",
        "DATABASE_NAME",
        "DATABASE_USER",
        "DATABASE_PASSWORD",
        "DATABASE_SSL",
    ):
        assert key in envs

    for key in (
        ("Deployment", "test-app-backend"),
        ("Deployment", "test-app-frontend"),
        ("Service", "test-app-backend"),
        ("Service", "test-app-frontend"),
        ("Ingress", "test-app"),
        ("PodDisruptionBudget", "test-app-frontend"),
    ):
        assert objs[key]["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "0"


def test_postsync_job_seed_and_smoke(tmp_path: Path) -> None:
    backend_digest = "sha256:" + "c" * 64
    seed_docs = _render_chart(
        {
            "configMap": {"enabled": True, "data": {"NODE_ENV": "staging"}},
            "secrets": {"existingSecretName": "auction-staging-secrets"},
            "hooks": {
                "postSync": {
                    "enabled": True,
                    "serviceRef": "backend",
                    "command": ["npm", "run", "db:seed"],
                }
            },
            "services": [
                {
                    "name": "backend",
                    "image": "ghcr.io/dungx2409/auction-web-backend",
                    "port": 3000,
                    "digest": backend_digest,
                    "useConfigMap": True,
                    "useExistingSecret": True,
                }
            ],
        },
        tmp_path=tmp_path,
    )
    seed_job = _by_kind_and_name(seed_docs)[("Job", "test-app-postsync")]
    assert seed_job["apiVersion"] == "batch/v1"
    assert seed_job["metadata"]["annotations"] == {
        "argocd.argoproj.io/hook": "PostSync",
        "argocd.argoproj.io/hook-delete-policy": "BeforeHookCreation",
    }
    _assert_hardened_job(seed_job)
    seed_c = seed_job["spec"]["template"]["spec"]["containers"][0]
    assert seed_c["image"] == f"ghcr.io/dungx2409/auction-web-backend@{backend_digest}"
    assert seed_c["command"] == ["npm", "run", "db:seed"]
    assert seed_c["envFrom"] == [
        {"configMapRef": {"name": "test-app-config"}},
        {"secretRef": {"name": "auction-staging-secrets"}},
    ]
    seed_envs = _env_map(seed_c)
    for key in ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB", "DATABASE_URL"):
        assert key in seed_envs

    smoke_docs = _render_chart(
        {
            "postgres": {"enabled": True, "envMapping": "split"},
            "secrets": {"existingSecretName": "auction-prod-secrets"},
            "hooks": {
                "postSync": {
                    "enabled": True,
                    "image": "curlimages/curl:8.10.1",
                    "command": ["curl", "-fsS", "http://test-app-frontend/healthz"],
                }
            },
            "services": [
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                }
            ],
        },
        tmp_path=tmp_path,
    )
    smoke_job = _by_kind_and_name(smoke_docs)[("Job", "test-app-postsync")]
    assert smoke_job["apiVersion"] == "batch/v1"
    assert smoke_job["metadata"]["annotations"]["argocd.argoproj.io/hook"] == "PostSync"
    assert smoke_job["metadata"]["annotations"]["argocd.argoproj.io/hook-delete-policy"] == (
        "BeforeHookCreation"
    )
    _assert_hardened_job(smoke_job)
    smoke_c = smoke_job["spec"]["template"]["spec"]["containers"][0]
    assert smoke_c["image"] == "curlimages/curl:8.10.1"
    assert smoke_c["command"] == ["curl", "-fsS", "http://test-app-frontend/healthz"]
    smoke_envs = _env_map(smoke_c)
    for key in (
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
        "DATABASE_URL",
        "DATABASE_HOST",
        "DATABASE_PORT",
        "DATABASE_NAME",
        "DATABASE_USER",
        "DATABASE_PASSWORD",
        "DATABASE_SSL",
    ):
        assert key not in smoke_envs
    smoke_yaml = yaml.safe_dump(smoke_job)
    assert "auction-prod-secrets" not in smoke_yaml
    assert "test-app-postgres" not in smoke_yaml


def test_kubeconform_strict_all_overlays(tmp_path: Path) -> None:
    cmd = _kubeconform_cmd()
    digest_be = "sha256:" + "1" * 64
    digest_fe = "sha256:" + "2" * 64

    overlays: dict[str, dict[str, Any]] = {
        "preview": {
            "env": "preview",
            "pr": {"number": 42},
            "gitSha": "abc1234",
            "image": {"tag": "sha-abc1234"},
            "namespace": {"create": True, "prefix": "auction-pr"},
            "ingress": {"enabled": True, "className": "tailscale"},
            "postgres": {"enabled": True, "envMapping": "split"},
            "networkPolicy": {"enabled": True, "allowExternalEgress": False},
            "services": [
                {
                    "name": "backend",
                    "image": "ghcr.io/dungx2409/auction-web-backend",
                    "port": 3000,
                    "paths": ["/api", "/uploads"],
                },
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                    "paths": ["/"],
                },
            ],
        },
        "dev": {
            "env": "dev",
            "namespace": {"create": True, "name": "auction-dev"},
            "configMap": {"enabled": True, "data": {"NODE_ENV": "development"}},
            "secrets": {"existingSecretName": "auction-dev-secrets"},
            "postgres": {"enabled": True, "envMapping": "split"},
            "persistence": {"claims": [{"name": "uploads", "size": "5Gi"}]},
            "ingress": {
                "enabled": True,
                "className": "tailscale",
                "hostname": "auction-dev",
            },
            "hooks": {
                "migration": {
                    "enabled": True,
                    "serviceRef": "backend",
                    "command": ["npm", "run", "migrate:wait"],
                },
                "postSync": {
                    "enabled": True,
                    "serviceRef": "backend",
                    "command": ["npm", "run", "db:seed"],
                },
            },
            "services": [
                {
                    "name": "backend",
                    "image": "ghcr.io/dungx2409/auction-web-backend",
                    "port": 3000,
                    "digest": digest_be,
                    "useConfigMap": True,
                    "useExistingSecret": True,
                    "extraVolumeMounts": [{"name": "uploads", "mountPath": "/app/uploads"}],
                    "extraVolumes": [
                        {
                            "name": "uploads",
                            "persistentVolumeClaim": {"claimName": "auction-dev-uploads"},
                        }
                    ],
                },
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                    "digest": digest_fe,
                },
            ],
        },
        "staging": {
            "env": "staging",
            "namespace": {"create": True, "name": "auction-staging"},
            "configMap": {"enabled": True, "data": {"NODE_ENV": "staging"}},
            "secrets": {"existingSecretName": "auction-staging-secrets"},
            "postgres": {"enabled": True, "envMapping": "split"},
            "pdb": {"enabled": True, "minAvailable": 1},
            "ingress": {
                "enabled": True,
                "className": "nginx",
                "hostname": "staging.auction.example.com",
                "tlsSecretName": "auction-staging-tls",
            },
            "networkPolicy": {
                "enabled": True,
                "allowExternalEgress": True,
                "ingressControllers": [{"namespace": "ingress-nginx"}],
                "extraEgressCIDRs": ["198.51.100.0/24"],
            },
            "hooks": {
                "migration": {
                    "enabled": True,
                    "serviceRef": "backend",
                    "command": ["npm", "run", "migrate:wait"],
                }
            },
            "services": [
                {
                    "name": "backend",
                    "image": "ghcr.io/dungx2409/auction-web-backend",
                    "port": 3000,
                    "digest": digest_be,
                    "replicas": 1,
                    "strategy": {"type": "Recreate"},
                    "useConfigMap": True,
                    "useExistingSecret": True,
                },
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                    "digest": digest_fe,
                    "replicas": 2,
                },
            ],
        },
        "prod": {
            "env": "prod",
            "namespace": {
                "create": True,
                "name": "auction-prod",
                "extraLabels": {"environment": "production"},
                "extraAnnotations": {"owner": "platform"},
            },
            "configMap": {"enabled": True, "data": {"NODE_ENV": "production"}},
            "secrets": {"existingSecretName": "auction-prod-secrets"},
            "postgres": {"enabled": False},
            "persistence": {"claims": [{"name": "uploads", "size": "20Gi", "keepOnDelete": True}]},
            "pdb": {"enabled": True, "minAvailable": 1},
            "ingress": {"enabled": False},
            "networkPolicy": {
                "enabled": True,
                "allowExternalEgress": True,
                "ingressControllers": [
                    {
                        "namespace": "cloudflared",
                        "podSelector": {
                            "matchLabels": {"app.kubernetes.io/name": "cloudflared"},
                        },
                    }
                ],
                "extraEgressCIDRs": ["203.0.113.10/32"],
            },
            "hooks": {
                "migration": {
                    "enabled": True,
                    "serviceRef": "backend",
                    "command": ["npm", "run", "migrate:wait"],
                },
                "postSync": {
                    "enabled": True,
                    "image": "curlimages/curl:8.10.1",
                    "command": ["curl", "-fsS", "http://auction-prod-frontend/healthz"],
                },
            },
            "services": [
                {
                    "name": "backend",
                    "image": "ghcr.io/dungx2409/auction-web-backend",
                    "port": 3000,
                    "digest": digest_be,
                    "replicas": 1,
                    "strategy": {"type": "Recreate"},
                    "useConfigMap": True,
                    "useExistingSecret": True,
                    "extraVolumeMounts": [{"name": "uploads", "mountPath": "/app/uploads"}],
                    "extraVolumes": [
                        {
                            "name": "uploads",
                            "persistentVolumeClaim": {"claimName": "auction-prod-uploads"},
                        }
                    ],
                },
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                    "digest": digest_fe,
                    "replicas": 2,
                },
            ],
        },
    }

    for env_name, values in overlays.items():
        rendered = _render_raw(values, release=f"auction-{env_name}", tmp_path=tmp_path)
        proc = subprocess.run(cmd, input=rendered, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, (
            f"kubeconform failed for {env_name}:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
