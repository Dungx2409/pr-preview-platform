"""Contract and security tests for OCI chart publisher and v2 reusable workflows."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ONBOARDING_V2 = REPO_ROOT / "docs" / "onboarding-v2.md"

PUBLISH_CHART = "publish-chart.yml"
REUSABLE_MANIFEST_CHECK = "reusable-manifest-check.yml"
REUSABLE_PREVIEW = "reusable-preview.yml"
REUSABLE_PREVIEW_CLEANUP = "reusable-preview-cleanup.yml"
REUSABLE_BUILD_PROMOTE_DEV = "reusable-build-promote-dev.yml"
REUSABLE_PROMOTE_ENV = "reusable-promote-env.yml"

REUSABLE_WORKFLOWS = [
    REUSABLE_MANIFEST_CHECK,
    REUSABLE_PREVIEW,
    REUSABLE_PREVIEW_CLEANUP,
    REUSABLE_BUILD_PROMOTE_DEV,
    REUSABLE_PROMOTE_ENV,
]
ALL_V2_WORKFLOWS = [PUBLISH_CHART, *REUSABLE_WORKFLOWS]

SHA_PIN_RE = re.compile(r"^[^@]+@[0-9a-f]{40}$")
DOCKER_BUILD_RE = re.compile(r"\bdocker\s+build\b")
FORK_GUARD = "github.event.pull_request.head.repo.full_name == github.repository"


def _load_workflow(filename: str) -> dict[str, Any]:
    path = WORKFLOWS_DIR / filename
    assert path.exists(), f"Missing workflow file: {path}"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"Expected YAML mapping in {path}"
    return data


def _read_workflow_text(filename: str) -> str:
    path = WORKFLOWS_DIR / filename
    assert path.exists(), f"Missing workflow file: {path}"
    return path.read_text(encoding="utf-8")


def _iter_steps(wf: dict[str, Any]) -> list[tuple[str, int, dict[str, Any]]]:
    steps: list[tuple[str, int, dict[str, Any]]] = []
    for job_name, job in (wf.get("jobs") or {}).items():
        for idx, step in enumerate(job.get("steps") or []):
            steps.append((job_name, idx, step))
    return steps


def _get_on(wf: dict[str, Any]) -> dict[str, Any]:
    # Support both quoted "on" and YAML 1.1 unquoted boolean key True.
    if "on" in wf:
        return wf["on"]
    if True in wf:
        return wf[True]
    raise AssertionError("Workflow missing 'on' trigger block")


def test_all_actions_pinned_to_40char_sha() -> None:
    found_uses = 0
    for filename in ALL_V2_WORKFLOWS:
        wf = _load_workflow(filename)
        for job_name, idx, step in _iter_steps(wf):
            uses = step.get("uses")
            if uses is not None:
                found_uses += 1
                assert SHA_PIN_RE.match(uses), (
                    f"{filename} job '{job_name}' step {idx} uses unpinned action: {uses!r}"
                )
    assert found_uses >= 15, f"Expected at least 15 pinned action references, found {found_uses}"


def test_no_sed_yaml_mutations_uses_yq() -> None:
    for filename in ALL_V2_WORKFLOWS:
        text = _read_workflow_text(filename)
        assert "sed -i" not in text, f"{filename} must not use 'sed -i' for mutations"

    for filename in (REUSABLE_BUILD_PROMOTE_DEV, REUSABLE_PROMOTE_ENV):
        text = _read_workflow_text(filename)
        assert "v4.45.1" in text, f"{filename} must pin yq v4.45.1"
        assert "yq -i" in text or "yq eval -i" in text, f"{filename} must mutate YAML files via yq"


def test_no_direct_expression_interpolation_in_run_blocks() -> None:
    for filename in ALL_V2_WORKFLOWS:
        wf = _load_workflow(filename)
        for job_name, idx, step in _iter_steps(wf):
            run_cmd = step.get("run")
            if run_cmd is not None:
                assert "${{" not in run_cmd, (
                    f"{filename} job '{job_name}' step {idx} interpolates expressions inside run:; "
                    "pass values through env: instead"
                )


def test_reusable_workflow_call_triggers_and_least_privilege() -> None:
    expected_inputs: dict[str, set[str]] = {
        REUSABLE_MANIFEST_CHECK: {
            "chart_registry",
            "chart_name",
            "chart_version",
            "values_dir",
            "overlays",
            "run_gitleaks",
        },
        REUSABLE_PREVIEW: {
            "values_file",
            "ns_prefix",
            "tailnet_name",
            "preview_label",
        },
        REUSABLE_PREVIEW_CLEANUP: {
            "values_file",
            "ns_prefix",
            "preview_label",
        },
        REUSABLE_BUILD_PROMOTE_DEV: {
            "base_values_file",
            "dev_values_file",
            "base_branch",
        },
        REUSABLE_PROMOTE_ENV: {
            "source_values_file",
            "target_values_file",
            "target_environment",
            "base_branch",
            "release_ref",
        },
    }

    for filename in REUSABLE_WORKFLOWS:
        wf = _load_workflow(filename)
        on_block = _get_on(wf)
        assert "workflow_call" in on_block, f"{filename} must trigger on workflow_call"
        wf_call = on_block["workflow_call"]
        inputs = wf_call.get("inputs") or {}
        assert expected_inputs[filename].issubset(inputs.keys()), (
            f"{filename} missing expected inputs: {expected_inputs[filename] - set(inputs.keys())}"
        )

        top_perms = wf.get("permissions")
        assert isinstance(top_perms, dict) and top_perms, (
            f"{filename} must declare explicit top-level permissions"
        )
        assert top_perms == {"contents": "read"}, (
            f"{filename} top-level permissions should be least-privilege contents: read"
        )

        jobs = wf.get("jobs") or {}
        assert jobs, f"{filename} must define at least one job"
        for job_name, job in jobs.items():
            assert isinstance(job.get("permissions"), dict) and job["permissions"], (
                f"{filename} job '{job_name}' must declare explicit permissions"
            )
            assert isinstance(job.get("timeout-minutes"), int), (
                f"{filename} job '{job_name}' must set timeout-minutes"
            )

    for filename in (REUSABLE_BUILD_PROMOTE_DEV, REUSABLE_PROMOTE_ENV):
        wf = _load_workflow(filename)
        secrets = (_get_on(wf)["workflow_call"]).get("secrets") or {}
        assert "GITOPS_PR_TOKEN" in secrets, f"{filename} must declare secrets.GITOPS_PR_TOKEN"
        assert secrets["GITOPS_PR_TOKEN"].get("required") is True, (
            f"{filename} must mark secrets.GITOPS_PR_TOKEN as required: true"
        )


def test_preview_blocks_forks_and_cleanup_uses_image_basename() -> None:
    preview_wf = _load_workflow(REUSABLE_PREVIEW)
    for job_name, job in preview_wf["jobs"].items():
        job_if = str(job.get("if", ""))
        assert FORK_GUARD in job_if, f"{REUSABLE_PREVIEW} job '{job_name}' must block fork PRs"

    preview_text = _read_workflow_text(REUSABLE_PREVIEW)
    assert "cut -c1-8" in preview_text, (
        "reusable-preview.yml must use 8-char short SHA matching Argo CD head_short_sha"
    )
    assert "${NS_PREFIX}-pr-${PR_NUMBER}" in preview_text, (
        "reusable-preview.yml must align preview env/URL with project-bundle <prefix>-pr-<number>"
    )

    build_steps = preview_wf["jobs"]["build-preview"]["steps"]
    build_idx = next(
        i for i, s in enumerate(build_steps) if "build-push-action" in str(s.get("uses", ""))
    )
    trivy_idx = next(
        i for i, s in enumerate(build_steps) if "trivy-action" in str(s.get("uses", ""))
    )
    push_idx = next(i for i, s in enumerate(build_steps) if "docker push" in str(s.get("run", "")))
    assert build_idx < trivy_idx < push_idx, (
        "reusable-preview.yml must build locally, scan with Trivy, and only then push"
    )
    build_with = build_steps[build_idx].get("with") or {}
    assert build_with.get("load") is True and build_with.get("push") is False
    trivy_with = build_steps[trivy_idx].get("with") or {}
    assert trivy_with.get("exit-code") == "1"
    assert trivy_with.get("ignore-unfixed") is True
    assert trivy_with.get("severity") == "CRITICAL,HIGH"

    cleanup_wf = _load_workflow(REUSABLE_PREVIEW_CLEANUP)
    for job_name, job in cleanup_wf["jobs"].items():
        job_if = str(job.get("if", ""))
        assert FORK_GUARD in job_if, (
            f"{REUSABLE_PREVIEW_CLEANUP} job '{job_name}' must block fork PRs"
        )

    cleanup_steps = cleanup_wf["jobs"]["teardown-preview"]["steps"]
    delete_step = next(s for s in cleanup_steps if "packages/container/" in str(s.get("run", "")))
    delete_run = delete_step["run"]
    assert ".[].name" not in delete_run, (
        "reusable-preview-cleanup.yml must NEVER derive GHCR package name from .[].name"
    )
    assert ".[].image" in delete_run and "basename" in delete_run, (
        "reusable-preview-cleanup.yml must derive GHCR package name from image basename"
    )


def test_build_promote_dev_scan_before_push_and_imagetools_digest() -> None:
    wf = _load_workflow(REUSABLE_BUILD_PROMOTE_DEV)
    build_steps = wf["jobs"]["build-and-push"]["steps"]
    build_idx = next(
        i for i, s in enumerate(build_steps) if "build-push-action" in str(s.get("uses", ""))
    )
    trivy_idx = next(
        i for i, s in enumerate(build_steps) if "trivy-action" in str(s.get("uses", ""))
    )
    push_idx = next(i for i, s in enumerate(build_steps) if "docker push" in str(s.get("run", "")))
    assert build_idx < trivy_idx < push_idx, (
        "reusable-build-promote-dev.yml must build locally, scan with Trivy, and only then push"
    )
    build_with = build_steps[build_idx].get("with") or {}
    assert build_with.get("load") is True and build_with.get("push") is False
    trivy_with = build_steps[trivy_idx].get("with") or {}
    assert trivy_with.get("exit-code") == "1"
    assert trivy_with.get("ignore-unfixed") is True
    assert trivy_with.get("severity") == "CRITICAL,HIGH"

    pr_job = wf["jobs"]["open-dev-pr"]
    assert pr_job["permissions"] == {"contents": "read", "packages": "read"}
    pr_text = yaml.safe_dump(pr_job)
    assert "docker buildx imagetools inspect" in pr_text
    assert "secrets.GITOPS_PR_TOKEN" in pr_text
    assert "gitSha" in pr_text

    commit_step = next(s for s in pr_job["steps"] if "--force-with-lease" in str(s.get("run", "")))
    commit_run = commit_step["run"]
    assert commit_run.index('git fetch origin "$BRANCH_NAME"') < commit_run.index(
        "--force-with-lease"
    ), "reusable-build-promote-dev.yml must fetch origin branch before --force-with-lease"
    assert '--force-with-lease="${BRANCH_NAME}:${REMOTE_SHA}"' in commit_run


def test_promote_env_zero_rebuild_and_digest_verification() -> None:
    wf = _load_workflow(REUSABLE_PROMOTE_ENV)
    text = _read_workflow_text(REUSABLE_PROMOTE_ENV)

    assert "build-push-action" not in text, (
        "reusable-promote-env.yml must never invoke build-push-action"
    )
    assert not DOCKER_BUILD_RE.search(text), (
        "reusable-promote-env.yml must contain zero 'docker build' invocations"
    )
    assert "docker buildx imagetools inspect" in text, (
        "reusable-promote-env.yml must verify digests via docker buildx imagetools inspect"
    )
    assert "secrets.GITOPS_PR_TOKEN" in text

    promote_job = wf["jobs"]["promote-env"]
    assert promote_job.get("environment") == "${{ inputs.target_environment }}", (
        "reusable-promote-env.yml must bind environment: ${{ inputs.target_environment }}"
    )
    assert promote_job["permissions"] == {"contents": "read", "packages": "read"}

    commit_step = next(
        s for s in promote_job["steps"] if "--force-with-lease" in str(s.get("run", ""))
    )
    commit_run = commit_step["run"]
    assert commit_run.index('git fetch origin "$BRANCH_NAME"') < commit_run.index(
        "--force-with-lease"
    ), "reusable-promote-env.yml must fetch origin branch before --force-with-lease"
    assert '--force-with-lease="${BRANCH_NAME}:${REMOTE_SHA}"' in commit_run


def test_publish_chart_runs_golden_and_kubeconform_before_push() -> None:
    wf = _load_workflow(PUBLISH_CHART)
    on_block = _get_on(wf)
    assert "chart-v*" in (on_block.get("push", {}).get("tags") or [])
    assert "workflow_dispatch" in on_block
    assert wf.get("permissions") == {"contents": "read"}

    steps = wf["jobs"]["publish-chart"]["steps"]
    lint_idx = next(i for i, s in enumerate(steps) if "helm lint" in str(s.get("run", "")))
    golden_idx = next(i for i, s in enumerate(steps) if "golden-check.sh" in str(s.get("run", "")))
    kc_idx = next(i for i, s in enumerate(steps) if "kubeconform" in str(s.get("run", "")))
    pkg_idx = next(i for i, s in enumerate(steps) if "helm package" in str(s.get("run", "")))
    push_idx = next(i for i, s in enumerate(steps) if "helm push" in str(s.get("run", "")))

    assert max(lint_idx, golden_idx, kc_idx) < pkg_idx < push_idx, (
        "publish-chart.yml must run helm lint, golden-check.sh, and kubeconform "
        "before helm package and helm push"
    )
    text = _read_workflow_text(PUBLISH_CHART)
    assert "oci://ghcr.io/${{ github.repository_owner }}/charts" in text
    assert "v3.22.1" in text
    assert "0.6.7" in text


def test_reusable_manifest_check_contract_and_pinned_tools() -> None:
    wf = _load_workflow(REUSABLE_MANIFEST_CHECK)
    assert wf["jobs"]["manifest-check"]["permissions"] == {
        "contents": "read",
        "packages": "read",
    }
    text = _read_workflow_text(REUSABLE_MANIFEST_CHECK)
    for pinned in ("8.27.2", "1.38.0", "v3.22.1", "0.6.7", "v4.45.1"):
        assert pinned in text, f"{REUSABLE_MANIFEST_CHECK} must pin tool version {pinned}"
    assert "gitleaks detect" in text
    assert "yamllint" in text
    assert "helm registry login ghcr.io" in text
    assert "helm pull" in text
    assert "helm registry logout ghcr.io" in text
    pull_step = next(s for _, _, s in _iter_steps(wf) if "helm pull" in str(s.get("run", "")))
    pull_run = pull_step["run"]
    assert pull_run.index("helm pull") < pull_run.index("helm registry logout ghcr.io")
    assert "kubeconform -summary -strict" in text
    assert "base.yaml" in text


@pytest.mark.parametrize(
    "needle",
    [
        "Dockerfile",
        "deploy/values",
        "kubeseal",
        "argocd.argoproj.io/sync-wave",
        '"-2"',
        ".github/workflows",
        "projects/",
        "GITOPS_PR_TOKEN",
        "Public",
        "packages: read",
    ],
)
def test_onboarding_v2_doc_covers_five_steps(needle: str) -> None:
    assert ONBOARDING_V2.exists(), f"Missing {ONBOARDING_V2}"
    content = ONBOARDING_V2.read_text(encoding="utf-8")
    assert needle in content, f"Expected {needle!r} in docs/onboarding-v2.md"
