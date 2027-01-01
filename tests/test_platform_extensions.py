"""Validation tests for platform extensions: cloudflared, Sealed Secrets, and k3s registries."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CLOUDFLARED_DIR = REPO_ROOT / "platform" / "cloudflared"
SEALED_SECRETS_VALUES = REPO_ROOT / "platform" / "sealed-secrets" / "values.yaml"
SEALED_SECRETS_SCRIPT = REPO_ROOT / "platform" / "bootstrap" / "install-sealed-secrets.sh"
VERSIONS_DOC = REPO_ROOT / "docs" / "versions.md"
ANSIBLE_GROUP_VARS = REPO_ROOT / "ansible" / "group_vars" / "all.yml"
ANSIBLE_K3S_TASKS = REPO_ROOT / "ansible" / "roles" / "k3s" / "tasks" / "main.yml"
ANSIBLE_K3S_TEMPLATE = REPO_ROOT / "ansible" / "roles" / "k3s" / "templates" / "registries.yaml.j2"
K3S_ANSIBLE_TEMPLATE = (
    REPO_ROOT / "k3s-ansible" / "roles" / "common" / "templates" / "registries.yaml.j2"
)
K3S_ANSIBLE_MASTER_TASKS = REPO_ROOT / "k3s-ansible" / "roles" / "k3s_master" / "tasks" / "main.yml"
K3S_ANSIBLE_WORKER_TASKS = REPO_ROOT / "k3s-ansible" / "roles" / "k3s_worker" / "tasks" / "main.yml"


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


def _load_yaml_docs(path: Path) -> list[dict[str, Any]]:
    assert path.exists(), f"Missing manifest file: {path}"
    docs = [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]
    assert docs, f"Expected at least one YAML document in {path}"
    return docs


def test_cloudflared_manifests_hardened_and_valid() -> None:
    ns_path = CLOUDFLARED_DIR / "namespace.yaml"
    deploy_path = CLOUDFLARED_DIR / "deployment.yaml"
    netpol_path = CLOUDFLARED_DIR / "networkpolicy.yaml"

    ns_docs = _load_yaml_docs(ns_path)
    deploy_docs = _load_yaml_docs(deploy_path)
    netpol_docs = _load_yaml_docs(netpol_path)

    ns = next(doc for doc in ns_docs if doc["kind"] == "Namespace")
    assert ns["metadata"]["name"] == "cloudflared"
    ns_labels = ns["metadata"]["labels"]
    allowed_pss = {"baseline", "restricted"}
    assert ns_labels.get("pod-security.kubernetes.io/enforce") in allowed_pss
    assert ns_labels.get("pod-security.kubernetes.io/audit") in allowed_pss
    assert ns_labels.get("pod-security.kubernetes.io/warn") in allowed_pss

    deploy = next(doc for doc in deploy_docs if doc["kind"] == "Deployment")
    assert deploy["metadata"]["namespace"] == "cloudflared"
    assert deploy["spec"]["replicas"] == 2
    assert deploy["spec"]["selector"]["matchLabels"]["app.kubernetes.io/name"] == "cloudflared"

    pod_meta = deploy["spec"]["template"]["metadata"]
    assert pod_meta["labels"]["app.kubernetes.io/name"] == "cloudflared"

    pod_spec = deploy["spec"]["template"]["spec"]
    assert pod_spec["automountServiceAccountToken"] is False
    pod_sec = pod_spec["securityContext"]
    assert pod_sec["runAsNonRoot"] is True
    assert pod_sec["runAsUser"] == 65532
    assert pod_sec["seccompProfile"] == {"type": "RuntimeDefault"}

    containers = pod_spec["containers"]
    assert len(containers) == 1
    container = containers[0]
    image = container["image"]
    assert image.startswith("cloudflare/cloudflared:")
    assert ":latest" not in image
    assert re.fullmatch(r"^[^:@]+:[^:@]+@sha256:[0-9a-f]{64}$", image), (
        f"cloudflared image must be pinned by tag and sha256 digest, got {image!r}"
    )
    tag = image.split(":", 1)[1].split("@", 1)[0]
    assert re.fullmatch(r"^\d+\.\d+\.\d+$", tag), (
        f"cloudflared tag must be exact semver, got {tag!r}"
    )

    container_sec = container["securityContext"]
    assert container_sec["runAsNonRoot"] is True
    assert container_sec["runAsUser"] == 65532
    assert container_sec["readOnlyRootFilesystem"] is True
    assert container_sec["allowPrivilegeEscalation"] is False
    assert container_sec["capabilities"]["drop"] == ["ALL"]
    assert container_sec["seccompProfile"] == {"type": "RuntimeDefault"}

    env_by_name = {entry["name"]: entry for entry in container.get("env", [])}
    assert "TUNNEL_TOKEN" in env_by_name
    tunnel_token_env = env_by_name["TUNNEL_TOKEN"]
    assert "value" not in tunnel_token_env
    secret_ref = tunnel_token_env["valueFrom"]["secretKeyRef"]
    assert secret_ref["name"] == "cloudflared-tunnel-token"
    assert secret_ref["key"]

    assert container["resources"]["requests"]["cpu"]
    assert container["resources"]["requests"]["memory"]
    assert container["resources"]["limits"]["cpu"]
    assert container["resources"]["limits"]["memory"]

    readiness_http = container["readinessProbe"]["httpGet"]
    assert readiness_http["path"] == "/ready"
    assert readiness_http["port"] == "metrics"
    liveness = container["livenessProbe"]
    if "httpGet" in liveness:
        assert liveness["httpGet"]["path"] != "/ready"
        assert liveness["httpGet"]["path"] == "/metrics"
        assert liveness["httpGet"]["port"] == "metrics"
    else:
        assert liveness["tcpSocket"]["port"] == "metrics"

    versions_text = VERSIONS_DOC.read_text(encoding="utf-8")
    assert image in versions_text, f"cloudflared image {image!r} missing from docs/versions.md"

    default_deny = [
        doc
        for doc in netpol_docs
        if doc["kind"] == "NetworkPolicy"
        and doc["metadata"]["namespace"] == "cloudflared"
        and doc["spec"].get("podSelector") == {}
        and set(doc["spec"].get("policyTypes", [])) == {"Ingress", "Egress"}
        and "ingress" not in doc["spec"]
        and "egress" not in doc["spec"]
    ]
    assert len(default_deny) == 1, "Expected default-deny Ingress+Egress NetworkPolicy"

    egress_policies = [
        doc
        for doc in netpol_docs
        if doc["kind"] == "NetworkPolicy"
        and doc["metadata"]["namespace"] == "cloudflared"
        and doc["spec"].get("podSelector", {}).get("matchLabels", {}).get("app.kubernetes.io/name")
        == "cloudflared"
        and "Egress" in doc["spec"].get("policyTypes", [])
    ]
    assert len(egress_policies) == 1, "Expected allow-egress NetworkPolicy for cloudflared pods"
    egress_ports = {
        (port.get("protocol"), port.get("port"))
        for rule in egress_policies[0]["spec"].get("egress", [])
        for port in rule.get("ports", [])
    }
    assert ("UDP", 53) in egress_ports
    assert ("TCP", 53) in egress_ports
    assert ("TCP", 443) in egress_ports
    assert ("TCP", 7844) in egress_ports
    assert ("UDP", 7844) in egress_ports

    combined = "\n---\n".join(
        path.read_text(encoding="utf-8") for path in (ns_path, deploy_path, netpol_path)
    )
    proc = subprocess.run(
        _kubeconform_cmd(),
        input=combined,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"kubeconform failed:\n{proc.stdout}\n{proc.stderr}"


@pytest.mark.parametrize(
    ("task_file", "install_marker", "expected_src", "handler_file", "expected_service"),
    [
        (
            ANSIBLE_K3S_TASKS,
            "Install k3s server",
            "registries.yaml.j2",
            REPO_ROOT / "ansible" / "roles" / "k3s" / "handlers" / "main.yml",
            "k3s",
        ),
        (
            K3S_ANSIBLE_MASTER_TASKS,
            "Install K3s server",
            "{{ playbook_dir }}/roles/common/templates/registries.yaml.j2",
            REPO_ROOT / "k3s-ansible" / "roles" / "k3s_master" / "handlers" / "main.yml",
            "k3s",
        ),
        (
            K3S_ANSIBLE_WORKER_TASKS,
            "Install and join K3s agent",
            "{{ playbook_dir }}/roles/common/templates/registries.yaml.j2",
            REPO_ROOT / "k3s-ansible" / "roles" / "k3s_worker" / "handlers" / "main.yml",
            "k3s-agent",
        ),
    ],
)
def test_registries_yaml_ansible_tasks_secure(
    task_file: Path,
    install_marker: str,
    expected_src: str,
    handler_file: Path,
    expected_service: str,
) -> None:
    assert task_file.exists(), f"Missing Ansible task file: {task_file}"
    tasks = yaml.safe_load(task_file.read_text(encoding="utf-8"))
    assert isinstance(tasks, list)

    def _template_params(task: dict[str, Any]) -> dict[str, Any] | None:
        return task.get("ansible.builtin.template") or task.get("template")

    def _file_params(task: dict[str, Any]) -> dict[str, Any] | None:
        return task.get("ansible.builtin.file") or task.get("file")

    registry_task_indices = [
        idx
        for idx, task in enumerate(tasks)
        if isinstance(task, dict)
        and (_template_params(task) or {}).get("dest") == "/etc/rancher/k3s/registries.yaml"
    ]
    assert registry_task_indices, f"No registries.yaml template task found in {task_file}"

    dir_task_indices = [
        idx
        for idx, task in enumerate(tasks)
        if isinstance(task, dict)
        and (_file_params(task) or {}).get("path") == "/etc/rancher/k3s"
        and (_file_params(task) or {}).get("state") == "directory"
        and str((_file_params(task) or {}).get("mode")) == "0755"
    ]
    assert dir_task_indices, f"Missing /etc/rancher/k3s directory creation task in {task_file}"

    install_idx = next(
        idx for idx, task in enumerate(tasks) if install_marker in str(task.get("name", ""))
    )

    for idx in registry_task_indices:
        task = tasks[idx]
        params = _template_params(task)
        assert params is not None
        assert params.get("src") == expected_src
        assert params.get("mode") == "0600"
        assert params.get("owner") == "root"
        assert params.get("group") == "root"
        assert task.get("no_log") is True

        when_clause = task.get("when")
        when_text = (
            " ".join(str(item) for item in when_clause)
            if isinstance(when_clause, list)
            else str(when_clause or "")
        )
        assert "ghcr_pull_username" in when_text
        assert "ghcr_pull_token" in when_text
        assert min(dir_task_indices) < idx, "Directory /etc/rancher/k3s must be created first"
        assert idx < install_idx, "registries.yaml must be rendered before k3s install/start"

        assert handler_file.exists(), f"Missing handler file: {handler_file}"
        handlers = yaml.safe_load(handler_file.read_text(encoding="utf-8"))
        handlers_by_name = {h["name"]: h for h in handlers if isinstance(h, dict) and "name" in h}
        notify = task.get("notify")
        notify_names = [notify] if isinstance(notify, str) else list(notify or [])
        assert notify_names, f"registries.yaml task in {task_file} must notify restart handler"
        matched_services = []
        for handler_name in notify_names:
            assert handler_name in handlers_by_name, (
                f"Handler {handler_name!r} not found in {handler_file}"
            )
            handler_params = handlers_by_name[handler_name].get("ansible.builtin.systemd")
            assert handler_params is not None, (
                f"Handler {handler_name!r} must use ansible.builtin.systemd"
            )
            assert handler_params.get("state") == "restarted"
            assert handler_params.get("enabled") is True
            matched_services.append(handler_params.get("name"))
        assert expected_service in matched_services

    assert ANSIBLE_GROUP_VARS.exists()
    group_vars = yaml.safe_load(ANSIBLE_GROUP_VARS.read_text(encoding="utf-8"))
    assert group_vars.get("ghcr_pull_username") == ""
    assert group_vars.get("ghcr_pull_token") == ""

    for tpl_path in (ANSIBLE_K3S_TEMPLATE, K3S_ANSIBLE_TEMPLATE):
        assert tpl_path.exists(), f"Missing template: {tpl_path}"
        tpl_text = tpl_path.read_text(encoding="utf-8")
        assert '"ghcr.io"' in tpl_text
        assert "ghcr_pull_username" in tpl_text
        assert "ghcr_pull_token" in tpl_text
        assert "auth:" in tpl_text


def test_sealed_secrets_bootstrap_pinned() -> None:
    assert SEALED_SECRETS_SCRIPT.exists(), f"Missing script: {SEALED_SECRETS_SCRIPT}"
    assert os.access(SEALED_SECRETS_SCRIPT, os.X_OK), "Bootstrap script must be executable"
    script_text = SEALED_SECRETS_SCRIPT.read_text(encoding="utf-8")

    match = re.search(r'^CHART_VERSION="([^"]+)"', script_text, re.MULTILINE)
    assert match, "CHART_VERSION must be explicitly pinned in install-sealed-secrets.sh"
    chart_version = match.group(1)
    assert chart_version and chart_version != "latest"

    app_match = re.search(r'^APP_VERSION="([^"]+)"', script_text, re.MULTILINE)
    assert app_match, "APP_VERSION must be explicitly pinned in install-sealed-secrets.sh"
    app_version = app_match.group(1)

    versions_text = VERSIONS_DOC.read_text(encoding="utf-8")
    assert chart_version in versions_text, (
        f"Sealed Secrets chart {chart_version!r} not in docs/versions.md"
    )
    assert app_version in versions_text, (
        f"Sealed Secrets app {app_version!r} not in docs/versions.md"
    )
    assert "kubeseal" in versions_text
    assert "2025.4.0" in versions_text
    assert "v4.45.1" in versions_text

    assert "helm upgrade --install sealed-secrets sealed-secrets/sealed-secrets" in script_text
    assert "~/.config/pr-preview/dr-secrets/" in script_text

    assert SEALED_SECRETS_VALUES.exists(), f"Missing values file: {SEALED_SECRETS_VALUES}"
    values = yaml.safe_load(SEALED_SECRETS_VALUES.read_text(encoding="utf-8"))
    resources = values["resources"]
    assert resources["requests"]["cpu"]
    assert resources["requests"]["memory"]
    assert resources["limits"]["cpu"]
    assert resources["limits"]["memory"]
