"""Helm rendering tests for charts/app v2 opt-in workload features."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CHART_DIR = REPO_ROOT / "charts" / "app"


def _render_chart(
    values: dict[str, Any],
    *,
    release: str = "test-app",
    tmp_path: Path,
) -> list[dict[str, Any]]:
    """Render charts/app with the given values dict and return parsed YAML documents."""
    values_file = tmp_path / "values.yaml"
    values_file.write_text(yaml.safe_dump(values, sort_keys=False), encoding="utf-8")
    proc = subprocess.run(
        ["helm", "template", release, str(CHART_DIR), "-f", str(values_file)],
        capture_output=True,
        text=True,
        check=True,
    )
    return [doc for doc in yaml.safe_load_all(proc.stdout) if doc]


def _by_kind_and_name(docs: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs}


def _env_map(container: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["name"]: entry for entry in container.get("env", [])}


def test_digest_precedence_over_global_tag(tmp_path: Path) -> None:
    digest_backend = "sha256:" + "a" * 64
    digest_global = "sha256:" + "b" * 64

    docs = _render_chart(
        {
            "image": {"tag": "sha-1234567"},
            "services": [
                {
                    "name": "backend",
                    "image": "ghcr.io/dungx2409/auction-web-backend",
                    "port": 3000,
                    "digest": digest_backend,
                    "tag": "should-be-ignored",
                },
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                },
                {
                    "name": "worker",
                    "image": "ghcr.io/dungx2409/auction-web-worker",
                    "port": 9000,
                    "tag": "worker-custom",
                },
            ],
        },
        tmp_path=tmp_path,
    )
    objs = _by_kind_and_name(docs)

    backend_img = objs[("Deployment", "test-app-backend")]["spec"]["template"]["spec"][
        "containers"
    ][0]["image"]
    frontend_img = objs[("Deployment", "test-app-frontend")]["spec"]["template"]["spec"][
        "containers"
    ][0]["image"]
    worker_img = objs[("Deployment", "test-app-worker")]["spec"]["template"]["spec"]["containers"][
        0
    ]["image"]

    assert backend_img == f"ghcr.io/dungx2409/auction-web-backend@{digest_backend}"
    assert ":sha-1234567@sha256:" not in backend_img
    assert frontend_img == "ghcr.io/dungx2409/auction-web-frontend:sha-1234567"
    assert worker_img == "ghcr.io/dungx2409/auction-web-worker:worker-custom"

    # Global image.digest takes precedence over global image.tag when service has neither.
    docs_global_digest = _render_chart(
        {
            "image": {"tag": "sha-1234567", "digest": digest_global},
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
    global_objs = _by_kind_and_name(docs_global_digest)
    global_img = global_objs[("Deployment", "test-app-frontend")]["spec"]["template"]["spec"][
        "containers"
    ][0]["image"]
    assert global_img == f"ghcr.io/dungx2409/auction-web-frontend@{digest_global}"


def test_per_service_overrides_and_strategy(tmp_path: Path) -> None:
    docs = _render_chart(
        {
            "services": [
                {
                    "name": "backend",
                    "image": "ghcr.io/dungx2409/auction-web-backend",
                    "port": 3000,
                    "replicas": 1,
                    "strategy": {"type": "Recreate"},
                    "probes": {
                        "liveness": {"path": "/api/live"},
                        "readiness": {"path": "/api/health"},
                    },
                    "resources": {
                        "limits": {"memory": "512Mi"},
                    },
                },
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                    "replicas": 2,
                    "probes": {
                        "liveness": {"path": "/healthz"},
                        "readiness": {"path": "/healthz"},
                    },
                    "resources": {
                        "limits": {"memory": "64Mi"},
                    },
                },
            ],
        },
        tmp_path=tmp_path,
    )
    objs = _by_kind_and_name(docs)

    backend = objs[("Deployment", "test-app-backend")]
    frontend = objs[("Deployment", "test-app-frontend")]

    assert backend["spec"]["replicas"] == 1
    assert backend["spec"]["strategy"] == {"type": "Recreate"}
    backend_c = backend["spec"]["template"]["spec"]["containers"][0]
    assert backend_c["livenessProbe"]["httpGet"]["path"] == "/api/live"
    assert backend_c["readinessProbe"]["httpGet"]["path"] == "/api/health"
    assert backend_c["resources"]["limits"]["memory"] == "512Mi"

    assert frontend["spec"]["replicas"] == 2
    assert "strategy" not in frontend["spec"]
    frontend_c = frontend["spec"]["template"]["spec"]["containers"][0]
    assert frontend_c["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert frontend_c["readinessProbe"]["httpGet"]["path"] == "/healthz"
    assert frontend_c["resources"]["limits"]["memory"] == "64Mi"


def test_secret_and_configmap_isolation(tmp_path: Path) -> None:
    docs = _render_chart(
        {
            "configMap": {
                "enabled": True,
                "data": {"NODE_ENV": "production"},
            },
            "secrets": {
                "existingSecretName": "auction-prod-secrets",
            },
            "services": [
                {
                    "name": "backend",
                    "image": "ghcr.io/dungx2409/auction-web-backend",
                    "port": 3000,
                    "useConfigMap": True,
                    "useExistingSecret": True,
                },
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                    "useConfigMap": False,
                    "useExistingSecret": False,
                },
            ],
        },
        tmp_path=tmp_path,
    )
    objs = _by_kind_and_name(docs)

    cm = objs[("ConfigMap", "test-app-config")]
    assert cm["data"] == {"NODE_ENV": "production"}

    backend_c = objs[("Deployment", "test-app-backend")]["spec"]["template"]["spec"]["containers"][
        0
    ]
    assert backend_c["envFrom"] == [
        {"configMapRef": {"name": "test-app-config"}},
        {"secretRef": {"name": "auction-prod-secrets"}},
    ]

    frontend = objs[("Deployment", "test-app-frontend")]
    frontend_c = frontend["spec"]["template"]["spec"]["containers"][0]
    assert "envFrom" not in frontend_c
    assert "auction-prod-secrets" not in yaml.safe_dump(frontend)


def test_postgres_split_env_mapping(tmp_path: Path) -> None:
    docs_enabled = _render_chart(
        {
            "postgres": {
                "enabled": True,
                "envMapping": "split",
                "existingSecret": "custom-pg",
            },
        },
        tmp_path=tmp_path,
    )
    objs_enabled = _by_kind_and_name(docs_enabled)
    assert ("Secret", "test-app-postgres") not in objs_enabled

    app_c = objs_enabled[("Deployment", "test-app")]["spec"]["template"]["spec"]["containers"][0]
    envs = _env_map(app_c)

    assert envs["DATABASE_URL"]["value"] == (
        "postgresql://$(POSTGRES_USER):$(POSTGRES_PASSWORD)@test-app-postgres:5432/$(POSTGRES_DB)"
    )
    assert envs["DATABASE_HOST"]["value"] == "test-app-postgres"
    assert envs["DATABASE_PORT"]["value"] == "5432"
    assert envs["DATABASE_SSL"]["value"] == "false"
    assert envs["DATABASE_NAME"]["valueFrom"]["secretKeyRef"] == {
        "name": "custom-pg",
        "key": "POSTGRES_DB",
    }
    assert envs["DATABASE_USER"]["valueFrom"]["secretKeyRef"] == {
        "name": "custom-pg",
        "key": "POSTGRES_USER",
    }
    assert envs["DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "custom-pg",
        "key": "POSTGRES_PASSWORD",
    }

    docs_disabled = _render_chart(
        {
            "postgres": {
                "enabled": False,
                "envMapping": "split",
                "existingSecret": "custom-pg",
            },
        },
        tmp_path=tmp_path,
    )
    objs_disabled = _by_kind_and_name(docs_disabled)
    disabled_c = objs_disabled[("Deployment", "test-app")]["spec"]["template"]["spec"][
        "containers"
    ][0]
    disabled_envs = _env_map(disabled_c)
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
        assert key not in disabled_envs


def test_pvc_and_extra_volumes_and_pdb(tmp_path: Path) -> None:
    docs = _render_chart(
        {
            "persistence": {
                "claims": [
                    {
                        "name": "uploads",
                        "size": "20Gi",
                        "keepOnDelete": True,
                    },
                    {
                        "name": "cache",
                        "size": "5Gi",
                        "keepOnDelete": False,
                    },
                ]
            },
            "pdb": {
                "enabled": True,
                "minAvailable": 1,
            },
            "services": [
                {
                    "name": "backend",
                    "image": "ghcr.io/dungx2409/auction-web-backend",
                    "port": 3000,
                    "replicas": 1,
                    "extraVolumeMounts": [
                        {"name": "uploads", "mountPath": "/app/uploads"},
                    ],
                    "extraVolumes": [
                        {
                            "name": "uploads",
                            "persistentVolumeClaim": {"claimName": "test-app-uploads"},
                        }
                    ],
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

    pvc = objs[("PersistentVolumeClaim", "test-app-uploads")]
    assert pvc["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    assert (
        pvc["metadata"]["annotations"]["argocd.argoproj.io/sync-options"]
        == "Prune=false,Delete=false"
    )
    assert pvc["spec"]["resources"]["requests"]["storage"] == "20Gi"
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]

    cache_pvc = objs[("PersistentVolumeClaim", "test-app-cache")]
    cache_annotations = cache_pvc["metadata"].get("annotations", {})
    assert "helm.sh/resource-policy" not in cache_annotations
    assert "argocd.argoproj.io/sync-options" not in cache_annotations

    backend_pod = objs[("Deployment", "test-app-backend")]["spec"]["template"]["spec"]
    backend_mounts = backend_pod["containers"][0]["volumeMounts"]
    assert {"name": "uploads", "mountPath": "/app/uploads"} in backend_mounts
    assert {
        "name": "uploads",
        "persistentVolumeClaim": {"claimName": "test-app-uploads"},
    } in backend_pod["volumes"]

    pdbs = [doc for doc in docs if doc["kind"] == "PodDisruptionBudget"]
    assert [pdb["metadata"]["name"] for pdb in pdbs] == ["test-app-frontend"]
    pdb = pdbs[0]
    assert pdb["apiVersion"] == "policy/v1"
    assert pdb["spec"]["minAvailable"] == 1
    assert pdb["spec"]["selector"]["matchLabels"]["app.kubernetes.io/component"] == "frontend"


def test_sync_wave_annotations_and_namespace_metadata(tmp_path: Path) -> None:
    docs_default = _render_chart(
        {
            "namespace": {"create": True, "name": "auction-prod"},
            "configMap": {"enabled": True, "data": {"K": "V"}},
            "persistence": {"claims": [{"name": "uploads", "size": "1Gi"}]},
            "pdb": {"enabled": True},
            "services": [
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                    "replicas": 2,
                }
            ],
        },
        tmp_path=tmp_path,
    )
    for doc in docs_default:
        annotations = doc["metadata"].get("annotations", {})
        assert "argocd.argoproj.io/sync-wave" not in annotations
    default_ns = _by_kind_and_name(docs_default)[("Namespace", "auction-prod")]
    assert "annotations" not in default_ns["metadata"]

    docs_waves = _render_chart(
        {
            "syncWaves": {"enabled": True},
            "namespace": {
                "create": True,
                "name": "auction-prod",
                "extraLabels": {"environment": "production", "app-tier": "prod"},
                "extraAnnotations": {"owner": "platform-team"},
            },
            "configMap": {"enabled": True, "data": {"K": "V"}},
            "persistence": {"claims": [{"name": "uploads", "size": "1Gi"}]},
            "pdb": {"enabled": True},
            "services": [
                {
                    "name": "frontend",
                    "image": "ghcr.io/dungx2409/auction-web-frontend",
                    "port": 8080,
                    "replicas": 2,
                }
            ],
        },
        tmp_path=tmp_path,
    )
    objs = _by_kind_and_name(docs_waves)

    ns = objs[("Namespace", "auction-prod")]
    assert ns["metadata"]["labels"]["environment"] == "production"
    assert ns["metadata"]["labels"]["app-tier"] == "prod"
    assert ns["metadata"]["annotations"]["owner"] == "platform-team"
    assert ns["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "-2"

    for key in (
        ("ConfigMap", "test-app-config"),
        ("PersistentVolumeClaim", "test-app-uploads"),
        ("Secret", "test-app-postgres"),
        ("Service", "test-app-postgres"),
        ("Deployment", "test-app-postgres"),
    ):
        assert objs[key]["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "-2"

    for key in (
        ("Deployment", "test-app-frontend"),
        ("Service", "test-app-frontend"),
        ("PodDisruptionBudget", "test-app-frontend"),
    ):
        assert objs[key]["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "0"

    # hooks.migration.enabled alone also enables sync-wave annotations.
    docs_hook = _render_chart(
        {
            "hooks": {"migration": {"enabled": True}},
            "services": [
                {
                    "name": "backend",
                    "image": "ghcr.io/dungx2409/auction-web-backend",
                    "port": 3000,
                }
            ],
        },
        tmp_path=tmp_path,
    )
    hook_objs = _by_kind_and_name(docs_hook)
    assert (
        hook_objs[("Deployment", "test-app-backend")]["metadata"]["annotations"][
            "argocd.argoproj.io/sync-wave"
        ]
        == "0"
    )
    assert (
        hook_objs[("Deployment", "test-app-postgres")]["metadata"]["annotations"][
            "argocd.argoproj.io/sync-wave"
        ]
        == "-2"
    )
