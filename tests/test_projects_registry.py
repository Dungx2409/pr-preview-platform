"""Tests for multi-project registry validator, template, and Argo CD project-bundle chart."""

from __future__ import annotations

import copy
import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
VALIDATOR_PATH = REPO_ROOT / "scripts" / "validate-projects.py"
TEMPLATE_PATH = REPO_ROOT / "projects" / "_template.yaml.example"
BUNDLE_CHART_DIR = REPO_ROOT / "platform" / "argocd" / "project-bundle"
APPSET_PROJECTS_PATH = REPO_ROOT / "platform" / "argocd" / "applicationset-projects.yaml"


def _load_validator() -> ModuleType:
    """Import scripts/validate-projects.py dynamically."""
    assert VALIDATOR_PATH.exists(), f"Missing validator script: {VALIDATOR_PATH}"
    spec = importlib.util.spec_from_file_location("validate_projects", VALIDATOR_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _valid_project(
    *,
    name: str = "auction-web",
    namespace_prefix: str = "auction",
    owner: str = "Dungx2409",
    repo_name: str = "auction-Web",
    secrets_base_path: str | None = "deploy/secrets",
    prod_cluster: str = "https://kubernetes.default.svc",
) -> dict[str, Any]:
    """Return a valid project descriptor shaped like auction-web."""
    cfg: dict[str, Any] = {
        "name": name,
        "repo": {
            "url": f"https://github.com/{owner}/{repo_name}.git",
            "owner": owner,
            "name": repo_name,
            "defaultBranch": "main",
            "previewLabel": "preview",
        },
        "namespacePrefix": namespace_prefix,
        "tailnet": "tailnet-example.ts.net",
        "chart": {
            "repoURL": "ghcr.io/dungx2409/charts",
            "name": "app",
            "version": "2.0.0",
        },
        "valuesBasePath": "deploy/values",
        "environments": {
            "preview": {
                "enabled": True,
                "cluster": "https://kubernetes.default.svc",
            },
            "dev": {
                "enabled": True,
                "cluster": "https://kubernetes.default.svc",
                "autoSync": True,
                "chartVersion": "2.0.0",
            },
            "staging": {
                "enabled": True,
                "cluster": "https://kubernetes.default.svc",
                "autoSync": True,
                "chartVersion": "2.0.0",
            },
            "prod": {
                "enabled": True,
                "cluster": prod_cluster,
                "autoSync": False,
                "chartVersion": "2.0.0",
            },
        },
    }
    if secrets_base_path is not None:
        cfg["secretsBasePath"] = secrets_base_path
    return cfg


def _render_bundle(values_file: Path, release: str = "test-bundle") -> tuple[str, list[dict]]:
    """Render platform/argocd/project-bundle with the given values file."""
    proc = subprocess.run(
        ["helm", "template", release, str(BUNDLE_CHART_DIR), "-f", str(values_file)],
        capture_output=True,
        text=True,
        check=True,
    )
    docs = [doc for doc in yaml.safe_load_all(proc.stdout) if doc]
    return proc.stdout, docs


def _by_kind_and_name(docs: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs}


def test_validate_valid_project_passes() -> None:
    validator = _load_validator()
    errors = validator.validate_project_dict(_valid_project(), "projects/auction-web.yaml")
    assert errors == []


def test_template_example_is_valid() -> None:
    validator = _load_validator()
    assert TEMPLATE_PATH.exists(), f"Missing template example: {TEMPLATE_PATH}"
    cfg = yaml.safe_load(TEMPLATE_PATH.read_text(encoding="utf-8"))
    errors = validator.validate_project_dict(cfg, str(TEMPLATE_PATH))
    assert errors == []


@pytest.mark.parametrize(
    "reserved_prefix",
    [
        "preview",
        "pr",
        "shared",
        "argocd",
        "kube-system",
        "tailscale",
        "cloudflared",
        "monitoring",
        "preview-foo",
        "pr-foo",
    ],
)
def test_validate_rejects_reserved_prefixes(reserved_prefix: str) -> None:
    validator = _load_validator()
    cfg = _valid_project(namespace_prefix=reserved_prefix)
    errors = validator.validate_project_dict(cfg, "projects/bad.yaml")
    assert any(reserved_prefix in err and "namespacePrefix" in err for err in errors)


@pytest.mark.parametrize(
    ("first_prefix", "second_prefix"),
    [
        ("auction", "auction-pr"),
        ("auction-pr", "auction"),
        ("auction", "auction-pr-v2"),
        ("auction-pr-v2", "auction"),
    ],
)
def test_validate_rejects_wildcard_prefix_overlap(
    tmp_path: Path, first_prefix: str, second_prefix: str
) -> None:
    validator = _load_validator()
    proj_first = _valid_project(
        name="alpha-app",
        namespace_prefix=first_prefix,
        repo_name="alpha-app",
    )
    proj_second = _valid_project(
        name="beta-app",
        namespace_prefix=second_prefix,
        repo_name="beta-app",
    )
    (tmp_path / "aaa.yaml").write_text(yaml.safe_dump(proj_first), encoding="utf-8")
    (tmp_path / "zzz.yaml").write_text(yaml.safe_dump(proj_second), encoding="utf-8")

    errors = validator.validate_projects_dir(tmp_path)
    assert any("namespacePrefix" in err and "overlap" in err.lower() for err in errors)


def test_validate_rejects_duplicate_and_reserved_prefixes(tmp_path: Path) -> None:
    validator = _load_validator()

    proj_a = _valid_project(name="alpha-app", namespace_prefix="auction")
    proj_b = _valid_project(name="beta-app", namespace_prefix="auction", repo_name="beta-app")
    (tmp_path / "alpha-app.yaml").write_text(yaml.safe_dump(proj_a), encoding="utf-8")
    (tmp_path / "beta-app.yaml").write_text(yaml.safe_dump(proj_b), encoding="utf-8")

    errors = validator.validate_projects_dir(tmp_path)
    assert any("duplicate" in err.lower() and "namespacePrefix" in err for err in errors)

    # Duplicate project name should also be rejected
    proj_c = _valid_project(name="alpha-app", namespace_prefix="gamma", repo_name="gamma-app")
    (tmp_path / "beta-app.yaml").write_text(yaml.safe_dump(proj_c), encoding="utf-8")
    name_errors = validator.validate_projects_dir(tmp_path)
    assert any("duplicate" in err.lower() and "name" in err for err in name_errors)

    # Reserved legacy prefixes fail single-dict validation
    for reserved in ("preview", "pr", "shared"):
        res_errors = validator.validate_project_dict(
            _valid_project(namespace_prefix=reserved),
            "projects/legacy-collision.yaml",
        )
        assert res_errors, f"Expected reserved prefix {reserved!r} to be rejected"

    # Invalid repo.url (non-GitHub, missing .git, missing owner/repo)
    for bad_url in (
        "https://gitlab.com/Dungx2409/auction-Web.git",
        "http://github.com/Dungx2409/auction-Web.git",
        "git@github.com:Dungx2409/auction-Web.git",
        "https://github.com/Dungx2409/auction-Web",
        "https://github.com/Dungx2409.git",
    ):
        cfg = _valid_project()
        cfg["repo"]["url"] = bad_url
        url_errors = validator.validate_project_dict(cfg, "projects/bad-url.yaml")
        assert any("repo.url" in err for err in url_errors), f"Expected {bad_url!r} to fail"

    # Invalid SemVer chart.version and per-env chartVersion
    for bad_version in ("latest", "v2.0.0", "2.0", "2.0.0-rc.1"):
        cfg = _valid_project()
        cfg["chart"]["version"] = bad_version
        ver_errors = validator.validate_project_dict(cfg, "projects/bad-ver.yaml")
        assert any("chart.version" in err for err in ver_errors), (
            f"Expected {bad_version!r} to fail"
        )

    cfg_env_ver = _valid_project()
    cfg_env_ver["environments"]["staging"]["chartVersion"] = "latest"
    env_ver_errors = validator.validate_project_dict(cfg_env_ver, "projects/bad-env-ver.yaml")
    assert any("chartVersion" in err for err in env_ver_errors)

    # prod must never enable autoSync
    cfg_prod_sync = copy.deepcopy(_valid_project())
    cfg_prod_sync["environments"]["prod"]["autoSync"] = True
    prod_errors = validator.validate_project_dict(cfg_prod_sync, "projects/bad-prod.yaml")
    assert any("autoSync" in err and "prod" in err for err in prod_errors)


def test_validate_rejects_missing_required_fields() -> None:
    validator = _load_validator()
    cfg = _valid_project()
    del cfg["tailnet"]
    del cfg["valuesBasePath"]
    del cfg["repo"]["previewLabel"]
    errors = validator.validate_project_dict(cfg, "projects/missing.yaml")
    assert any("tailnet" in err for err in errors)
    assert any("valuesBasePath" in err for err in errors)
    assert any("repo.previewLabel" in err for err in errors)


def test_project_bundle_renders_isolated_appprojects_and_multisource(tmp_path: Path) -> None:
    prod_cluster = "https://prod-cluster.example.internal:6443"
    cfg = _valid_project(
        name="auction-web",
        namespace_prefix="auction",
        owner="Dungx2409",
        repo_name="auction-Web",
        secrets_base_path="deploy/secrets",
        prod_cluster=prod_cluster,
    )
    values_file = tmp_path / "auction-web.yaml"
    values_file.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    raw_yaml, docs = _render_bundle(values_file)
    objs = _by_kind_and_name(docs)

    # 1. Two isolated AppProjects
    appprojects = [doc for doc in docs if doc["kind"] == "AppProject"]
    assert len(appprojects) == 2

    nonprod = objs[("AppProject", "auction-web-nonprod")]
    prod_proj = objs[("AppProject", "auction-web-prod")]

    expected_repos = ["ghcr.io/dungx2409/charts", "https://github.com/Dungx2409/auction-Web.git"]
    expected_cluster_wl = [{"group": "", "kind": "Namespace"}]

    assert nonprod["spec"]["sourceRepos"] == expected_repos
    assert nonprod["spec"]["clusterResourceWhitelist"] == expected_cluster_wl
    nonprod_ns = {d["namespace"] for d in nonprod["spec"]["destinations"]}
    assert nonprod_ns == {"auction-pr-*", "auction-dev", "auction-staging"}
    assert "auction-prod" not in nonprod_ns

    assert prod_proj["spec"]["sourceRepos"] == expected_repos
    assert prod_proj["spec"]["clusterResourceWhitelist"] == expected_cluster_wl
    assert prod_proj["spec"]["destinations"] == [
        {"server": prod_cluster, "namespace": "auction-prod"}
    ]

    # 2. Preview ApplicationSet with preserved Argo CD Go template tags & 2 sources
    assert "{{ .number }}" in raw_yaml
    assert "{{ .head_sha }}" in raw_yaml
    assert "{{ .head_short_sha }}" in raw_yaml

    appset = objs[("ApplicationSet", "auction-web-previews")]
    tmpl_meta = appset["spec"]["template"]["metadata"]
    assert tmpl_meta["labels"]["preview"] == "true"
    assert tmpl_meta["annotations"]["platform.pr-preview/project"] == "auction-web"
    assert tmpl_meta["annotations"]["platform.pr-preview/repo"] == "Dungx2409/auction-Web"
    assert tmpl_meta["annotations"]["platform.pr-preview/label"] == "preview"

    tmpl_spec = appset["spec"]["template"]["spec"]
    assert tmpl_spec["project"] == "auction-web-nonprod"
    preview_sources = tmpl_spec["sources"]
    assert len(preview_sources) == 2
    assert preview_sources[0]["repoURL"] == "ghcr.io/dungx2409/charts"
    assert preview_sources[0]["chart"] == "app"
    assert preview_sources[0]["targetRevision"] == "2.0.0"
    assert preview_sources[0]["helm"]["valueFiles"] == [
        "$values/deploy/values/base.yaml",
        "$values/deploy/values/preview.yaml",
    ]
    values_obj = preview_sources[0]["helm"]["valuesObject"]
    assert values_obj["repo"]["label"] == "preview"
    assert values_obj["namespace"]["extraLabels"] == {
        "preview": "true",
        "platform.pr-preview/project": "auction-web",
    }
    assert values_obj["namespace"]["extraAnnotations"] == {
        "platform.pr-preview/repo": "Dungx2409/auction-Web",
        "platform.pr-preview/label": "preview",
    }
    assert values_obj["pr"]["number"] == "{{ .number }}"
    assert values_obj["gitSha"] == "{{ .head_sha }}"
    assert values_obj["image"]["tag"] == "auction-{{ .number }}-{{ .head_short_sha }}"
    assert (
        values_obj["configMap"]["data"]["FRONTEND_URL"]
        == "https://auction-pr-{{ .number }}.tailnet-example.ts.net"
    )
    assert preview_sources[1] == {
        "repoURL": "https://github.com/Dungx2409/auction-Web.git",
        "targetRevision": "{{ .head_sha }}",
        "ref": "values",
    }

    # 3. Environment Applications (3 sources each; prod is manual sync)
    for env_name in ("dev", "staging"):
        app = objs[("Application", f"auction-web-{env_name}")]
        assert app["spec"]["project"] == "auction-web-nonprod"
        assert app["spec"]["syncPolicy"]["automated"] == {"prune": True, "selfHeal": True}
        assert app["spec"]["destination"] == {
            "server": "https://kubernetes.default.svc",
            "namespace": f"auction-{env_name}",
        }
        sources = app["spec"]["sources"]
        assert len(sources) == 3
        assert sources[0]["chart"] == "app"
        assert sources[0]["helm"]["valueFiles"] == [
            "$values/deploy/values/base.yaml",
            f"$values/deploy/values/{env_name}.yaml",
        ]
        assert sources[1]["ref"] == "values"
        assert sources[2]["path"] == f"deploy/secrets/{env_name}"

    prod_app = objs[("Application", "auction-web-prod")]
    assert prod_app["spec"]["project"] == "auction-web-prod"
    assert "automated" not in prod_app["spec"]["syncPolicy"]
    assert prod_app["spec"]["destination"] == {
        "server": prod_cluster,
        "namespace": "auction-prod",
    }
    prod_sources = prod_app["spec"]["sources"]
    assert len(prod_sources) == 3
    assert prod_sources[1]["ref"] == "values"
    assert prod_sources[2]["path"] == "deploy/secrets/prod"


def test_project_bundle_omits_secrets_source_when_unset(tmp_path: Path) -> None:
    cfg = _valid_project(secrets_base_path=None)
    values_file = tmp_path / "no-secrets.yaml"
    values_file.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    _, docs = _render_bundle(values_file)
    objs = _by_kind_and_name(docs)
    for env_name in ("dev", "staging", "prod"):
        app = objs[("Application", f"auction-web-{env_name}")]
        assert len(app["spec"]["sources"]) == 2


def test_project_bundle_propagates_custom_preview_label_and_trims_secrets(
    tmp_path: Path,
) -> None:
    cfg = _valid_project(secrets_base_path="   ")
    cfg["repo"]["previewLabel"] = "deploy-preview"
    values_file = tmp_path / "custom-label.yaml"
    values_file.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    _, docs = _render_bundle(values_file)
    objs = _by_kind_and_name(docs)
    appset = objs[("ApplicationSet", "auction-web-previews")]
    assert appset["spec"]["generators"][0]["pullRequest"]["github"]["labels"] == ["deploy-preview"]
    assert (
        appset["spec"]["template"]["metadata"]["annotations"]["platform.pr-preview/label"]
        == "deploy-preview"
    )
    values_obj = appset["spec"]["template"]["spec"]["sources"][0]["helm"]["valuesObject"]
    assert values_obj["repo"]["label"] == "deploy-preview"
    assert values_obj["namespace"]["extraLabels"]["preview"] == "true"
    assert values_obj["namespace"]["extraAnnotations"]["platform.pr-preview/label"] == (
        "deploy-preview"
    )
    for env_name in ("dev", "staging", "prod"):
        app = objs[("Application", f"auction-web-{env_name}")]
        assert len(app["spec"]["sources"]) == 2


def test_validate_rejects_trailing_newlines_and_whitespace_paths() -> None:
    validator = _load_validator()

    cfg_ver = _valid_project()
    cfg_ver["chart"]["version"] = "2.0.0\n"
    assert any(
        "chart.version" in err
        for err in validator.validate_project_dict(cfg_ver, "projects/bad.yaml")
    )

    cfg_label = _valid_project()
    cfg_label["repo"]["previewLabel"] = "preview\n"
    assert any(
        "repo.previewLabel" in err
        for err in validator.validate_project_dict(cfg_label, "projects/bad.yaml")
    )

    cfg_name = _valid_project()
    cfg_name["name"] = "auction-web\n"
    assert any(
        "name" in err for err in validator.validate_project_dict(cfg_name, "projects/bad.yaml")
    )

    cfg_secrets = _valid_project(secrets_base_path="   ")
    assert any(
        "secretsBasePath" in err
        for err in validator.validate_project_dict(cfg_secrets, "projects/bad.yaml")
    )

    cfg_env_ver = _valid_project()
    cfg_env_ver["environments"]["staging"]["chartVersion"] = "2.0.0\n"
    assert any(
        "chartVersion" in err
        for err in validator.validate_project_dict(cfg_env_ver, "projects/bad.yaml")
    )

    cfg_prefix = _valid_project(namespace_prefix="auction\n")
    assert any(
        "namespacePrefix" in err
        for err in validator.validate_project_dict(cfg_prefix, "projects/bad.yaml")
    )

    cfg_tailnet = _valid_project()
    cfg_tailnet["tailnet"] = "tailnet-example.ts.net\n"
    assert any(
        "tailnet" in err
        for err in validator.validate_project_dict(cfg_tailnet, "projects/bad.yaml")
    )

    cfg_values = _valid_project()
    cfg_values["valuesBasePath"] = " deploy/values"
    assert any(
        "valuesBasePath" in err
        for err in validator.validate_project_dict(cfg_values, "projects/bad.yaml")
    )


def test_project_bundle_renders_only_explicitly_enabled_environments(tmp_path: Path) -> None:
    cfg = {
        "name": "partial-app",
        "repo": {
            "url": "https://github.com/Dungx2409/partial-app.git",
            "owner": "Dungx2409",
            "name": "partial-app",
            "defaultBranch": "main",
            "previewLabel": "preview",
        },
        "namespacePrefix": "partial",
        "tailnet": "tailnet-example.ts.net",
        "chart": {
            "repoURL": "ghcr.io/dungx2409/charts",
            "name": "app",
            "version": "2.0.0",
        },
        "valuesBasePath": "deploy/values",
        "environments": {
            "dev": {
                "enabled": True,
                "autoSync": True,
            },
        },
    }
    values_file = tmp_path / "partial-app.yaml"
    values_file.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    _, docs = _render_bundle(values_file)
    appsets = [doc["metadata"]["name"] for doc in docs if doc["kind"] == "ApplicationSet"]
    apps = [doc["metadata"]["name"] for doc in docs if doc["kind"] == "Application"]
    assert appsets == []
    assert apps == ["partial-app-dev"]


def test_project_bundle_renders_from_template_example() -> None:
    raw_yaml, docs = _render_bundle(TEMPLATE_PATH)
    assert "{{ .number }}" in raw_yaml
    assert "{{ .head_sha }}" in raw_yaml
    assert "{{ .head_short_sha }}" in raw_yaml
    kinds = [doc["kind"] for doc in docs]
    assert kinds.count("AppProject") == 2
    assert kinds.count("ApplicationSet") == 1
    assert kinds.count("Application") == 3


def test_applicationset_projects_watches_projects_dir() -> None:
    assert APPSET_PROJECTS_PATH.exists(), f"Missing {APPSET_PROJECTS_PATH}"
    appset = yaml.safe_load(APPSET_PROJECTS_PATH.read_text(encoding="utf-8"))
    assert appset["kind"] == "ApplicationSet"
    assert appset["metadata"]["name"] == "projects"
    assert appset["spec"]["goTemplate"] is True
    git_gen = appset["spec"]["generators"][0]["git"]
    assert git_gen["files"] == [{"path": "projects/*.yaml"}]
    sources = appset["spec"]["template"]["spec"]["sources"]
    assert len(sources) == 2
    assert sources[0]["path"] == "platform/argocd/project-bundle"
    assert sources[0]["helm"]["valueFiles"] == ["$projects/projects/{{ .path.filename }}"]
    assert sources[1]["ref"] == "projects"
