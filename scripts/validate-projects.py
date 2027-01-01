#!/usr/bin/env python3
"""Validate multi-project registry descriptors in projects/ and dry-run render project-bundle."""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

RESERVED_PREFIXES = frozenset(
    {
        "preview",
        "pr",
        "shared",
        "argocd",
        "kube-system",
        "tailscale",
        "cloudflared",
        "monitoring",
    }
)
RESERVED_PREFIX_WILDCARDS = ("preview-", "pr-")
KNOWN_ENVIRONMENTS = frozenset({"preview", "dev", "staging", "prod"})
MANAGED_ENVIRONMENTS = ("dev", "staging", "prod")

DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
GITHUB_URL_RE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)\.git$")
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _has_edge_whitespace(value: str) -> bool:
    return value != value.strip()


def _is_safe_relative_path(value: str) -> bool:
    if not value or _has_edge_whitespace(value) or "\n" in value or "\r" in value:
        return False
    if value.startswith("/"):
        return False
    return ".." not in Path(value).parts


def _validate_repo(repo: Any, path: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(repo, dict):
        return [f"{path}: 'repo' must be a mapping."]

    for field in ("url", "owner", "name", "defaultBranch", "previewLabel"):
        val = repo.get(field)
        if not _is_non_empty_str(val):
            errors.append(f"{path}: 'repo.{field}' must be a non-empty string.")
        elif _has_edge_whitespace(val) or "\n" in val or "\r" in val:
            errors.append(
                f"{path}: 'repo.{field}' must not contain leading/trailing whitespace or "
                f"newlines, got {val!r}."
            )

    url = repo.get("url")
    owner = repo.get("owner")
    repo_name = repo.get("name")
    if isinstance(url, str) and url.strip():
        match = GITHUB_URL_RE.fullmatch(url)
        if not match:
            errors.append(
                f"{path}: 'repo.url' must match https://github.com/<owner>/<repo>.git, got {url!r}."
            )
        else:
            url_owner, url_repo = match.group(1), match.group(2)
            if _is_non_empty_str(owner) and owner.strip().lower() != url_owner.lower():
                errors.append(
                    f"{path}: 'repo.owner' ({owner!r}) does not match repo.url owner "
                    f"({url_owner!r})."
                )
            if _is_non_empty_str(repo_name) and repo_name.strip().lower() != url_repo.lower():
                errors.append(
                    f"{path}: 'repo.name' ({repo_name!r}) does not match repo.url repo "
                    f"({url_repo!r})."
                )

    for field in ("owner", "name"):
        val = repo.get(field)
        if _is_non_empty_str(val) and any(ch == "/" or ch.isspace() for ch in val):
            errors.append(f"{path}: 'repo.{field}' must not contain '/' or whitespace.")

    return errors


def _validate_chart(chart: Any, path: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(chart, dict):
        return [f"{path}: 'chart' must be a mapping."]

    for field in ("repoURL", "name"):
        val = chart.get(field)
        if not _is_non_empty_str(val) or any(ch.isspace() for ch in val):
            errors.append(f"{path}: 'chart.{field}' must be a non-empty string without whitespace.")

    version = chart.get("version")
    if not isinstance(version, str) or not SEMVER_RE.fullmatch(version):
        errors.append(
            f"{path}: 'chart.version' must be exact SemVer (X.Y.Z, never 'latest'), "
            f"got {version!r}."
        )
    return errors


def _validate_environments(environments: Any, path: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(environments, dict) or not environments:
        return [f"{path}: 'environments' must be a non-empty mapping."]

    for env_name, env_cfg in environments.items():
        if env_name not in KNOWN_ENVIRONMENTS:
            errors.append(
                f"{path}: unknown environment {env_name!r} (allowed: {sorted(KNOWN_ENVIRONMENTS)})."
            )
            continue
        if not isinstance(env_cfg, dict):
            errors.append(f"{path}: 'environments.{env_name}' must be a mapping.")
            continue

        if env_name == "preview":
            if "enabled" in env_cfg and not isinstance(env_cfg["enabled"], bool):
                errors.append(f"{path}: 'environments.preview.enabled' must be a boolean.")
            cluster = env_cfg.get("cluster")
            if cluster is not None and (
                not isinstance(cluster, str)
                or any(ch.isspace() for ch in cluster)
                or not cluster.startswith("https://")
            ):
                errors.append(
                    f"{path}: 'environments.preview.cluster' must be an https:// URL, "
                    f"got {cluster!r}."
                )
            continue

        if env_name in MANAGED_ENVIRONMENTS:
            enabled = env_cfg.get("enabled")
            if not isinstance(enabled, bool):
                errors.append(f"{path}: 'environments.{env_name}.enabled' must be a boolean.")

            cluster = env_cfg.get("cluster")
            if (
                not isinstance(cluster, str)
                or any(ch.isspace() for ch in cluster)
                or not cluster.startswith("https://")
            ):
                errors.append(
                    f"{path}: 'environments.{env_name}.cluster' must be an https:// URL, "
                    f"got {cluster!r}."
                )

            auto_sync = env_cfg.get("autoSync")
            if not isinstance(auto_sync, bool):
                errors.append(f"{path}: 'environments.{env_name}.autoSync' must be a boolean.")
            elif env_name == "prod" and auto_sync:
                errors.append(
                    f"{path}: 'environments.prod.autoSync' must be false (prod requires "
                    "manual sync)."
                )

            chart_version = env_cfg.get("chartVersion")
            if not isinstance(chart_version, str) or not SEMVER_RE.fullmatch(chart_version):
                errors.append(
                    f"{path}: 'environments.{env_name}.chartVersion' must be exact SemVer "
                    f"(X.Y.Z, never 'latest'), got {chart_version!r}."
                )

    return errors


def validate_project_dict(cfg: dict[str, Any], path: str) -> list[str]:
    """Validate a single parsed project descriptor mapping."""
    if not isinstance(cfg, dict):
        return [f"{path}: project descriptor must be a YAML mapping."]

    errors: list[str] = []

    name = cfg.get("name")
    if not isinstance(name, str) or not DNS_LABEL_RE.fullmatch(name):
        errors.append(
            f"{path}: 'name' must be a lowercase DNS label (^[a-z0-9](?:[a-z0-9-]{{0,61}}"
            f"[a-z0-9])?$), got {name!r}."
        )

    prefix = cfg.get("namespacePrefix")
    if not isinstance(prefix, str) or not DNS_LABEL_RE.fullmatch(prefix):
        errors.append(f"{path}: 'namespacePrefix' must be a lowercase DNS label, got {prefix!r}.")
    elif prefix in RESERVED_PREFIXES or prefix.startswith(RESERVED_PREFIX_WILDCARDS):
        errors.append(
            f"{path}: 'namespacePrefix' value {prefix!r} is reserved (or collides with "
            "legacy preview-*/pr-* wildcards) and cannot be used."
        )

    tailnet = cfg.get("tailnet")
    if not isinstance(tailnet, str) or not HOSTNAME_RE.fullmatch(tailnet):
        errors.append(f"{path}: 'tailnet' must be a valid hostname, got {tailnet!r}.")

    values_base_path = cfg.get("valuesBasePath")
    if not isinstance(values_base_path, str) or not _is_safe_relative_path(values_base_path):
        errors.append(
            f"{path}: 'valuesBasePath' must be a non-empty relative path without '..', "
            f"got {values_base_path!r}."
        )

    if "secretsBasePath" in cfg and cfg["secretsBasePath"] is not None:
        secrets_base_path = cfg["secretsBasePath"]
        if not isinstance(secrets_base_path, str):
            errors.append(f"{path}: 'secretsBasePath' must be a string.")
        elif secrets_base_path != "" and not _is_safe_relative_path(secrets_base_path):
            errors.append(
                f"{path}: 'secretsBasePath' must be a relative path without '..' or "
                f"surrounding whitespace, got {secrets_base_path!r}."
            )

    errors.extend(_validate_repo(cfg.get("repo"), path))
    errors.extend(_validate_chart(cfg.get("chart"), path))
    errors.extend(_validate_environments(cfg.get("environments"), path))
    return errors


def validate_projects_dir(projects_dir: Path) -> list[str]:
    """Validate all *.yaml project descriptors in projects_dir, including uniqueness checks."""
    if not projects_dir.exists() or not projects_dir.is_dir():
        return [f"Projects directory not found: {projects_dir}"]

    errors: list[str] = []
    seen_names: dict[str, str] = {}
    seen_prefixes: dict[str, str] = {}

    for yaml_path in sorted(projects_dir.glob("*.yaml")):
        label = str(yaml_path)
        try:
            cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            errors.append(f"{label}: invalid YAML: {exc}")
            continue

        file_errors = validate_project_dict(cfg, label)
        errors.extend(file_errors)

        if not isinstance(cfg, dict):
            continue

        name = cfg.get("name")
        if isinstance(name, str) and name:
            if name in seen_names:
                errors.append(
                    f"{label}: duplicate 'name' {name!r} (already defined in {seen_names[name]})."
                )
            else:
                seen_names[name] = label

        prefix = cfg.get("namespacePrefix")
        if isinstance(prefix, str) and prefix:
            if prefix in seen_prefixes:
                errors.append(
                    f"{label}: duplicate 'namespacePrefix' {prefix!r} "
                    f"(already defined in {seen_prefixes[prefix]})."
                )
            else:
                for existing_prefix, existing_label in seen_prefixes.items():
                    if (
                        prefix == f"{existing_prefix}-pr"
                        or prefix.startswith(f"{existing_prefix}-pr-")
                        or existing_prefix == f"{prefix}-pr"
                        or existing_prefix.startswith(f"{prefix}-pr-")
                    ):
                        errors.append(
                            f"{label}: 'namespacePrefix' {prefix!r} overlaps with "
                            f"wildcard '<prefix>-pr-*' of {existing_prefix!r} "
                            f"(defined in {existing_label})."
                        )
                seen_prefixes[prefix] = label

    return errors


def _helm_dry_run(projects_dir: Path, chart_dir: Path) -> list[str]:
    helm_bin = shutil.which("helm")
    if not helm_bin:
        return ["'helm' binary is required for project-bundle dry-run validation."]

    if not chart_dir.exists():
        return [f"project-bundle chart directory not found: {chart_dir}"]

    targets = sorted(projects_dir.glob("*.yaml"))
    if not targets:
        example_path = projects_dir / "_template.yaml.example"
        if example_path.exists():
            targets = [example_path]

    errors: list[str] = []
    for target in targets:
        proc = subprocess.run(
            [helm_bin, "template", "validate-projects", str(chart_dir), "-f", str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip()
            errors.append(f"{target}: helm template failed: {detail}")
    return errors


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Validate multi-project descriptors and project-bundle Helm rendering."
    )
    parser.add_argument(
        "--projects-dir",
        type=Path,
        default=repo_root / "projects",
        help="Directory containing project descriptor *.yaml files (default: projects/).",
    )
    parser.add_argument(
        "--skip-helm",
        action="store_true",
        help="Skip helm template dry-run rendering against platform/argocd/project-bundle.",
    )
    args = parser.parse_args()

    projects_dir = args.projects_dir.resolve()
    chart_dir = repo_root / "platform" / "argocd" / "project-bundle"

    errors = validate_projects_dir(projects_dir)
    if not args.skip_helm:
        errors.extend(_helm_dry_run(projects_dir, chart_dir))

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    yaml_count = len(list(projects_dir.glob("*.yaml")))
    if yaml_count:
        print(f"✓ Validated {yaml_count} project descriptor(s) in {projects_dir}.")
    else:
        checked = "schema only" if args.skip_helm else "including _template.yaml.example dry-run"
        print(f"✓ No active projects/*.yaml files in {projects_dir} ({checked}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
