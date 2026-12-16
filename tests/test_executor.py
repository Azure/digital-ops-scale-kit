"""Unit tests for the Site Ops executor module.

Tests cover:
- Azure CLI command execution
- Kubectl command execution
- Parameter file generation
- File validation for kubectl
- Dry-run mode behavior
"""

import io
import json
import logging
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from siteops import __version__, process_supervision
from siteops.diagnostics import (
    ARC_PROXY_EXIT_UNCONFIRMED,
    ARC_PROXY_STOP_FORCED,
    OTHER_FAILURE,
    REGISTRY,
    public_document,
    recording_warnings,
)
from siteops.executor import (
    _ARC_PROXY_PORT_IN_USE_PATTERN,
    _ARC_PROXY_PROBE_READINESS_MIN_BUDGET_S,
    ARC_PROXY_MAX_PORT_RETRIES,
    ARC_PROXY_MAX_SLOTS,
    ARC_PROXY_PORT_BASE,
    ARC_PROXY_PORT_SPACING,
    ARC_PROXY_STARTUP_WAIT,
    AZURE_CLI_EXTENSION_PROBE_TIMEOUT_SECONDS,
    DEFAULT_AZ_TIMEOUT_SECONDS,
    DEFAULT_DEPLOYMENT_SUBMIT_TIMEOUT_SECONDS,
    DEFAULT_KUBECTL_TIMEOUT_SECONDS,
    ENGINE_TIMEOUT_SENTINEL,
    HTTPS_URL_PATTERN,
    AzCliExecutor,
    AzureCliExtensionProbe,
    AzureCliExtensionStatus,
    DeploymentResult,
    ExecutionSettingError,
    KubectlResult,
    ToolCallResult,
    UnconfirmedCompletion,
    _allocate_arc_port_slot,
    _allocated_arc_port_slots,
    _arc_port_lock,
    _arc_proxy_port_open,
    _arc_proxy_timeout_message,
    _compute_probe_phase_budget,
    _probe_arc_proxy_ready,
    _ProxyOutputDrainer,
    _release_arc_port_slot,
    _stop_arc_proxy,
    probe_azure_cli_extension,
)
from siteops.runtime import TEMP_DIR_ENV, RuntimePathError, RuntimePaths
from siteops.user_agent import azure_cli_run
from tests.process_doubles import PosixLauncher, PosixSystem, StubbornProcess
from tests.process_doubles import supervised_process_doubles as supervised_process_doubles


@pytest.fixture(autouse=True)
def engine_temp_root(tmp_path_factory, monkeypatch):
    """Keep engine scratch inside the pytest temp tree.

    The executor allocates its scratch under the engine temp root, which
    defaults to the system temp directory. A test that does not call `close()`
    would leave a directory there, so every test in this module gets its own
    root that pytest removes. Tests that assert on the default resolution use
    `RuntimePaths` directly instead (see `tests/test_runtime.py`).
    """
    root = tmp_path_factory.mktemp("engine-temp")
    monkeypatch.setenv(TEMP_DIR_ENV, str(root))
    return root


def relative_tree(root: Path) -> set[str]:
    """Every path under `root`, relative and sorted, for before/after diffs."""
    return {str(entry.relative_to(root)) for entry in root.rglob("*")}



class TestDeploymentResult:
    """Tests for the DeploymentResult dataclass."""

    def test_successful_result(self):
        result = DeploymentResult(
            success=True,
            step_name="deploy-storage",
            site_name="dev-eastus",
            deployment_name="myapp-dev-20260102",
            outputs={"storageId": {"value": "storage-123", "type": "String"}},
        )
        assert result.success is True
        assert result.error is None
        assert "storageId" in result.outputs

    def test_failed_result(self):
        result = DeploymentResult(
            success=False,
            step_name="deploy-storage",
            site_name="dev-eastus",
            deployment_name="myapp-dev-20260102",
            error="Resource group not found",
        )
        assert result.success is False
        assert result.error == "Resource group not found"

    def test_outputs_defaults_to_empty_dict(self):
        result = DeploymentResult(
            success=True,
            step_name="test",
            site_name="site",
            deployment_name="deploy",
        )
        assert result.outputs == {}


class TestKubectlResult:
    """Tests for the KubectlResult dataclass."""

    def test_successful_result(self):
        result = KubectlResult(
            success=True,
            step_name="apply-config",
            site_name="dev-eastus",
        )
        assert result.success is True
        assert result.error is None

    def test_failed_result(self):
        result = KubectlResult(
            success=False,
            step_name="apply-config",
            site_name="dev-eastus",
            error="connection refused",
        )
        assert result.success is False
        assert "connection refused" in result.error


class TestHttpsUrlPattern:
    """Tests for the HTTPS URL validation pattern."""

    @pytest.mark.parametrize(
        "url",
        [
            "https://example.com/config.yaml",
            "HTTPS://EXAMPLE.COM/CONFIG.YAML",
            "https://raw.githubusercontent.com/org/repo/main/file.yaml",
        ],
    )
    def test_valid_https_urls(self, url):
        assert HTTPS_URL_PATTERN.match(url) is not None

    @pytest.mark.parametrize(
        "url",
        [
            "http://example.com/config.yaml",
            "ftp://example.com/config.yaml",
            "file:///path/to/file.yaml",
            "/local/path/file.yaml",
            "relative/path.yaml",
        ],
    )
    def test_invalid_urls(self, url):
        assert HTTPS_URL_PATTERN.match(url) is None


class TestAzCliExecutor:
    """Tests for the AzCliExecutor class."""

    def test_init(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)
        assert executor.workspace == tmp_workspace
        assert executor.dry_run is False

    def test_init_dry_run(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace, dry_run=True)
        assert executor.dry_run is True

    def test_scratch_dir_is_private_and_outside_the_workspace(
        self, tmp_workspace, engine_temp_root
    ):
        executor = AzCliExecutor(workspace=tmp_workspace)
        try:
            scratch = executor.tmp_dir

            assert scratch.exists()
            assert scratch.parent == engine_temp_root
            assert not (tmp_workspace / ".siteops").exists()
        finally:
            executor.close()

    def test_scratch_dir_cached(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)
        try:
            first = executor.tmp_dir
            second = executor.tmp_dir

            assert first is second
        finally:
            executor.close()

    def test_kubectl_path_cached(self, tmp_workspace):
        """Test that kubectl_path property lazy-caches shutil.which result."""
        executor = AzCliExecutor(workspace=tmp_workspace)

        with patch("shutil.which", return_value="/usr/local/bin/kubectl") as mock_which:
            path1 = executor.kubectl_path
            path2 = executor.kubectl_path

        assert path1 == "/usr/local/bin/kubectl"
        assert path2 == "/usr/local/bin/kubectl"
        # Should only call shutil.which once (cached)
        mock_which.assert_called_once_with("kubectl")

    def test_bind_tool_paths_bypasses_lazy_lookup(
        self,
        tmp_workspace,
        tmp_path,
    ):
        executor = AzCliExecutor(workspace=tmp_workspace)
        az_path = tmp_path / "tools" / "az.exe"
        kubectl_path = tmp_path / "tools" / "kubectl.exe"

        executor.bind_tool_paths(
            azure_cli=az_path,
            kubectl=kubectl_path,
        )

        with patch("siteops.executor.shutil.which") as mock_which:
            assert executor.az_path == str(az_path.resolve())
            assert executor.kubectl_path == str(kubectl_path.resolve())

        mock_which.assert_not_called()

    def test_rebinding_missing_tools_does_not_reuse_prior_paths(
        self,
        tmp_workspace,
        tmp_path,
    ):
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor.bind_tool_paths(
            azure_cli=tmp_path / "tools" / "az.exe",
            kubectl=tmp_path / "tools" / "kubectl.exe",
        )

        executor.bind_tool_paths()

        with patch("siteops.executor.shutil.which") as mock_which:
            assert executor.az_path is None
            assert executor.kubectl_path is None

        mock_which.assert_not_called()


class TestAzCliExecutorRunAz:
    """Tests for Azure CLI command execution."""

    def test_run_az_success(self, tmp_workspace, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        mock_result = subprocess.CompletedProcess(
            args=["az", "version"],
            returncode=0,
            stdout='{"azure-cli": "2.50.0"}',
            stderr="",
        )

        with patch("siteops.process_supervision.run_text", return_value=mock_result) as mock_run:
            call = executor._run_az(["version"])
            success, stdout, _stderr = call.success, call.stdout, call.stderr

            assert success is True
            assert "azure-cli" in stdout
            mock_run.assert_called_once()

    def test_run_az_failure(self, tmp_workspace, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        mock_result = subprocess.CompletedProcess(
            args=["az", "bad-command"],
            returncode=1,
            stdout="",
            stderr="'bad-command' is not a valid command",
        )

        with patch("siteops.process_supervision.run_text", return_value=mock_result):
            call = executor._run_az(["bad-command"])
            success, _stdout, stderr = call.success, call.stdout, call.stderr

            assert success is False
            assert "not a valid command" in stderr

    def test_run_az_not_found(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)
        # Set cached path to empty string - bypasses shutil.which and is falsy
        executor._az_path = ""

        call = executor._run_az(["version"])
        success, _stdout, stderr = call.success, call.stdout, call.stderr

        assert success is False
        assert "not found" in stderr

    def test_run_az_timeout(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)
        # Set cached path directly to bypass shutil.which
        executor._az_path = "/usr/bin/az"

        with patch("siteops.process_supervision.run_text", side_effect=subprocess.TimeoutExpired(cmd="az", timeout=10)):
            call = executor._run_az(["long-command"], timeout=10)
            success, _stdout, stderr = call.success, call.stdout, call.stderr

        assert success is False
        assert "timed out" in stderr

    def test_run_az_generic_exception(self, tmp_workspace):
        """Test that unexpected exceptions are caught and returned as failure."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"

        with patch("siteops.process_supervision.run_text", side_effect=OSError("Permission denied")):
            call = executor._run_az(["version"])
            success, _stdout, stderr = call.success, call.stdout, call.stderr

        assert success is False
        assert "Permission denied" in stderr

    def test_run_az_dry_run(self, tmp_workspace, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace, dry_run=True)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        with patch("siteops.process_supervision.run_text") as mock_run:
            call = executor._run_az(["deployment", "create"])
            success, stdout, _stderr = call.success, call.stdout, call.stderr

            assert success is True
            assert stdout == "{}"
            mock_run.assert_not_called()


class TestAzCliExecutorRunKubectl:
    """Tests for kubectl command execution."""

    def test_run_kubectl_success(self, tmp_workspace, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_kubectl_path", "/usr/bin/kubectl")

        mock_result = subprocess.CompletedProcess(
            args=["kubectl", "version"],
            returncode=0,
            stdout="Client Version: v1.28.0",
            stderr="",
        )

        with patch("subprocess.run", return_value=mock_result):
            call = executor._run_kubectl(["version"])
            success, stdout, _stderr = call.success, call.stdout, call.stderr

            assert success is True
            assert "v1.28.0" in stdout

    def test_run_kubectl_not_found(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)
        # Set cached path to empty string - bypasses shutil.which and is falsy
        executor._kubectl_path = ""

        call = executor._run_kubectl(["version"])
        success, _stdout, stderr = call.success, call.stdout, call.stderr

        assert success is False
        assert "kubectl not found" in stderr

    def test_run_kubectl_dry_run(self, tmp_workspace, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace, dry_run=True)
        monkeypatch.setattr(executor, "_kubectl_path", "/usr/bin/kubectl")

        with patch("subprocess.run") as mock_run:
            call = executor._run_kubectl(["apply", "-f", "config.yaml"])
            success, _stdout, _stderr = call.success, call.stdout, call.stderr

            assert success is True
            mock_run.assert_not_called()

    def test_run_kubectl_timeout(self, tmp_workspace):
        """Test that kubectl timeout is caught and returned as failure."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._kubectl_path = "/usr/bin/kubectl"

        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="kubectl", timeout=10)):
            call = executor._run_kubectl(["apply", "-f", "config.yaml"], timeout=10)
            success, _stdout, stderr = call.success, call.stdout, call.stderr

        assert success is False
        assert "timed out" in stderr

    def test_run_kubectl_generic_exception(self, tmp_workspace):
        """Test that unexpected exceptions are caught and returned as failure."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._kubectl_path = "/usr/bin/kubectl"

        with patch("subprocess.run", side_effect=OSError("Permission denied")):
            call = executor._run_kubectl(["version"])
            success, _stdout, stderr = call.success, call.stdout, call.stderr

        assert success is False
        assert "Permission denied" in stderr


class TestWriteParamsFile:
    """Tests for parameter file generation."""

    def test_write_params_file_basic(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)

        params = {"location": "eastus", "sku": "Standard"}
        params_path = executor._write_params_file(params, "deploy-step", "dev-site")

        assert params_path.exists()
        assert params_path.suffix == ".json"

        with open(params_path, encoding="utf-8") as f:
            content = json.load(f)

        assert "$schema" in content
        assert content["parameters"]["location"]["value"] == "eastus"
        assert content["parameters"]["sku"]["value"] == "Standard"

    def test_write_params_file_nested_values(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)

        params = {
            "tags": {"env": "dev", "team": "platform"},
            "config": {"nested": {"deep": "value"}},
        }
        params_path = executor._write_params_file(params, "step", "site")

        with open(params_path, encoding="utf-8") as f:
            content = json.load(f)

        assert content["parameters"]["tags"]["value"]["env"] == "dev"
        assert content["parameters"]["config"]["value"]["nested"]["deep"] == "value"

    def test_write_params_file_allocates_engine_scratch(
        self, tmp_workspace, engine_temp_root
    ):
        executor = AzCliExecutor(workspace=tmp_workspace)
        try:
            params_path = executor._write_params_file({"key": "value"}, "step", "site")

            assert params_path.parent == executor.tmp_dir
            assert params_path.parent.parent == engine_temp_root
            assert not (tmp_workspace / ".siteops").exists()
        finally:
            executor.close()


class TestValidateKubectlFile:
    """Tests for kubectl file path validation."""

    def test_https_url_valid(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)

        is_valid, error = executor._validate_kubectl_file("https://example.com/config.yaml")

        assert is_valid is True
        assert error is None

    def test_http_url_rejected(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)

        is_valid, error = executor._validate_kubectl_file("http://example.com/config.yaml")

        assert is_valid is False
        assert "HTTP URLs not allowed" in error

    def test_local_file_valid(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)

        # Create a valid file in workspace
        config_file = tmp_workspace / "configs" / "app.yaml"
        config_file.parent.mkdir(parents=True, exist_ok=True)
        config_file.write_text("apiVersion: v1\nkind: ConfigMap")

        is_valid, error = executor._validate_kubectl_file("configs/app.yaml")

        assert is_valid is True
        assert error is None

    def test_local_file_not_found(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)

        is_valid, error = executor._validate_kubectl_file("nonexistent/file.yaml")

        assert is_valid is False
        assert "File not found" in error

    def test_path_traversal_rejected(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)

        is_valid, error = executor._validate_kubectl_file("../outside/workspace.yaml")

        assert is_valid is False
        assert "Path traversal not allowed" in error


def _show_result(state, outputs=None, error=None):
    """Build a (success, stdout, stderr) tuple mimicking `az deployment ... show`."""
    props = {"provisioningState": state}
    if outputs is not None:
        props["outputs"] = outputs
    if error is not None:
        props["error"] = error
    return ToolCallResult(True, json.dumps({"properties": props}), "")


# A `--no-wait` submit returns empty stdout with returncode 0.
_SUBMIT_OK = ToolCallResult(True, "", "")


class TestDeployResourceGroup:
    """Tests for resource group deployments."""

    def test_arm_error_naming_a_timeout_parameter_fails_fast(
        self, tmp_workspace, sample_bicep_template, monkeypatch
    ):
        """A deterministic ARM error is not mistaken for the engine's own timeout.

        Azure parameter names containing `Timeout` are common, so matching the
        stderr text for the word would discard a real validation error and send
        the poller looking for a deployment that was never created.
        """
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        arm_error = (
            "ERROR: Deployment template validation failed: The value for "
            "'idleTimeoutInMinutes' is not valid."
        )
        with patch.object(executor, "_run_az", side_effect=[ToolCallResult(False, "", arm_error)]) as mock_az:
            result = executor.deploy_resource_group(
                subscription="sub-123",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is False
        assert "idleTimeoutInMinutes" in result.error, (
            f"The ARM error was discarded rather than reported: {result.error}"
        )
        assert mock_az.call_count == 1, (
            "A deterministic submit failure should not be polled."
        )

    def test_engine_timeout_still_polls(
        self, tmp_workspace, sample_bicep_template, monkeypatch
    ):
        """The engine's own timeout is ambiguous, so the deployment is polled.

        The PUT may have reached ARM, so the not-found grace decides rather than
        failing fast.
        """
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        sentinel = ENGINE_TIMEOUT_SENTINEL.format(
            timeout=DEFAULT_DEPLOYMENT_SUBMIT_TIMEOUT_SECONDS
        )
        responses = [
            ToolCallResult(False, "", sentinel),
            _show_result("Succeeded", outputs={}),
        ]
        with patch.object(executor, "_run_az", side_effect=responses):
            result = executor.deploy_resource_group(
                subscription="sub-123",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is True

    def test_run_az_decodes_utf8_output(self, tmp_workspace, monkeypatch):
        """`az` output is decoded as UTF-8 rather than the locale encoding.

        A byte that is not UTF-8 becomes U+FFFD rather than an error, so the
        deployment poller never reads a deployment as unobservable because of
        its encoding. Windows line endings read as newlines.
        """
        executor = AzCliExecutor(workspace=tmp_workspace)
        # The interpreter stands in for `az`, so the real supervised call decodes real bytes.
        monkeypatch.setattr(executor, "_az_path", sys.executable)
        script = (
            "import sys; sys.stdout.buffer.write(b'{\"tag\": \"caf\\xc3\\xa9 \\xff\"}\\r\\n'); "
            "sys.stderr.buffer.write(b'warning \\xfe\\r\\n')"
        )

        call = executor._run_az(["-c", script], timeout=30)

        assert call.success is True
        assert call.stdout == '{"tag": "caf\u00e9 \ufffd"}\n'
        assert call.stderr == "warning \ufffd\n"

    def test_run_az_never_returns_none_stdout(self, tmp_workspace, monkeypatch):
        """A None stream is normalized, since callers index into it directly."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        with patch(
            "siteops.process_supervision.run_text",
            return_value=MagicMock(returncode=0, stdout=None, stderr=None),
        ):
            call = executor._run_az(["group", "show"])
            _ok, stdout, stderr = call.success, call.stdout, call.stderr

        assert stdout == ""
        assert stderr == ""

    def test_deploy_resource_group_success(self, tmp_workspace, sample_bicep_template, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        responses = [
            _SUBMIT_OK,
            _show_result(
                "Succeeded",
                outputs={"resourceId": {"type": "String", "value": "resource-123"}},
            ),
        ]
        with patch.object(executor, "_run_az", side_effect=responses):
            result = executor.deploy_resource_group(
                subscription="sub-123",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={"location": "eastus"},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is True
        assert result.outputs["resourceId"]["value"] == "resource-123"
        assert result.deployment_name == "test-deploy"

    def test_deploy_resource_group_success_after_running(self, tmp_workspace, sample_bicep_template, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        responses = [
            _SUBMIT_OK,
            _show_result("Running"),
            _show_result("Succeeded", outputs={}),
        ]
        with patch.object(executor, "_run_az", side_effect=responses):
            with patch("siteops.executor.time.sleep"):
                result = executor.deploy_resource_group(
                    subscription="sub-123",
                    resource_group="rg-test",
                    template_path=sample_bicep_template,
                    parameters={},
                    deployment_name="test-deploy",
                    step_name="step-1",
                    site_name="site-1",
                )

        assert result.success is True
        assert result.outputs == {}

    def test_submit_uses_no_wait_then_show_polls(self, tmp_workspace, sample_bicep_template, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        calls = []

        def record(args, timeout=None, **kwargs):
            calls.append(args)
            if "create" in args:
                return _SUBMIT_OK
            return _show_result("Succeeded", outputs={})

        with patch.object(executor, "_run_az", side_effect=record):
            result = executor.deploy_resource_group(
                subscription="sub-123",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is True
        assert "--no-wait" in calls[0] and "--no-prompt" in calls[0]
        assert calls[0][:3] == ["deployment", "group", "create"]
        assert calls[1][:3] == ["deployment", "group", "show"]
        assert "--no-wait" not in calls[1] and "--no-prompt" not in calls[1]

    def test_deploy_resource_group_failure(self, tmp_workspace, sample_bicep_template, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        mock_result = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="",
            stderr="Resource group 'rg-test' not found",
        )

        with patch("siteops.process_supervision.run_text", return_value=mock_result):
            result = executor.deploy_resource_group(
                subscription="sub-123",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is False
        assert "not found" in result.error

    def test_submit_permanent_failure_fails_fast(self, tmp_workspace, sample_bicep_template, monkeypatch):
        """A deterministic submit rejection (bad template) fails fast without polling."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        def guard(args, timeout=None, **kwargs):
            if "show" in args:
                raise AssertionError("must not poll after a fail-fast submit error")
            return ToolCallResult(False, "", "InvalidTemplate: the template resource is not valid")

        with patch.object(executor, "_run_az", side_effect=guard):
            result = executor.deploy_resource_group(
                subscription="sub-123",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is False
        assert "InvalidTemplate" in result.error

    def test_submit_transient_retries_after_azure_confirms_absence(self, tmp_workspace, sample_bicep_template, monkeypatch):
        """A transient failure may have reached ARM, so each retry waits for Azure to report the deployment missing."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")
        monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)

        not_found = ToolCallResult(False, "", "ERROR: (DeploymentNotFound) Deployment 'test-deploy' could not be found.")
        responses = [
            ToolCallResult(False, "", "status code: 503 ServiceUnavailable"),
            not_found,
            ToolCallResult(False, "", "status code: 503 ServiceUnavailable"),
            not_found,
            _SUBMIT_OK,
            _show_result("Succeeded", outputs={}),
        ]
        calls = []

        def record(args, timeout=None, **kwargs):
            calls.append(args[2])
            return responses.pop(0)

        with patch.object(executor, "_run_az", side_effect=record):
            with patch("siteops.executor.time.sleep"):
                result = executor.deploy_resource_group(
                    subscription="sub-123",
                    resource_group="rg-test",
                    template_path=sample_bicep_template,
                    parameters={},
                    deployment_name="test-deploy",
                    step_name="step-1",
                    site_name="site-1",
                )

        assert result.success is True
        assert calls == ["create", "show", "create", "show", "create", "show"]

    def test_submit_timeout_falls_through_to_poll(self, tmp_workspace, sample_bicep_template, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        responses = [
            ToolCallResult(False, "", "Command timed out after 300s"),
            _show_result("Succeeded", outputs={}),
        ]
        with patch.object(executor, "_run_az", side_effect=responses):
            with patch("siteops.executor.time.sleep"):
                result = executor.deploy_resource_group(
                    subscription="sub-123",
                    resource_group="rg-test",
                    template_path=sample_bicep_template,
                    parameters={},
                    deployment_name="test-deploy",
                    step_name="step-1",
                    site_name="site-1",
                )

        assert result.success is True

    @pytest.mark.parametrize("failure", [
        process_supervision.OutputLimitError("Azure CLI", "standard output", 64 * 1024 * 1024),
        process_supervision.ProcessSupervisionError(
            "Site Ops could not confirm that Azure CLI and every process it started stopped."
        ),
    ], ids=["output-limit", "unconfirmed-stop"])
    def test_a_submission_whose_result_was_not_read_stays_unknown(
        self, tmp_workspace, sample_bicep_template, failure,
    ):
        """The request may have reached Azure, so it is neither failed nor submitted again."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"
        verbs = []

        def run_text(argv, **_options):
            verbs.append(argv[3])
            raise failure

        with patch("siteops.process_supervision.run_text", side_effect=run_text):
            result = executor.deploy_resource_group(
                subscription="sub-123",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert verbs == ["create"]
        assert result.success is False
        assert result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED
        assert result.error == str(failure)
        assert result.failure == OTHER_FAILURE

    def test_deploy_resource_group_dry_run(self, tmp_workspace, sample_bicep_template):
        executor = AzCliExecutor(workspace=tmp_workspace, dry_run=True)

        with patch("siteops.process_supervision.run_text") as mock_run:
            result = executor.deploy_resource_group(
                subscription="sub-123",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={"location": "eastus"},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is True
        mock_run.assert_not_called()

    def test_failed_state_surfaces_operation_detail(self, tmp_workspace, sample_bicep_template, monkeypatch):
        """A Failed deployment surfaces the per-operation root cause, not the shallow node."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        ops = [
            {
                "properties": {
                    "provisioningState": "Failed",
                    "targetResource": {"resourceType": "Microsoft.Storage/storageAccounts"},
                    "statusMessage": {
                        "error": {"code": "QuotaExceeded", "message": "Storage quota exceeded"}
                    },
                }
            },
            {"properties": {"provisioningState": "Succeeded"}},
        ]
        responses = [
            _SUBMIT_OK,
            _show_result(
                "Failed",
                error={
                    "code": "DeploymentFailed",
                    "message": "At least one resource deployment operation failed.",
                },
            ),
            ToolCallResult(True, json.dumps(ops), ""),
        ]
        with patch.object(executor, "_run_az", side_effect=responses):
            result = executor.deploy_resource_group(
                subscription="sub-123",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is False
        assert "QuotaExceeded" in result.error
        assert "Storage quota exceeded" in result.error

    def test_failed_nested_deployment_names_the_module(
        self, tmp_workspace, sample_bicep_template, monkeypatch
    ):
        """A failed module is reported by name, not by the shared nested type.

        A Bicep module compiles to a nested deployment, so every module in a
        template shares one resource type. Reporting only that type leaves a
        multi-module template's failure unattributable.
        """
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        ops = [
            {
                "properties": {
                    "provisioningState": "Failed",
                    "targetResource": {
                        "resourceType": "Microsoft.Resources/deployments",
                        "id": (
                            "/subscriptions/sub-123/resourceGroups/rg-test/providers/"
                            "Microsoft.Resources/deployments/dataflow-endpoints-abc123"
                        ),
                    },
                    "statusMessage": {
                        "error": {"code": "InvalidTemplate", "message": "Bad endpointType"}
                    },
                }
            },
        ]
        responses = [
            _SUBMIT_OK,
            _show_result(
                "Failed",
                error={
                    "code": "DeploymentFailed",
                    "message": "At least one resource deployment operation failed.",
                },
            ),
            ToolCallResult(True, json.dumps(ops), ""),
        ]
        with patch.object(executor, "_run_az", side_effect=responses):
            result = executor.deploy_resource_group(
                subscription="sub-123",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is False
        assert "dataflow-endpoints-abc123" in result.error, (
            f"The failed module is not named in the error: {result.error}"
        )
        assert "Microsoft.Resources/deployments/dataflow-endpoints-abc123" in result.error, (
            f"The module is named by type and name rather than by a dump of the "
            f"whole target: {result.error}"
        )
        assert "/subscriptions/" not in result.error, (
            f"The error carries the target's full resource id, which names the "
            f"subscription and resource group: {result.error}"
        )
        assert "Bad endpointType" in result.error

    @pytest.mark.parametrize(
        "target,expected",
        [
            ({"resourceType": "Microsoft.Resources/deployments", "resourceName": "m"},
             "Microsoft.Resources/deployments/m"),
            ({"resourceType": "Microsoft.IoTOperations/instances"},
             "Microsoft.IoTOperations/instances"),
            ({}, ""),
            ("not a dict", ""),
            (None, ""),
            # A tool that reports an unexpected shape must not raise from the
            # path that is already reporting a failure.
            ({"resourceType": 12345}, "12345"),
            ({"resourceType": "Microsoft.Resources/deployments", "id": ["a"]},
             "Microsoft.Resources/deployments/['a']"),
        ],
    )
    def test_target_label_handles_unexpected_shapes(self, target, expected):
        """The label is built while reporting a failure, so it always returns a string."""
        from siteops.executor import _operation_target_label

        result = _operation_target_label(target)
        assert isinstance(result, str)
        assert result == expected

    def test_failed_state_falls_back_to_properties_error(self, tmp_workspace, sample_bicep_template, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        responses = [
            _SUBMIT_OK,
            _show_result("Failed", error={"code": "PolicyViolation", "message": "Denied by policy"}),
            ToolCallResult(True, json.dumps([]), ""),  # no failed operations available
        ]
        with patch.object(executor, "_run_az", side_effect=responses):
            result = executor.deploy_resource_group(
                subscription="sub-123",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is False
        assert "PolicyViolation" in result.error
        assert "Denied by policy" in result.error

    def test_auth_error_during_poll_does_not_fail_deploy(self, tmp_workspace, sample_bicep_template, monkeypatch):
        """A momentary auth error while polling must not fail an in-flight deployment."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        responses = [
            _SUBMIT_OK,
            ToolCallResult(False, "", "AADSTS700024: Client assertion is not within its valid time range"),
            _show_result("Succeeded", outputs={}),
        ]
        with patch.object(executor, "_run_az", side_effect=responses):
            with patch("siteops.executor.time.sleep"):
                result = executor.deploy_resource_group(
                    subscription="sub-123",
                    resource_group="rg-test",
                    template_path=sample_bicep_template,
                    parameters={},
                    deployment_name="test-deploy",
                    step_name="step-1",
                    site_name="site-1",
                )

        assert result.success is True

    def test_unparseable_show_then_success(self, tmp_workspace, sample_bicep_template, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        responses = [
            _SUBMIT_OK,
            ToolCallResult(True, "not json at all", ""),
            ToolCallResult(True, '{"properties": {"outputs":', ""),
            _show_result("Succeeded", outputs={}),
        ]
        with patch.object(executor, "_run_az", side_effect=responses):
            with patch("siteops.executor.time.sleep"):
                result = executor.deploy_resource_group(
                    subscription="sub-123",
                    resource_group="rg-test",
                    template_path=sample_bicep_template,
                    parameters={},
                    deployment_name="test-deploy",
                    step_name="step-1",
                    site_name="site-1",
                )

        assert result.success is True

    def test_notfound_grace_exhausted_fails_visible(self, tmp_workspace, sample_bicep_template, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        responses = [
            _SUBMIT_OK,
            ToolCallResult(False, "", "ResourceNotFound: deployment not found"),
            ToolCallResult(False, "", "ResourceNotFound: deployment not found"),
        ]
        clock = iter([0.0, 10.0, 10.0, 200.0])

        def fake_monotonic():
            try:
                return next(clock)
            except StopIteration:
                return 200.0

        with patch.object(executor, "_run_az", side_effect=responses):
            with patch("siteops.executor.time.monotonic", side_effect=fake_monotonic):
                with patch("siteops.executor.time.sleep"):
                    result = executor.deploy_resource_group(
                        subscription="sub-123",
                        resource_group="rg-test",
                        template_path=sample_bicep_template,
                        parameters={},
                        deployment_name="test-deploy",
                        step_name="step-1",
                        site_name="site-1",
                    )

        assert result.success is False
        assert "never became visible" in result.error

    def test_observation_grace_exhausted_does_not_claim_failure(self, tmp_workspace, sample_bicep_template, monkeypatch):
        """Losing observability for the grace window reports indeterminate, not a deploy failure."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        responses = [
            _SUBMIT_OK,
            ToolCallResult(False, "", "AADSTS700024: assertion expired"),
            ToolCallResult(False, "", "AADSTS700024: assertion expired"),
        ]
        clock = iter([0.0, 10.0, 10.0, 700.0])

        def fake_monotonic():
            try:
                return next(clock)
            except StopIteration:
                return 700.0

        with patch.object(executor, "_run_az", side_effect=responses):
            with patch("siteops.executor.time.monotonic", side_effect=fake_monotonic):
                with patch("siteops.executor.time.sleep"):
                    result = executor.deploy_resource_group(
                        subscription="sub-123",
                        resource_group="rg-test",
                        template_path=sample_bicep_template,
                        parameters={},
                        deployment_name="test-deploy",
                        step_name="step-1",
                        site_name="site-1",
                    )

        assert result.success is False
        assert "Lost the ability to observe" in result.error
        assert "may still be running" in result.error

    def test_overall_deadline_does_not_claim_failure(self, tmp_workspace, sample_bicep_template, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        responses = [
            _SUBMIT_OK,
            _show_result("Running"),
            _show_result("Running"),
        ]
        clock = iter([0.0, 1.0, 1.0, 3700.0, 3700.0])

        def fake_monotonic():
            try:
                return next(clock)
            except StopIteration:
                return 3700.0

        with patch.object(executor, "_run_az", side_effect=responses):
            with patch("siteops.executor.time.monotonic", side_effect=fake_monotonic):
                with patch("siteops.executor.time.sleep"):
                    result = executor.deploy_resource_group(
                        subscription="sub-123",
                        resource_group="rg-test",
                        template_path=sample_bicep_template,
                        parameters={},
                        deployment_name="test-deploy",
                        step_name="step-1",
                        site_name="site-1",
                    )

        assert result.success is False
        assert "did not reach a terminal state" in result.error

    def test_deploy_resource_group_az_not_found(self, tmp_workspace, sample_bicep_template, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "")  # falsy, skips shutil.which

        with patch.object(executor, "_run_az", side_effect=AssertionError("must not run az when missing")):
            result = executor.deploy_resource_group(
                subscription="sub-123",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is False
        assert "Azure CLI (`az`) was not found on PATH" in result.error
        assert "https://aka.ms/installazurecli" in result.error


class TestDeploySubscription:
    """Tests for subscription-scoped deployments."""

    def test_deploy_subscription_success(self, tmp_workspace, sample_bicep_template, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        calls = []

        def record(args, timeout=None, **kwargs):
            calls.append(args)
            if "create" in args:
                return _SUBMIT_OK
            return _show_result("Succeeded", outputs={})

        with patch.object(executor, "_run_az", side_effect=record):
            result = executor.deploy_subscription(
                subscription="sub-123",
                location="eastus",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="sub-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is True
        assert calls[0][:3] == ["deployment", "sub", "create"]
        assert calls[1][:3] == ["deployment", "sub", "show"]

    def test_deploy_subscription_failed_uses_sub_operation_list(self, tmp_workspace, sample_bicep_template, monkeypatch):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        calls = []

        def record(args, timeout=None, **kwargs):
            calls.append(args)
            if "create" in args:
                return _SUBMIT_OK
            if "operation" in args:
                ops = [
                    {
                        "properties": {
                            "provisioningState": "Failed",
                            "statusMessage": {"error": {"code": "BadRequest", "message": "nope"}},
                        }
                    }
                ]
                return ToolCallResult(True, json.dumps(ops), "")
            return _show_result("Failed", error={"code": "DeploymentFailed", "message": "see operations"})

        with patch.object(executor, "_run_az", side_effect=record):
            result = executor.deploy_subscription(
                subscription="sub-123",
                location="eastus",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="sub-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is False
        assert "BadRequest" in result.error
        ops_call = next(c for c in calls if "operation" in c)
        assert ops_call[:4] == ["deployment", "operation", "sub", "list"]


class TestKubectlApply:
    """Tests for kubectl apply operations."""

    def test_kubectl_apply_dry_run(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace, dry_run=True)

        result = executor.kubectl_apply(
            cluster_name="my-cluster",
            resource_group="rg-test",
            subscription="sub-123",
            files=["https://example.com/config.yaml"],
            step_name="apply-step",
            site_name="site-1",
        )

        assert result.success is True

    def test_kubectl_apply_invalid_file(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)

        result = executor.kubectl_apply(
            cluster_name="my-cluster",
            resource_group="rg-test",
            subscription="sub-123",
            files=["http://insecure.com/config.yaml"],  # HTTP not allowed
            step_name="apply-step",
            site_name="site-1",
        )

        assert result.success is False
        assert "HTTP URLs not allowed" in result.error

    def test_kubectl_apply_missing_kubectl(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)
        # Set cached paths directly to control behavior
        executor._kubectl_path = ""  # Empty string is falsy
        executor._az_path = "/usr/bin/az"

        # Create a valid file so validation passes
        config_file = tmp_workspace / "config.yaml"
        config_file.write_text("apiVersion: v1", encoding="utf-8")

        with patch.object(executor, "_arc_proxy") as mock_proxy:
            mock_proxy.return_value.__enter__ = MagicMock(return_value=True)
            mock_proxy.return_value.__exit__ = MagicMock(return_value=False)

            result = executor.kubectl_apply(
                cluster_name="my-cluster",
                resource_group="rg-test",
                subscription="sub-123",
                files=["config.yaml"],
                step_name="apply-step",
                site_name="site-1",
            )

        assert result.success is False
        assert "kubectl not found" in result.error


class TestTimeoutConstants:
    """Tests to verify timeout constants are properly defined."""

    def test_az_timeout_is_one_hour(self):
        assert DEFAULT_AZ_TIMEOUT_SECONDS == 3600

    def test_kubectl_timeout_is_ten_minutes(self):
        assert DEFAULT_KUBECTL_TIMEOUT_SECONDS == 600


class TestArcProxyPortAllocation:
    """Tests for Arc proxy port slot allocation."""

    def setup_method(self):
        """Clear allocated ports before each test."""
        with _arc_port_lock:
            _allocated_arc_port_slots.clear()

    def teardown_method(self):
        """Clear allocated ports after each test."""
        with _arc_port_lock:
            _allocated_arc_port_slots.clear()

    def test_allocate_first_slot(self):
        port = _allocate_arc_port_slot()
        assert port == ARC_PROXY_PORT_BASE  # 47021

    def test_allocate_sequential_slots(self):
        port1 = _allocate_arc_port_slot()
        port2 = _allocate_arc_port_slot()
        port3 = _allocate_arc_port_slot()

        assert port1 == ARC_PROXY_PORT_BASE
        assert port2 == ARC_PROXY_PORT_BASE + ARC_PROXY_PORT_SPACING
        assert port3 == ARC_PROXY_PORT_BASE + (2 * ARC_PROXY_PORT_SPACING)

    def test_release_and_reallocate(self):
        port1 = _allocate_arc_port_slot()
        _allocate_arc_port_slot()  # consume slot 1 so the released slot is reused first

        _release_arc_port_slot(port1)

        # Next allocation should reuse slot 0
        port3 = _allocate_arc_port_slot()
        assert port3 == port1

    def test_allocate_all_slots(self):
        ports = [_allocate_arc_port_slot() for _ in range(ARC_PROXY_MAX_SLOTS)]

        assert len(ports) == ARC_PROXY_MAX_SLOTS
        assert len(set(ports)) == ARC_PROXY_MAX_SLOTS  # All unique

    def test_allocate_exceeds_max_slots(self):
        # Allocate all slots
        for _ in range(ARC_PROXY_MAX_SLOTS):
            _allocate_arc_port_slot()

        # Next allocation should raise
        with pytest.raises(RuntimeError) as exc_info:
            _allocate_arc_port_slot()

        message = str(exc_info.value)
        assert "No Arc proxy slot is free" in message
        # The cap and the way to stay under it, since the operator sees this
        # after setting a concurrency the proxy pool cannot serve.
        assert str(ARC_PROXY_MAX_SLOTS) in message
        assert "parallel" in message

    def test_port_base_avoids_default(self):
        # Ensure port base is not 47011 (default) to avoid race with internal port 47010
        assert ARC_PROXY_PORT_BASE > 47011

    def test_port_spacing_allows_internal_port(self):
        # Spacing must be > 1 to leave room for internal port (port - 1)
        assert ARC_PROXY_PORT_SPACING >= 2

    def test_release_invalid_port_is_safe(self):
        # Releasing a port that was never allocated should not raise
        _release_arc_port_slot(99999)  # Should not raise


class TestArcProxyPortInUseRetry:
    """Tests for `_arc_proxy` retry when `az connectedk8s proxy` exits with
    "Port X is already in use". The allocated slot may collide with a process
    outside the in-process allocator, such as a stale proxy or unrelated
    tenant. The executor retries with the next slot up to
    `ARC_PROXY_MAX_PORT_RETRIES`.
    """

    def setup_method(self):
        with _arc_port_lock:
            _allocated_arc_port_slots.clear()

    def teardown_method(self):
        with _arc_port_lock:
            _allocated_arc_port_slots.clear()

    def _make_popen_factory(self, sequence):
        """Build a subprocess.Popen replacement that yields a sequence of
        configured mock processes. Each entry is a dict like
        `{"poll": None | <exit code>, "stderr": "...stderr..."}`.
        `poll=None` means the process is still running.
        """
        mocks = []
        for entry in sequence:
            m = MagicMock()
            m.poll.return_value = entry["poll"]
            # Real pipes, since the executor drains them continuously rather
            # than calling `communicate()`. A `MagicMock` attribute is not
            # iterable, so the reader would find nothing to drain.
            m.stdout = io.StringIO("")
            m.stderr = io.StringIO(entry.get("stderr", ""))
            m.communicate.return_value = ("", entry.get("stderr", ""))
            mocks.append(m)
        return MagicMock(side_effect=mocks)

    def _executor(self):
        from pathlib import Path
        ex = AzCliExecutor(workspace=Path("/tmp/ws"), dry_run=False)
        ex._az_path = "/usr/bin/az"  # bypass lazy lookup
        return ex

    def test_port_in_use_pattern_matches_cli_error(self):
        assert _ARC_PROXY_PORT_IN_USE_PATTERN.search("ERROR: Port 47020 is already in use.")
        assert _ARC_PROXY_PORT_IN_USE_PATTERN.search("port 47010 is already in use")
        assert not _ARC_PROXY_PORT_IN_USE_PATTERN.search("ERROR: Some other failure")

    def test_retry_succeeds_on_second_attempt(self):
        """Port-in-use on first try, alive on second. Yields kubeconfig path after retry."""
        executor = self._executor()
        popen = self._make_popen_factory([
            {"poll": 1, "stderr": "ERROR: Port 47020 is already in use."},
            {"poll": None},
        ])
        # Probe returns False (proxy died) for the first attempt, True (proxy
        # responsive) for the second. Mocking the probe avoids real socket
        # and kubectl calls in this test.
        with patch("siteops.executor.subprocess.Popen", popen), \
             patch("siteops.executor.time.sleep"), \
             patch("siteops.executor._probe_arc_proxy_ready", side_effect=[False, True]):
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                kubeconfig = session.kubeconfig
                assert isinstance(kubeconfig, str)
                assert kubeconfig != ""
        # Two Popen calls (one per attempt)
        assert popen.call_count == 2

    def test_no_retry_on_non_port_error(self):
        """Non-port-in-use error: yield None immediately, no retry."""
        executor = self._executor()
        popen = self._make_popen_factory([
            {"poll": 1, "stderr": "ERROR: Authentication failed."},
            {"poll": None},  # would succeed if retry happened, but it should not
        ])
        with patch("siteops.executor.subprocess.Popen", popen), \
             patch("siteops.executor.time.sleep"), \
             patch("siteops.executor._probe_arc_proxy_ready", return_value=False):
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                kubeconfig = session.kubeconfig
                assert kubeconfig is None
        assert popen.call_count == 1

    def test_all_attempts_port_in_use_yields_none(self):
        """Every attempt hits port-in-use. After MAX_PORT_RETRIES, yield None."""
        executor = self._executor()
        popen = self._make_popen_factory([
            {"poll": 1, "stderr": "ERROR: Port 47020 is already in use."},
        ] * ARC_PROXY_MAX_PORT_RETRIES.default)
        with patch("siteops.executor.subprocess.Popen", popen), \
             patch("siteops.executor.time.sleep"), \
             patch("siteops.executor._probe_arc_proxy_ready", return_value=False):
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                kubeconfig = session.kubeconfig
                assert kubeconfig is None
        assert popen.call_count == ARC_PROXY_MAX_PORT_RETRIES.default

    def test_retry_releases_failed_slots(self):
        """Each failed retry must release its slot so subsequent allocations
        do not exhaust the slot pool unnecessarily."""
        executor = self._executor()
        popen = self._make_popen_factory([
            {"poll": 1, "stderr": "ERROR: Port 47020 is already in use."},
            {"poll": 1, "stderr": "ERROR: Port 47030 is already in use."},
            {"poll": None},
        ])
        with patch("siteops.executor.subprocess.Popen", popen), \
             patch("siteops.executor.time.sleep"), \
             patch("siteops.executor._probe_arc_proxy_ready", side_effect=[False, False, True]):
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                kubeconfig = session.kubeconfig
                assert isinstance(kubeconfig, str)
        # After exit, the successful slot is released too. No slots held.
        assert len(_allocated_arc_port_slots) == 0

    def test_an_unconfirmed_stop_of_a_port_in_use_attempt_is_reported_and_not_retried(self, caplog):
        """A process left by the failed attempt may still write the kubeconfig, so no retry uses it."""
        executor = self._executor()
        popen = self._make_popen_factory([
            {"poll": 1, "stderr": "ERROR: Port 47020 is already in use."},
            {"poll": None},
        ])

        class UnconfirmedTree:
            closed = False

            @staticmethod
            def popen_options():
                return {}

            def assign_and_resume(self, _process, _deadline=None, **_options):
                pass

            @staticmethod
            def launcher_exited(process):
                return process.poll() is not None

            @staticmethod
            def wait_for_launcher(process, timeout):
                process.wait(timeout=timeout)

            def stop(self, _process):
                raise process_supervision.ProcessSupervisionError("The tree did not stop.")

            def close(self):
                self.closed = True

        trees = []

        def unconfirmed_tree():
            trees.append(UnconfirmedTree())
            return trees[-1]

        with patch("siteops.executor.subprocess.Popen", popen), \
             patch("siteops.executor.time.sleep"), \
             patch.object(process_supervision, "process_tree", unconfirmed_tree), \
             patch("siteops.executor._probe_arc_proxy_ready", side_effect=[False, True]), \
             caplog.at_level(logging.WARNING, logger="siteops"), recording_warnings() as recorder:
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                outcome = (session.kubeconfig, session.error)

        assert popen.call_count == 1
        assert outcome[0] is None and "did not retry with the same kubeconfig" in outcome[1]
        assert [document["code"] for document in recorder.documents()] == [ARC_PROXY_EXIT_UNCONFIRMED]
        assert [tree.closed for tree in trees] == [True]
        assert len(_allocated_arc_port_slots) == 0

    class _RecordedTree:
        """A supervised tree whose stop succeeds, or fails when `stops` is False.

        `interrupt_wait` is raised from every wait for the launcher, and
        `interrupt_stop` from the first stop only.
        """

        def __init__(self, *, refuse=None, stops=True, interrupt_wait=None, interrupt_stop=None):
            self.refuse, self.stops = refuse, stops
            self.interrupt_wait, self.interrupt_stop = interrupt_wait, interrupt_stop
            self.stop_calls = self.close_calls = 0
            self.events = []

        @staticmethod
        def popen_options():
            return {}

        def assign_and_resume(self, _process, _deadline=None, **_options):
            if self.refuse is not None:
                raise self.refuse

        @staticmethod
        def launcher_exited(process):
            return process.poll() is not None

        def ask_to_stop(self, process):
            self.events.append("ask")
            return True

        def wait_for_launcher(self, process, timeout):
            self.events.append("wait")
            if self.interrupt_wait is not None:
                raise self.interrupt_wait
            process.wait(timeout=timeout)

        def stop(self, process):
            self.stop_calls += 1
            self.events.append("stop")
            self.stopped_process = process
            if self.interrupt_stop is not None:
                interrupt, self.interrupt_stop = self.interrupt_stop, None
                raise interrupt
            if not self.stops:
                raise process_supervision.ProcessSupervisionError("The tree did not stop.")

        def close(self):
            self.close_calls += 1
            self.events.append("close")

    @pytest.mark.parametrize(("stops", "codes"), [
        (True, []),
        (False, [ARC_PROXY_EXIT_UNCONFIRMED]),
    ], ids=["stopped", "unconfirmed"])
    def test_an_interrupt_while_a_port_in_use_attempt_stops_ends_it_before_its_close(self, stops, codes):
        executor = self._executor()
        popen = self._make_popen_factory([{"poll": 1, "stderr": "ERROR: Port 47020 is already in use."}])
        # The stop of the attempt's tree is interrupted.
        tree = self._RecordedTree(stops=stops, interrupt_stop=KeyboardInterrupt())

        with patch("siteops.executor.subprocess.Popen", popen), \
             patch("siteops.executor.time.sleep"), \
             patch.object(process_supervision, "process_tree", lambda: tree), \
             patch("siteops.executor._probe_arc_proxy_ready", return_value=False), \
             recording_warnings() as recorder:
            with pytest.raises(KeyboardInterrupt):
                with executor._arc_proxy("cluster", "rg", "sub"):
                    pytest.fail("An interrupted attempt yielded a session.")

        # The tree is stopped again before it is closed, since closing a POSIX tree
        # does not end it, and the final cleanup does not stop it a third time.
        assert tree.events == ["stop", "stop", "close"]
        assert [document["code"] for document in recorder.documents()] == codes
        assert len(_allocated_arc_port_slots) == 0

    @pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
    @pytest.mark.parametrize(("stops", "codes"), [
        (True, []),
        (False, [ARC_PROXY_EXIT_UNCONFIRMED]),
    ], ids=["stopped", "unconfirmed"])
    def test_an_interrupt_while_the_final_cleanup_asks_the_proxy_to_stop_ends_it_before_its_close(
        self, interrupt, stops, codes,
    ):
        executor = self._executor()
        popen = self._make_popen_factory([{"poll": None}])
        tree = self._RecordedTree(stops=stops, interrupt_wait=interrupt())

        with patch("siteops.executor.subprocess.Popen", popen), \
             patch("siteops.executor.time.sleep"), \
             patch.object(process_supervision, "process_tree", lambda: tree), \
             patch("siteops.executor._probe_arc_proxy_ready", return_value=True), \
             recording_warnings() as recorder:
            with pytest.raises(interrupt):
                with executor._arc_proxy("cluster", "rg", "sub") as session:
                    assert session.kubeconfig

        # The running proxy was asked to stop, and the interrupt in that wait
        # still ends its tree before the tree is closed and its port released.
        assert tree.events == ["ask", "wait", "stop", "close"]
        assert [document["code"] for document in recorder.documents()] == codes
        assert len(_allocated_arc_port_slots) == 0

    @pytest.mark.parametrize("refused", ["stdout", "stderr"])
    def test_a_proxy_reader_that_cannot_start_closes_its_pipes_and_stops_the_proxy(self, refused, monkeypatch):
        executor = self._executor()
        popen = self._make_popen_factory([{"poll": None}])
        tree = self._RecordedTree()

        class Refused(threading.Thread):
            def start(self):
                # A loaded host refuses this drainer's thread.
                if self.name == f"arc-proxy-{refused}":
                    raise RuntimeError("can't start new thread")
                super().start()

        monkeypatch.setattr("siteops.executor.threading", SimpleNamespace(**{**vars(threading), "Thread": Refused}))
        with patch("siteops.executor.subprocess.Popen", popen), \
             patch("siteops.executor.time.sleep"), \
             patch.object(process_supervision, "process_tree", lambda: tree), \
             patch("siteops.executor._probe_arc_proxy_ready", return_value=True):
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                assert session.kubeconfig is None and "Failed to start Arc proxy" in session.error
        proxy = tree.stopped_process
        waited = time.monotonic() + 5
        while not (proxy.stdout.closed and proxy.stderr.closed) and time.monotonic() < waited:
            time.sleep(0.01)
        assert proxy.stdout.closed and proxy.stderr.closed
        assert tree.events[-2:] == ["stop", "close"]
        assert len(_allocated_arc_port_slots) == 0

    @pytest.mark.parametrize(("refuse", "stops", "codes"), [
        (KeyboardInterrupt(), True, []),
        (process_supervision.ProcessSupervisionError("No job."), True, []),
        (process_supervision.ProcessSupervisionError("No job."), False, [ARC_PROXY_EXIT_UNCONFIRMED]),
    ], ids=["interrupted", "refused", "refused-and-unconfirmed"])
    def test_a_proxy_launcher_that_never_ran_ends_through_its_tree_alone(self, refuse, stops, codes):
        executor = self._executor()
        launcher = MagicMock()
        launcher.poll.return_value = None
        launcher.stdout, launcher.stderr = io.StringIO(""), io.StringIO("")
        popen = MagicMock(return_value=launcher)
        tree = self._RecordedTree(refuse=refuse, stops=stops)
        graceful = MagicMock(side_effect=AssertionError("A launcher that never ran was asked to stop."))

        def open_session():
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                return session

        with patch("siteops.executor.subprocess.Popen", popen), \
             patch("siteops.executor.time.sleep"), \
             patch.object(process_supervision, "process_tree", lambda: tree), \
             patch("siteops.executor._stop_arc_proxy", graceful), \
             patch("siteops.executor._probe_arc_proxy_ready", return_value=True), \
             recording_warnings() as recorder:
            if isinstance(refuse, KeyboardInterrupt):
                with pytest.raises(KeyboardInterrupt):
                    open_session()
            else:
                session = open_session()
                assert session.kubeconfig is None and "Failed to start Arc proxy" in session.error

        graceful.assert_not_called()
        launcher.send_signal.assert_not_called()
        assert (tree.stop_calls, tree.close_calls) == (1, 1)
        assert launcher.stdout.closed and launcher.stderr.closed
        assert [document["code"] for document in recorder.documents()] == codes
        assert len(_allocated_arc_port_slots) == 0

    @pytest.fixture
    def registered(self, monkeypatch):
        """A registry of its own, and trees that join it when made and leave it when closed."""
        trees = process_supervision._Trees()
        monkeypatch.setattr(process_supervision, "_TREES", trees)
        recorded = self._RecordedTree

        class Registered(recorded):
            def __init__(self, **options):
                super().__init__(**options)
                trees.admit(self)

            def close(self):
                super().close()
                trees.leave(self)

        return trees, Registered

    def test_a_proxy_admitted_as_site_ops_stops_does_not_start(self, registered):
        trees, Registered = registered
        executor = self._executor()
        popen = MagicMock(side_effect=AssertionError("The proxy started after Site Ops began stopping."))

        def admitted_then_terminated():
            tree = Registered()
            # A termination begins right after the tree is admitted.
            trees.stopping = True
            return tree

        with patch("siteops.executor.subprocess.Popen", popen), \
             patch("siteops.executor.time.sleep"), \
             patch.object(process_supervision, "process_tree", admitted_then_terminated):
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                assert session.kubeconfig is None and "Site Ops is stopping" in session.error
                # The tree left before the session yielded, so the termination does not wait for it.
                assert trees._entries == {}
        popen.assert_not_called()
        assert len(_allocated_arc_port_slots) == 0

    def test_a_proxy_that_cannot_be_launched_leaves_its_tree_before_the_session(self, registered):
        trees, Registered = registered
        executor = self._executor()
        tree = Registered()

        with patch("siteops.executor.subprocess.Popen", MagicMock(side_effect=FileNotFoundError("az"))), \
             patch("siteops.executor.time.sleep"), \
             patch.object(process_supervision, "process_tree", lambda: tree):
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                assert "Failed to start Arc proxy" in session.error
                # A termination now would not wait for a launcher that will never exist.
                assert trees._entries == {}
        assert tree.events == ["close"]
        assert len(_allocated_arc_port_slots) == 0

    def test_a_proxy_refused_while_sigchld_is_ignored_reports_it_and_starts_nothing(self, registered, monkeypatch):
        trees, _ = registered
        executor = self._executor()
        popen = MagicMock(side_effect=AssertionError("The proxy started while SIGCHLD was ignored."))
        # As on POSIX while SIGCHLD is ignored or has a handler.
        monkeypatch.setattr(process_supervision, "_sigchld_changed", lambda: True)

        with patch("siteops.executor.subprocess.Popen", popen), patch("siteops.executor.time.sleep"):
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                assert (session.kubeconfig, session.diagnostic) == (None, OTHER_FAILURE)
                assert session.error == (
                    "Failed to start Arc proxy: Site Ops cannot supervise a process while SIGCHLD is "
                    "ignored or has a handler, because either can discard its exit status. Set SIGCHLD "
                    "to its default action first."
                )
                assert trees._entries == {}
        popen.assert_not_called()
        assert len(_allocated_arc_port_slots) == 0

    @pytest.mark.parametrize("ends", ["stopped", "interrupted"])
    def test_a_proxy_launcher_that_never_ran_leaves_its_tree_before_the_session(self, registered, ends):
        trees, Registered = registered
        executor = self._executor()
        launcher = MagicMock()
        launcher.poll.return_value = None
        launcher.stdout, launcher.stderr = io.StringIO(""), io.StringIO("")
        tree = Registered(
            refuse=process_supervision.ProcessSupervisionError("Site Ops is stopping, so it did not let the process run."),
            interrupt_stop=KeyboardInterrupt() if ends == "interrupted" else None,
        )

        with patch("siteops.executor.subprocess.Popen", MagicMock(return_value=launcher)), \
             patch("siteops.executor.time.sleep"), \
             patch.object(process_supervision, "process_tree", lambda: tree):
            if ends == "interrupted":
                # Its stop is interrupted, and its tree still leaves.
                with pytest.raises(KeyboardInterrupt):
                    with executor._arc_proxy("cluster", "rg", "sub"):
                        pytest.fail("An interrupted start yielded a session.")
            else:
                with executor._arc_proxy("cluster", "rg", "sub") as session:
                    assert "Failed to start Arc proxy" in session.error
                    assert trees._entries == {}
        assert tree.events == ["stop", "close"] and trees._entries == {}
        assert len(_allocated_arc_port_slots) == 0

    def test_probe_timeout_with_proxy_still_running_yields_none(self):
        """Probe returns False but proxy is still alive (bound but unresponsive).
        Engine must terminate the proxy and yield None without retrying."""
        executor = self._executor()
        # Proxy survives, but probe never confirms readiness.
        alive_mock = MagicMock()
        alive_mock.poll.return_value = None  # still running throughout
        alive_mock.wait.return_value = 0
        popen = MagicMock(return_value=alive_mock)
        with patch("siteops.executor.subprocess.Popen", popen), \
             patch("siteops.executor.time.sleep"), \
             patch("siteops.executor._probe_arc_proxy_ready", return_value=False):
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                kubeconfig = session.kubeconfig
                assert kubeconfig is None
        # No retry: only one Popen call.
        assert popen.call_count == 1
        # Termination must have been attempted through the proxy's tree. A
        # regression that drops the request would leak the proxy on every timeout.
        assert alive_mock.send_signal.called, "The proxy's tree must be asked to stop it"
        # The wait must run after the signal so the process is reaped.
        assert alive_mock.wait.called, "proxy_process.wait must be called to reap"

    def test_kubeconfig_temp_file_is_removed_on_exit(self):
        """Regression guard for the per-proxy kubeconfig cleanup.

        The kubeconfig holds a bearer token, so a removed unlink call
        would leak token-bearing temp files for the process lifetime
        without breaking any other test. Patches `os.unlink` and asserts
        it ran with the yielded path after the `with` block exits.
        """
        executor = self._executor()
        popen = self._make_popen_factory([{"poll": None}])
        removed: list[str] = []
        real_unlink = os.unlink

        def record_then_remove(path):
            # The real function is captured before the patch is installed, so
            # this does not call itself. Recorded and then really removed, so
            # the assertion still proves the call while the temp file this test
            # created does not outlive the run.
            removed.append(path)
            real_unlink(path)

        with patch("siteops.executor.subprocess.Popen", popen), \
             patch("siteops.executor.time.sleep"), \
             patch("siteops.executor._probe_arc_proxy_ready", return_value=True), \
             patch("siteops.executor.os.unlink", side_effect=record_then_remove):
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                kubeconfig = session.kubeconfig
                assert isinstance(kubeconfig, str)
                yielded_path = kubeconfig

        assert removed == [yielded_path]
        assert not Path(yielded_path).exists()

    def test_kubeconfig_path_threads_from_mkstemp_into_probe(self):
        """End-to-end wiring: the mkstemp path is passed to the probe
        as `kubeconfig_path` and is the same string yielded to the
        consumer. Guards against a regression where one of the three
        sites (mkstemp, probe kwarg, yield) drifts from the others.
        """
        executor = self._executor()
        popen = self._make_popen_factory([{"poll": None}])
        captured: dict = {}

        def recording_probe(
            proxy_process, port, *, timeout_s=None, kubectl_path=None, kubeconfig_path=None,
            stop_requested=None, launcher_exited=None,
        ):
            captured["kubeconfig_path"] = kubeconfig_path
            return True

        with patch("siteops.executor.subprocess.Popen", popen) as mock_popen, \
             patch("siteops.executor.time.sleep"), \
             patch("siteops.executor._probe_arc_proxy_ready", side_effect=recording_probe):
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                kubeconfig = session.kubeconfig
                yielded_path = kubeconfig

        assert isinstance(yielded_path, str) and yielded_path != ""
        assert captured["kubeconfig_path"] == yielded_path
        # The same path must also reach `az connectedk8s proxy --file <path>`
        # so the proxy writes to the isolated kubeconfig rather than the
        # ambient `~/.kube/config`.
        az_argv = mock_popen.call_args.args[0]
        assert "--file" in az_argv
        assert az_argv[az_argv.index("--file") + 1] == yielded_path


class TestProbeArcProxyReady:
    """Tests for `_probe_arc_proxy_ready`: TCP bind + kubectl readiness probe.

    The probe replaces a fixed-duration sleep so the engine can advance
    as soon as the proxy is responsive AND surface a clear failure when
    the port is bound but the upstream tunnel never establishes. Phase 2
    uses `kubectl get --raw /version` so the readiness signal mirrors
    the engine path the orchestrator runs for `apply`.
    """

    def _alive_proxy(self):
        m = MagicMock()
        m.poll.return_value = None
        return m

    def _dead_proxy(self, exit_code: int = 1):
        m = MagicMock()
        m.poll.return_value = exit_code
        return m

    def _sock_cm(self):
        sock = MagicMock()
        sock.__enter__ = MagicMock(return_value=sock)
        sock.__exit__ = MagicMock(return_value=False)
        return sock

    def _kubectl_run_result(self, returncode: int, stderr: str = ""):
        result = MagicMock()
        result.returncode = returncode
        result.stdout = ""
        result.stderr = stderr
        return result

    def test_returns_true_when_tcp_and_kubectl_succeed_immediately(self):
        """TCP connects on first try, kubectl exits 0. Probe returns True."""
        proxy = self._alive_proxy()
        with patch("siteops.executor.socket.create_connection", return_value=self._sock_cm()), \
             patch("siteops.executor.subprocess.run", return_value=self._kubectl_run_result(0)), \
             patch("siteops.executor.time.sleep"):
            assert _probe_arc_proxy_ready(proxy, 47021, timeout_s=5, kubectl_path="/usr/bin/kubectl") is True

    def test_returns_false_when_proxy_dies_during_tcp_phase(self):
        """Proxy process exits before TCP bind succeeds. Probe returns False fast."""
        proxy = self._dead_proxy(exit_code=1)
        with patch("siteops.executor.socket.create_connection", side_effect=ConnectionRefusedError()), \
             patch("siteops.executor.time.sleep"):
            assert _probe_arc_proxy_ready(proxy, 47021, timeout_s=5, kubectl_path="/usr/bin/kubectl") is False

    def test_returns_false_when_tcp_never_binds(self):
        """TCP refused for the full deadline. Probe must actually iterate
        the refusal-and-retry branch before returning False."""
        proxy = self._alive_proxy()
        with patch("siteops.executor.socket.create_connection", side_effect=ConnectionRefusedError()) as mock_conn, \
             patch("siteops.executor.time.sleep"):
            # Small non-zero timeout. Mocks are no-ops so real wall-clock
            # elapses quickly while the loop exercises the refusal branch.
            assert _probe_arc_proxy_ready(proxy, 47021, timeout_s=0.3, kubectl_path="/usr/bin/kubectl") is False
        # The TCP refusal branch must run at least once. A regression
        # that exits the loop before invoking create_connection would
        # silently turn this assertion into dead code.
        assert mock_conn.call_count >= 1, (
            f"socket.create_connection was never invoked "
            f"(call_count={mock_conn.call_count}). The TCP refusal loop "
            f"is not being exercised"
        )

    def test_returns_false_when_proxy_dies_during_readiness_phase(self):
        """TCP succeeds, then proxy dies before kubectl confirms readiness."""
        proxy = MagicMock()
        # poll() is checked once in the TCP loop (returns None to allow
        # connect) and again at the top of each readiness iteration. The
        # second readiness check returns a non-None exit code.
        proxy.poll.side_effect = [None, None, 1, 1, 1]
        with patch("siteops.executor.socket.create_connection", return_value=self._sock_cm()), \
             patch("siteops.executor.subprocess.run", return_value=self._kubectl_run_result(1, "unable to connect")), \
             patch("siteops.executor.time.sleep"):
            assert _probe_arc_proxy_ready(proxy, 47021, timeout_s=5, kubectl_path="/usr/bin/kubectl") is False

    def test_returns_true_after_multiple_kubectl_failures_then_success(self):
        """The kubectl polling loop must iterate through transient failures
        and accept a later success. This is the whole point of the active
        probe."""
        proxy = self._alive_proxy()
        success = self._kubectl_run_result(0)
        failure = self._kubectl_run_result(1, "Unable to connect to the server: dial tcp 127.0.0.1:47021: connect: connection refused")
        with patch("siteops.executor.socket.create_connection", return_value=self._sock_cm()), \
             patch(
                 "siteops.executor.subprocess.run",
                 side_effect=[failure, failure, failure, success],
             ) as mock_run, \
             patch("siteops.executor.time.sleep"):
            assert _probe_arc_proxy_ready(proxy, 47021, timeout_s=5, kubectl_path="/usr/bin/kubectl") is True
        assert mock_run.call_count == 4

    def test_returns_false_when_kubectl_invocation_keeps_timing_out(self):
        """`subprocess.run` raising `TimeoutExpired` repeatedly counts as
        a transient failure. The probe keeps polling until the overall
        deadline elapses, then returns False."""
        proxy = self._alive_proxy()
        with patch("siteops.executor.socket.create_connection", return_value=self._sock_cm()), \
             patch(
                 "siteops.executor.subprocess.run",
                 side_effect=subprocess.TimeoutExpired(cmd="kubectl", timeout=10),
             ) as mock_run, \
             patch("siteops.executor.time.sleep"):
            assert _probe_arc_proxy_ready(proxy, 47021, timeout_s=0.5, kubectl_path="/usr/bin/kubectl") is False
        # The polling loop runs at least one kubectl invocation before
        # the deadline elapses.
        assert mock_run.call_count >= 1

    def test_returns_false_when_kubectl_not_in_path(self):
        """The probe needs a real kubectl binary. When `shutil.which`
        returns None, the probe fails fast with a clear error rather than
        skipping the readiness signal. Explicit `subprocess.run` mock
        asserts the early-return guard runs before any subprocess call."""
        proxy = self._alive_proxy()
        with patch("siteops.executor.socket.create_connection", return_value=self._sock_cm()), \
             patch("siteops.executor.shutil.which", return_value=None), \
             patch("siteops.executor.subprocess.run") as mock_run, \
             patch("siteops.executor.time.sleep"):
            assert _probe_arc_proxy_ready(proxy, 47021, timeout_s=5) is False
        mock_run.assert_not_called()

    def test_uses_caller_supplied_kubectl_path_without_lookup(self):
        """A caller that has already resolved the kubectl path can pass
        it in to skip the `shutil.which` lookup."""
        proxy = self._alive_proxy()
        with patch("siteops.executor.socket.create_connection", return_value=self._sock_cm()), \
             patch("siteops.executor.subprocess.run", return_value=self._kubectl_run_result(0)) as mock_run, \
             patch("siteops.executor.shutil.which") as mock_which, \
             patch("siteops.executor.time.sleep"):
            assert _probe_arc_proxy_ready(proxy, 47021, timeout_s=5, kubectl_path="/opt/kubectl") is True
        mock_which.assert_not_called()
        # The supplied path is the first element of the subprocess argv.
        called_cmd = mock_run.call_args.args[0]
        assert called_cmd[0] == "/opt/kubectl"

    def test_passes_kubeconfig_path_to_kubectl(self):
        """When the caller supplies a kubeconfig path, the probe passes it
        to kubectl as `--kubeconfig=<path>` so the readiness signal targets
        that specific kubeconfig file rather than the ambient context."""
        proxy = self._alive_proxy()
        with patch("siteops.executor.socket.create_connection", return_value=self._sock_cm()), \
             patch("siteops.executor.subprocess.run", return_value=self._kubectl_run_result(0)) as mock_run, \
             patch("siteops.executor.time.sleep"):
            assert _probe_arc_proxy_ready(
                proxy,
                47021,
                timeout_s=5,
                kubectl_path="/opt/kubectl",
                kubeconfig_path="/tmp/arc-proxy.kubeconfig",
            ) is True
        called_cmd = mock_run.call_args.args[0]
        assert "--kubeconfig=/tmp/arc-proxy.kubeconfig" in called_cmd
        # The flag comes before the kubectl verb so it applies to the call.
        assert called_cmd.index("--kubeconfig=/tmp/arc-proxy.kubeconfig") < called_cmd.index("get")

    def test_omits_kubeconfig_flag_when_path_is_none(self):
        """Without a kubeconfig path the probe relies on default kubectl
        discovery, matching the pre-isolation behavior."""
        proxy = self._alive_proxy()
        with patch("siteops.executor.socket.create_connection", return_value=self._sock_cm()), \
             patch("siteops.executor.subprocess.run", return_value=self._kubectl_run_result(0)) as mock_run, \
             patch("siteops.executor.time.sleep"):
            assert _probe_arc_proxy_ready(proxy, 47021, timeout_s=5, kubectl_path="/opt/kubectl") is True
        called_cmd = mock_run.call_args.args[0]
        assert not any(arg.startswith("--kubeconfig") for arg in called_cmd)


class TestComputeProbePhaseBudget:
    """Tests for `_compute_probe_phase_budget`: the per-phase deadline split.

    Pure-function tests so the math is verified without depending on
    real wall-clock timing in the integration probe tests.
    """

    def test_default_production_budget_reserves_min_for_readiness(self):
        """At the production default (180s), TCP gets 170s and the kubectl
        readiness phase gets the reserved 10s minimum."""
        tcp, total = _compute_probe_phase_budget(180.0)
        assert tcp == 180.0 - _ARC_PROXY_PROBE_READINESS_MIN_BUDGET_S
        assert total == 180.0
        assert total - tcp == _ARC_PROXY_PROBE_READINESS_MIN_BUDGET_S

    def test_small_budget_splits_in_half(self):
        """A small user-supplied timeout splits 50/50 between phases.
        The min-budget cap never exceeds half the total, so both phases
        always get some time."""
        tcp, total = _compute_probe_phase_budget(5.0)
        assert tcp == 2.5
        assert total == 5.0

    def test_at_threshold_min_budget_equals_half(self):
        """At total = 2 * min, the cap exactly equals half."""
        threshold = 2 * _ARC_PROXY_PROBE_READINESS_MIN_BUDGET_S
        tcp, total = _compute_probe_phase_budget(threshold)
        assert tcp == threshold / 2
        assert total == threshold

    def test_just_above_threshold_caps_at_min_budget(self):
        """Just above 2 * min, the readiness reservation caps at the
        constant and TCP gets everything else."""
        total_input = 2 * _ARC_PROXY_PROBE_READINESS_MIN_BUDGET_S + 1.0
        tcp, total = _compute_probe_phase_budget(total_input)
        assert total - tcp == _ARC_PROXY_PROBE_READINESS_MIN_BUDGET_S
        assert tcp == total_input - _ARC_PROXY_PROBE_READINESS_MIN_BUDGET_S

    def test_zero_budget_gives_zero_to_both_phases(self):
        """A zero budget produces zero for both phases. Neither loop runs."""
        tcp, total = _compute_probe_phase_budget(0.0)
        assert tcp == 0.0
        assert total == 0.0


class TestAzureCliUserAgent:
    """Each Azure CLI process names Site Ops without changing this process's environment."""

    AGENT = f"siteops/{__version__} (ci=none; manifest=other)"

    @pytest.fixture(autouse=True)
    def _local_process(self, monkeypatch):
        for name in ("GITHUB_ACTIONS", "TF_BUILD", "CI", "TEAMCITY_VERSION", "SITEOPS_TELEMETRY_OPTOUT"):
            monkeypatch.delenv(name, raising=False)

    def test_every_azure_cli_call_site_carries_the_run_values(self, tmp_workspace, tmp_path, monkeypatch):
        from siteops import arm_resources_azure_cli
        from siteops.arm_resources import ArmResourceError
        from siteops.azure_cli_errors import Command
        from siteops.compilation import TemplateCompilationSession

        monkeypatch.delenv("AZURE_HTTP_USER_AGENT", raising=False)
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        caller = dict(os.environ)
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"
        completed = subprocess.CompletedProcess([], 0, "{}", "")
        process = MagicMock()
        process.poll.return_value = None
        process.wait.return_value = 0
        process.stdout = io.StringIO("")
        process.stderr = io.StringIO("")
        popen = MagicMock(return_value=process)
        recorded = []
        answers = {
            ("version", "--output", "json"): '{"azure-cli": "2.87.0"}',
            ("bicep", "version"): "Bicep CLI version 0.40.2 (abcdef1234)",
        }

        def compile_driver(argv, **options):
            recorded.append(options["env"])
            return subprocess.CompletedProcess(argv, 0, answers[tuple(argv[1:])], "")

        def resource_reader(argv, **options):
            recorded.append(options["env"])
            raise OSError("not started")

        compiler = TemplateCompilationSession(tool_resolver=lambda name: str(tmp_path / name))
        try:
            with azure_cli_run("aio-install"):
                with patch("siteops.process_supervision.run_text", return_value=completed) as run, \
                     patch("siteops.executor.subprocess.Popen", popen), \
                     patch("siteops.executor._probe_arc_proxy_ready", return_value=True), \
                     patch("siteops.executor.os.killpg", create=True), \
                     patch("siteops.executor.os.getpgid", create=True):
                    executor._run_az(["deployment", "group", "show"])
                    probe_azure_cli_extension("/usr/bin/az")
                    with executor._arc_proxy("cluster", "rg", "sub") as session:
                        assert session.kubeconfig is not None
                with patch("siteops.process_supervision.run_text", side_effect=compile_driver):
                    assert compiler.resolve_bicep_compiler().version is not None
                with patch.object(arm_resources_azure_cli.subprocess, "Popen", resource_reader):
                    with pytest.raises(ArmResourceError):
                        arm_resources_azure_cli._run_az(["az", "resource", "show"], command=Command.SDK)
        finally:
            executor.close()
            with _arc_port_lock:
                _allocated_arc_port_slots.clear()

        environments = [
            call.kwargs["env"] for call in (*run.call_args_list, *popen.call_args_list)
        ] + recorded
        assert len(environments) == 6
        assert {env["AZURE_HTTP_USER_AGENT"] for env in environments} == {
            f"siteops/{__version__} (ci=github; manifest=aio-install)",
        }
        assert dict(os.environ) == caller

    @pytest.mark.parametrize("isolated", [False, True], ids=["inherited", "isolated"])
    def test_every_compiler_driver_call_names_site_ops_and_keeps_its_environment(
        self, tmp_path, monkeypatch, isolated,
    ):
        from siteops.compilation import BicepCompilationOptions, TemplateCompilationSession

        monkeypatch.setenv("AZURE_HTTP_USER_AGENT", "pipeline/1.0")
        monkeypatch.setenv("SITEOPS_CALLER_MARKER", "caller")
        explicit = {"PATH": os.environ.get("PATH", ""), "AZURE_CONFIG_DIR": str(tmp_path / "isolated")}
        options = BicepCompilationOptions(environment=tuple(sorted(explicit.items()))) if isolated else None
        caller = dict(os.environ)
        answers = {
            ("version", "--output", "json"): '{"azure-cli": "2.87.0"}',
            ("bicep", "version"): "Bicep CLI version 0.40.2 (abcdef1234)",
        }

        def run(argv, **options):
            return subprocess.CompletedProcess(argv, 0, answers[tuple(argv[1:])], "")

        session = TemplateCompilationSession(
            tool_resolver=lambda name: str(tmp_path / name), bicep_options=options,
        )
        with patch("siteops.process_supervision.run_text", side_effect=run) as driver:
            assert session.resolve_bicep_compiler().version is not None

        # An isolated environment gains only the user agent, and an inherited
        # one keeps the caller's agent ahead of it.
        base = explicit if isolated else caller
        agent = " ".join(filter(None, (base.get("AZURE_HTTP_USER_AGENT"), self.AGENT)))
        assert [call.kwargs["env"] for call in driver.call_args_list] == [
            {**base, "AZURE_HTTP_USER_AGENT": agent},
        ] * 2
        assert dict(os.environ) == caller
        assert options is None or dict(options.environment) == explicit

    def test_an_opt_out_in_the_compiler_environment_adds_nothing(self, tmp_path):
        from siteops.compilation import BicepCompilationOptions, TemplateCompilationSession

        explicit = {
            "PATH": os.environ.get("PATH", ""), "AZURE_HTTP_USER_AGENT": "pipeline/1.0",
            "SITEOPS_TELEMETRY_OPTOUT": "yes",
        }
        session = TemplateCompilationSession(
            tool_resolver=lambda name: str(tmp_path / name),
            bicep_options=BicepCompilationOptions(environment=tuple(sorted(explicit.items()))),
        )
        answers = {
            ("version", "--output", "json"): '{"azure-cli": "2.87.0"}',
            ("bicep", "version"): "Bicep CLI version 0.40.2 (abcdef1234)",
        }

        def run(argv, **options):
            return subprocess.CompletedProcess(argv, 0, answers[tuple(argv[1:])], "")

        with azure_cli_run("aio-install"), \
             patch("siteops.process_supervision.run_text", side_effect=run) as driver:
            assert session.resolve_bicep_compiler().version is not None

        assert [call.kwargs["env"] for call in driver.call_args_list] == [explicit] * 2


class TestExecutionSettingsAreReadWhenUsed:
    """Environment overrides are read by the step that uses them, after import."""

    @pytest.fixture(autouse=True)
    def _isolated_slots(self):
        with _arc_port_lock:
            _allocated_arc_port_slots.clear()
        with patch("siteops.executor.os.killpg", create=True), \
             patch("siteops.executor.os.getpgid", create=True):
            yield
        with _arc_port_lock:
            _allocated_arc_port_slots.clear()

    # Every positive spelling that Python's `int` read at import before.
    @pytest.mark.parametrize(("raw", "expected"), [
        (None, 180), (" 7 ", 7), ("0120", 120), ("+3", 3), ("1_000", 1000), ("\uff17", 7),
        ("\t42\n", 42), ("999999999", 999999999),
    ])
    def test_a_count_is_read_from_the_current_environment(self, monkeypatch, raw, expected):
        if raw is None:
            monkeypatch.delenv("SITEOPS_ARC_PROXY_WAIT", raising=False)
        else:
            monkeypatch.setenv("SITEOPS_ARC_PROXY_WAIT", raw)
        assert ARC_PROXY_STARTUP_WAIT.value() == expected

    @pytest.mark.parametrize("raw", [
        "", "abc", "0", "+0", "-5", "2.5", "1e3", "1__0", "0x10", "1000000000",
        pytest.param("9" * 5000, id="beyond-int-digit-limit"),
    ])
    def test_an_unusable_count_names_the_variable_and_default_without_its_value(self, monkeypatch, raw):
        monkeypatch.setenv("SITEOPS_ARC_PROXY_WAIT", raw)
        with pytest.raises(ExecutionSettingError) as error:
            ARC_PROXY_STARTUP_WAIT.value()
        assert str(error.value) == (
            "SITEOPS_ARC_PROXY_WAIT must be a whole number of seconds from 1 to 999999999. "
            "Correct it, or unset it to use the default of 180."
        )

    def test_the_arc_proxy_uses_the_configured_wait_and_attempts(self, tmp_workspace, monkeypatch):
        monkeypatch.setenv("SITEOPS_ARC_PROXY_WAIT", "7")
        monkeypatch.setenv("SITEOPS_ARC_PROXY_MAX_PORT_RETRIES", "2")
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"
        collisions = []
        for _ in range(3):
            process = MagicMock()
            process.poll.return_value = 1
            process.stdout = io.StringIO("")
            process.stderr = io.StringIO("ERROR: Port 47021 is already in use.")
            collisions.append(process)
        popen = MagicMock(side_effect=collisions)

        try:
            with patch("siteops.executor.subprocess.Popen", popen), \
                 patch("siteops.executor._probe_arc_proxy_ready", return_value=False) as probe:
                with executor._arc_proxy("cluster", "rg", "sub") as session:
                    assert session.kubeconfig is None
        finally:
            executor.close()

        assert popen.call_count == 2
        assert {call.kwargs["timeout_s"] for call in probe.call_args_list} == {7}

    @pytest.mark.parametrize("variable", ["SITEOPS_ARC_PROXY_WAIT", "SITEOPS_ARC_PROXY_MAX_PORT_RETRIES"])
    def test_an_unusable_arc_proxy_setting_fails_before_the_proxy_starts(
        self, tmp_workspace, monkeypatch, caplog, variable,
    ):
        monkeypatch.setenv(variable, "soon")
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"
        popen = MagicMock(side_effect=AssertionError("the proxy must not start"))

        try:
            with patch("siteops.executor.subprocess.Popen", popen), \
                 caplog.at_level(logging.ERROR, logger="siteops.executor"):
                with executor._arc_proxy("cluster", "rg", "sub") as session:
                    assert session.kubeconfig is None
                    error = session.error
            assert list(executor.tmp_dir.iterdir()) == []
        finally:
            executor.close()

        assert error.startswith(f"{variable} must be a whole number of ")
        assert error in caplog.text
        popen.assert_not_called()


class TestArcProxyErrorAttribution:
    """The proxy's own failures are reported, the caller's are not swallowed.

    The success `yield` sits in an `else` clause rather than in the `try`. In
    the `try` it caught whatever the caller's `with` body raised, logged it as
    a startup failure, and destroyed the original exception, so a real fault
    surfaced as `RuntimeError: generator didn't stop after throw()`.
    """

    def _ready_proxy(self):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.pid = 4321
        return proc

    def test_an_exception_from_the_body_reaches_the_caller(self, tmp_path):
        from siteops import executor as ex

        executor = ex.AzCliExecutor(tmp_path)
        executor._az_path = "az"
        executor._kubectl_path = "kubectl"

        with patch.object(ex.subprocess, "Popen", return_value=self._ready_proxy()), patch.object(
            ex, "_probe_arc_proxy_ready", return_value=True
        ), patch.object(ex, "_allocate_arc_port_slot", return_value=18080), patch.object(
            ex, "_release_arc_port_slot"
        ):
            with pytest.raises(ValueError, match="from the caller body"):
                with executor._arc_proxy("cluster", "rg", "sub"):
                    raise ValueError("from the caller body")

    def test_a_startup_failure_still_yields_none(self, tmp_path):
        """The handler still owns real startup failures."""
        from siteops import executor as ex

        executor = ex.AzCliExecutor(tmp_path)
        executor._az_path = "az"
        executor._kubectl_path = "kubectl"

        with patch.object(ex.subprocess, "Popen", side_effect=OSError("cannot spawn")), patch.object(
            ex, "_allocate_arc_port_slot", return_value=18080
        ), patch.object(ex, "_release_arc_port_slot"):
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                kubeconfig = session.kubeconfig
                assert kubeconfig is None


class TestProxyOutputDrainer:
    """The proxy's pipes are drained for as long as it runs.

    Without draining, a proxy that writes more than the operating system's
    pipe buffer blocks on its next write and stops serving. Nothing fails, so
    the deploy presents as a hang. These use a real subprocess, since the
    behavior under test is the operating system's buffer rather than anything
    Python models.
    """

    _BUFFER_OVERRUN_LINES = 20000

    def _chatty_process(self, stream: str = "stderr") -> subprocess.Popen:
        """A process that writes far more than any pipe buffer holds."""
        script = (
            "import sys\n"
            f"for i in range({self._BUFFER_OVERRUN_LINES}):\n"
            f"    sys.{stream}.write('noisy proxy line %d\\n' % i)\n"
            f"sys.{stream}.flush()\n"
        )
        return subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    @pytest.mark.parametrize("stream", ["stdout", "stderr"])
    def test_a_chatty_process_would_block_without_draining(self, stream):
        """Establishes the premise the fix rests on.

        No drainer here. The process cannot finish, because it is blocked
        writing into a pipe nobody is reading. If this ever stops timing out,
        the buffer assumption changed and the fix needs rechecking.

        Both pipes are covered. Either one filling stops the proxy, and a test
        that only ever wrote to stderr let stdout draining be removed without
        anything failing.
        """
        process = self._chatty_process(stream)
        try:
            with pytest.raises(subprocess.TimeoutExpired):
                process.wait(timeout=1)
            assert process.poll() is None, "expected the writer to still be blocked"
        finally:
            process.kill()
            process.wait(timeout=5)

    @pytest.mark.parametrize("stream", ["stdout", "stderr"])
    def test_draining_lets_the_process_finish(self, stream):
        process = self._chatty_process(stream)
        try:
            drainer = _ProxyOutputDrainer(process)
            process.wait(timeout=30)
            drainer.join(timeout=10)

            assert process.returncode == 0
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)

    def test_the_retained_tail_is_bounded_and_keeps_the_end(self):
        """Draining into an unbounded buffer moves the growth into memory.

        The port-in-use retry reads the end of stderr, so the tail is the part
        worth keeping.
        """
        process = self._chatty_process()
        try:
            drainer = _ProxyOutputDrainer(process, max_lines=10)
            process.wait(timeout=30)
            drainer.join(timeout=10)

            lines = drainer.stderr.splitlines()
            assert len(lines) == 10
            assert lines[-1] == f"noisy proxy line {self._BUFFER_OVERRUN_LINES - 1}"
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)

    def test_stderr_survives_for_the_port_in_use_match(self):
        """The reason DEVNULL is not the fix."""
        process = subprocess.Popen(
            [sys.executable, "-c",
             "import sys; sys.stderr.write('ERROR: Port 47020 is already in use.\\n')"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            drainer = _ProxyOutputDrainer(process)
            process.wait(timeout=15)
            drainer.join(timeout=10)

            assert _ARC_PROXY_PORT_IN_USE_PATTERN.search(drainer.stderr)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


class TestArcProxyDrainsFromStart:
    """Draining starts before `_arc_proxy` waits on readiness.

    Ordering, not output. A proxy chatty enough to fill a pipe during startup
    blocks before the readiness probe can succeed, so a drainer constructed
    after the probe protects nothing at the moment it is needed most. Moving
    the drainer after the probe left the executor suite green, which is why
    the order is asserted directly.
    """

    @pytest.fixture(autouse=True)
    def _no_real_signals(self):
        """Cleanup signals a process group, and the mock's pid coerces to 1."""
        with patch("siteops.executor.os.killpg", create=True), \
             patch("siteops.executor.os.getpgid", create=True):
            yield

    def test_the_drainer_starts_before_the_readiness_probe(self, tmp_path):
        events: list[str] = []
        real_init = _ProxyOutputDrainer.__init__

        def recording_init(self, process, *args, **kwargs):
            events.append("drain")
            real_init(self, process, *args, **kwargs)

        def recording_probe(*_args, **_kwargs):
            events.append("probe")
            return True

        proxy = MagicMock()
        proxy.poll.return_value = None
        proxy.stdout = io.StringIO("")
        proxy.stderr = io.StringIO("")

        executor = AzCliExecutor(workspace=tmp_path, dry_run=False)
        executor._az_path = "/usr/bin/az"

        with patch("siteops.executor.subprocess.Popen", return_value=proxy), \
             patch.object(_ProxyOutputDrainer, "__init__", recording_init), \
             patch("siteops.executor._probe_arc_proxy_ready", side_effect=recording_probe):
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                kubeconfig = session.kubeconfig
                assert kubeconfig is not None

        assert events == ["drain", "probe"], (
            f"draining must start before the readiness probe, got {events}"
        )


class TestPortRetrySurvivesABoundedTail:
    """The retry decision cannot depend on the retained tail.

    The tail is bounded, so a proxy that keeps writing after the port error
    pushes that line out of it. Deriving the decision from the tail turned a
    retryable collision into a hard failure once the proxy was chatty enough.
    """

    @staticmethod
    def _creation(options):
        """The executor's process creation options, for a stand-in started in its place.

        It then starts suspended in its new group as the executor starts it. A
        stand-in that ran at once could exit before the executor placed it in
        its job, which refuses an exited process.
        """
        return {name: options[name] for name in ("creationflags", "start_new_session") if name in options}

    def _proxy_writing(self, trailing_lines: int, popen=None, **options) -> subprocess.Popen:
        """Start a proxy that reports a port collision then keeps talking.

        `popen` is injectable because a test that patches
        `subprocess.Popen` to observe the retry would otherwise recurse into
        this helper. `options` are the process creation options of the
        executor's own start.
        """
        script = (
            "import sys\n"
            "sys.stderr.write('ERROR: Port 47020 is already in use.\\n')\n"
            f"for i in range({trailing_lines}):\n"
            "    sys.stderr.write('chatter %d\\n' % i)\n"
        )
        return (popen or subprocess.Popen)(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **options,
        )

    @pytest.mark.parametrize(
        "trailing", [0, 250], ids=["tail-keeps-the-line", "tail-evicts-the-line"]
    )
    def test_the_port_flag_is_set_either_way(self, trailing):
        process = self._proxy_writing(trailing)
        try:
            drainer = _ProxyOutputDrainer(process, max_lines=200)
            process.wait(timeout=30)
            drainer.join(timeout=10)

            assert drainer.port_in_use is True
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)

    def test_the_evicting_case_really_does_evict(self, trailing=250):
        """Guards the test above. If the tail stopped evicting, the parameterized
        case would pass for the wrong reason."""
        process = self._proxy_writing(trailing)
        try:
            drainer = _ProxyOutputDrainer(process, max_lines=200)
            process.wait(timeout=30)
            drainer.join(timeout=10)

            assert not _ARC_PROXY_PORT_IN_USE_PATTERN.search(drainer.stderr)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)

    def test_a_quiet_proxy_does_not_set_the_flag(self):
        process = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stderr.write('starting\\n')"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            drainer = _ProxyOutputDrainer(process)
            process.wait(timeout=30)
            drainer.join(timeout=10)

            assert drainer.port_in_use is False
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)

    @pytest.mark.parametrize(
        ("trailing", "expected_attempts"),
        [(0, ARC_PROXY_MAX_PORT_RETRIES.default), (250, ARC_PROXY_MAX_PORT_RETRIES.default)],
        ids=["tail-keeps-the-line", "tail-evicts-the-line"],
    )
    def test_the_proxy_retries_a_port_collision_however_chatty_it_was(
        self, tmp_path, trailing, expected_attempts
    ):
        """The consumer, not the flag it reads.

        Everything above proves the drainer records the collision. This proves
        `_arc_proxy` acts on that record, which is the behavior an operator
        gets. A consumer that searched the retained tail instead would stop
        after one attempt in the evicting case while every test above stayed
        green.
        """
        attempts: list[subprocess.Popen] = []
        real_popen = subprocess.Popen

        def spawn(*_args, **kwargs):
            process = self._proxy_writing(trailing, popen=real_popen, **self._creation(kwargs))
            attempts.append(process)
            return process

        def probe_once_the_proxy_has_exited(proxy_process, *_args, **_kwargs):
            # The retry branch is only reached after the process exits, so the
            # probe has to wait rather than race it.
            proxy_process.wait(timeout=30)
            return False

        executor = AzCliExecutor(workspace=tmp_path, dry_run=False)
        executor._az_path = "/usr/bin/az"

        try:
            with patch("siteops.executor.subprocess.Popen", side_effect=spawn), \
                 patch(
                     "siteops.executor._probe_arc_proxy_ready",
                     side_effect=probe_once_the_proxy_has_exited,
                 ), \
                 patch("siteops.executor.os.killpg", create=True), \
                 patch("siteops.executor.os.getpgid", create=True):
                with executor._arc_proxy("cluster", "rg", "sub") as session:
                    kubeconfig = session.kubeconfig
                    assert kubeconfig is None, "a port collision every time cannot succeed"

            assert len(attempts) == expected_attempts, (
                f"expected {expected_attempts} attempts, got {len(attempts)}"
            )
        finally:
            for process in attempts:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

    def test_a_failure_that_is_not_a_port_collision_is_not_retried(self, tmp_path):
        """The other direction. Retrying every failure would spend the whole
        retry budget on a proxy that was never going to start."""
        attempts: list[subprocess.Popen] = []
        real_popen = subprocess.Popen

        def spawn(*_args, **kwargs):
            process = real_popen(
                [
                    sys.executable,
                    "-c",
                    "import sys; sys.stderr.write('ERROR: cluster not found\\n');"
                    " sys.exit(1)",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                **self._creation(kwargs),
            )
            attempts.append(process)
            return process

        def probe_once_the_proxy_has_exited(proxy_process, *_args, **_kwargs):
            proxy_process.wait(timeout=30)
            return False

        executor = AzCliExecutor(workspace=tmp_path, dry_run=False)
        executor._az_path = "/usr/bin/az"

        try:
            with patch("siteops.executor.subprocess.Popen", side_effect=spawn), \
                 patch(
                     "siteops.executor._probe_arc_proxy_ready",
                     side_effect=probe_once_the_proxy_has_exited,
                 ), \
                 patch("siteops.executor.os.killpg", create=True), \
                 patch("siteops.executor.os.getpgid", create=True):
                with executor._arc_proxy("cluster", "rg", "sub") as session:
                    kubeconfig = session.kubeconfig
                    assert kubeconfig is None

            assert len(attempts) == 1, (
                f"a non-retryable failure was retried {len(attempts)} times"
            )
        finally:
            for process in attempts:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

    def test_each_retry_takes_a_different_port(self, tmp_path):
        """The retry exists for a port held outside this process, which is the
        case that repeats. Freeing the slot at the point of failure let the
        next allocation return it again, so all three attempts collided on the
        same port while the log said it was moving to the next slot."""
        from siteops.executor import _allocated_arc_port_slots

        ports: list[int] = []
        real_popen = subprocess.Popen
        attempts: list[subprocess.Popen] = []

        def spawn(cmd, *_args, **kwargs):
            ports.append(int(cmd[cmd.index("--port") + 1]))
            process = self._proxy_writing(0, popen=real_popen, **self._creation(kwargs))
            attempts.append(process)
            return process

        def probe_once_the_proxy_has_exited(proxy_process, *_args, **_kwargs):
            proxy_process.wait(timeout=30)
            return False

        executor = AzCliExecutor(workspace=tmp_path, dry_run=False)
        executor._az_path = "/usr/bin/az"
        before = set(_allocated_arc_port_slots)

        try:
            with patch("siteops.executor.subprocess.Popen", side_effect=spawn), \
                 patch(
                     "siteops.executor._probe_arc_proxy_ready",
                     side_effect=probe_once_the_proxy_has_exited,
                 ), \
                 patch("siteops.executor.os.killpg", create=True), \
                 patch("siteops.executor.os.getpgid", create=True):
                with executor._arc_proxy("cluster", "rg", "sub"):
                    pass

            assert len(ports) == ARC_PROXY_MAX_PORT_RETRIES.default
            assert len(set(ports)) == len(ports), f"retried onto the same port: {ports}"
        finally:
            for process in attempts:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

        assert set(_allocated_arc_port_slots) == before, (
            "a slot held across the retries was not released"
        )

    def test_a_failed_startup_does_not_destroy_the_callers_exception(self, tmp_path):
        """The caller's `with` body runs at the yield, so a yield inside the
        `try` puts that body under the startup handler. An exception raised in
        the body was then reported as a startup failure and replaced by
        `RuntimeError: generator didn't stop after throw()`, losing the real
        one. The success path was already moved out for this reason."""
        real_popen = subprocess.Popen
        attempts: list[subprocess.Popen] = []

        def spawn(*_args, **kwargs):
            process = real_popen(
                [sys.executable, "-c", "import sys; sys.stderr.write('nope\\n'); sys.exit(1)"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                **self._creation(kwargs),
            )
            attempts.append(process)
            return process

        def probe_once_the_proxy_has_exited(proxy_process, *_args, **_kwargs):
            proxy_process.wait(timeout=30)
            return False

        executor = AzCliExecutor(workspace=tmp_path, dry_run=False)
        executor._az_path = "/usr/bin/az"

        try:
            with patch("siteops.executor.subprocess.Popen", side_effect=spawn), \
                 patch(
                     "siteops.executor._probe_arc_proxy_ready",
                     side_effect=probe_once_the_proxy_has_exited,
                 ), \
                 patch("siteops.executor.os.killpg", create=True), \
                 patch("siteops.executor.os.getpgid", create=True):
                with pytest.raises(ValueError, match=r"the caller's own failure"):
                    with executor._arc_proxy("cluster", "rg", "sub") as session:
                        kubeconfig = session.kubeconfig
                        assert kubeconfig is None
                        raise ValueError("the caller's own failure")
        finally:
            for process in attempts:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

    def test_output_the_stream_encoding_cannot_represent_keeps_the_reader_alive(self):
        """The proxy is read as UTF-8, which is what the Azure CLI emits.

        The child writes the bytes directly, since an escape in its source
        would be evaluated by whichever shell and interpreter assembled the
        command and could arrive as plain ASCII, leaving this asserting that
        ASCII survives an ASCII decode.
        """
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; sys.stderr.buffer.write(b'proxy \\xc4\\x81 ok\\n')",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            drainer = _ProxyOutputDrainer(process)
            process.wait(timeout=30)
            drainer.join(timeout=10)

            assert process.returncode == 0
            assert "\u0101" in drainer.stderr, (
                "the non-ASCII character was not decoded, so this is not "
                "exercising the encoding the proxy is read with"
            )
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)

    def test_a_stream_that_fails_to_decode_is_reported_and_closed(self, caplog):
        """`UnicodeDecodeError` subclasses `ValueError`, so the order of the two
        handlers decides whether this one runs at all. The Arc proxy's streams
        are opened with `errors="replace"`, so this covers the class rather than
        the current caller, and it is the reader's own contract: end the drain,
        release the stream, and say so."""

        class FailingStream:
            def __init__(self):
                self.closed = False

            def __iter__(self):
                yield "first line\n"
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

            def close(self):
                self.closed = True

        stream = FailingStream()
        process = SimpleNamespace(stdout=None, stderr=stream)

        with caplog.at_level(logging.DEBUG, logger="siteops.executor"):
            drainer = _ProxyOutputDrainer(process)
            drainer.join(timeout=10)

        assert "could not be decoded" in caplog.text
        assert stream.closed, "the reader must release the stream on the way out"
        assert drainer.stderr == "first line\n", "what was read before the failure is kept"

    def test_a_port_error_split_across_writes_is_still_recognized(self):
        """The per-line flag cannot see a message the proxy broke over two
        lines, and the retained tail can, because the pattern's whitespace
        matches a newline. Reading both covers more than either alone."""
        script = (
            "import sys\n"
            "sys.stderr.write('ERROR: Port 47020 is\\n')\n"
            "sys.stderr.write('already in use.\\n')\n"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            drainer = _ProxyOutputDrainer(process, max_lines=200)
            process.wait(timeout=30)
            drainer.join(timeout=10)

            assert not any(
                _ARC_PROXY_PORT_IN_USE_PATTERN.search(line)
                for line in drainer.stderr.splitlines()
            ), "the message has to be genuinely split, or this passes for the wrong reason"
            assert drainer.port_in_use is True
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


class TestTheReadinessProbeReportsSafely:
    """The probe runs against a live cluster and its output reaches a log.

    Its argument vector carries a per-proxy kubeconfig path, which sits in the
    OS temp directory and carries the account name on Windows, and its detail
    is whatever kubectl wrote.
    """

    @contextmanager
    def _bound_port(self):
        """A real listening socket, so the probe reaches its kubectl phase.

        The first phase waits for the port to accept a connection. Without a
        listener the probe spends its whole budget there and never runs the
        kubectl call these tests are about.
        """
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            yield listener.getsockname()[1]
        finally:
            listener.close()

    def test_the_probe_decodes_output_as_utf8(self, tmp_path):
        """kubectl emits UTF-8. Decoding with the locale encoding raises on a
        Windows runner, and the probe catches only a timeout, so the error
        would escape rather than fail the readiness check."""
        seen = {}

        def record(cmd, **kwargs):
            seen.update(kwargs)
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        proxy = MagicMock()
        proxy.poll.return_value = None

        with self._bound_port() as port, \
             patch("siteops.executor.subprocess.run", side_effect=record):
            ready = _probe_arc_proxy_ready(
                proxy,
                port,
                timeout_s=5,
                kubectl_path="/usr/bin/kubectl",
                kubeconfig_path=tmp_path / "kc",
            )

        assert ready is True
        assert seen.get("encoding") == "utf-8"
        assert seen.get("errors") == "replace"

    def test_a_timed_out_probe_does_not_publish_the_kubeconfig_path(
        self, tmp_path, monkeypatch, caplog
    ):
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
        kubeconfig = tmp_path / "siteops-kubeconfig-secretuser"

        proxy = MagicMock()
        proxy.poll.return_value = None

        def always_failing(cmd, **kwargs):
            # Carries what a real authorization failure carries, so the detail
            # is covered as well as the argument vector.
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="",
                stderr=(
                    "error: forbidden: User "
                    "jane.operator@contoso.onmicrosoft.com cannot list nodes in "
                    "subscription 3f2504e0-4f89-11d3-9a0c-0305e82c3301"
                ),
            )

        with self._bound_port() as port, \
             patch("siteops.executor.subprocess.run", side_effect=always_failing), \
             patch("siteops.executor.time.sleep"), \
             caplog.at_level(logging.ERROR, logger="siteops.executor"):
            ready = _probe_arc_proxy_ready(
                proxy,
                port,
                timeout_s=2,
                kubectl_path="/usr/bin/kubectl",
                kubeconfig_path=kubeconfig,
            )

        assert ready is False
        assert "secretuser" not in caplog.text
        assert "Last observation: kubectl exited with code 1" in caplog.text
        assert "jane.operator" not in caplog.text
        assert "3f2504e0-4f89-11d3-9a0c-0305e82c3301" not in caplog.text
        assert "forbidden" not in caplog.text

    def test_an_actual_readiness_call_timeout_keeps_the_timeout_observation(
        self, tmp_path, monkeypatch, caplog,
    ):
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
        proxy = MagicMock()
        proxy.poll.return_value = None
        with self._bound_port() as port, \
             patch("siteops.executor.time.monotonic", side_effect=[0, 0, 0, 0, 2]), \
             patch("siteops.executor._wait_or_stop", return_value=False), \
             patch("siteops.executor.subprocess.run", side_effect=subprocess.TimeoutExpired(
                 "kubectl", 2, stderr="FactoryBlue PRIVATE_PROVIDER_STDERR",
             )), \
             caplog.at_level(logging.ERROR, logger="siteops.executor"):
            ready = _probe_arc_proxy_ready(
                proxy, port, timeout_s=2, kubectl_path="/usr/bin/kubectl",
                kubeconfig_path=tmp_path / "FactoryBlue",
            )
        assert ready is False
        assert "Last observation: kubectl invocation timed out at 2.0s" in caplog.text
        assert "kubectl exited with code" not in caplog.text
        assert "FactoryBlue" not in caplog.text and "PRIVATE_PROVIDER_STDERR" not in caplog.text


class TestTheWorkspaceStaysReadOnly:
    """The engine writes no transient file into the deployment workspace.

    The workspace holds authored inputs. An engine that writes into it makes
    the deployment source mutable, which is what blocks acquiring an immutable
    copy of it.
    """

    def test_constructing_an_executor_creates_nothing(
        self, tmp_workspace, engine_temp_root
    ):
        before = relative_tree(tmp_workspace)

        executor = AzCliExecutor(workspace=tmp_workspace)

        assert relative_tree(tmp_workspace) == before
        assert relative_tree(engine_temp_root) == set()
        assert executor._scratch_dir is None

    def test_reading_executor_properties_creates_nothing(
        self, tmp_workspace, engine_temp_root
    ):
        """Describing a deployment resolves tools and roots but allocates no
        scratch. Only an operation that stages a file may allocate."""
        before = relative_tree(tmp_workspace)
        executor = AzCliExecutor(workspace=tmp_workspace)

        with patch("siteops.executor.shutil.which", return_value=None):
            assert executor.az_path is None
            assert executor.kubectl_path is None
        paths = executor.runtime_paths

        assert paths.temp_root == engine_temp_root
        assert relative_tree(tmp_workspace) == before
        assert relative_tree(engine_temp_root) == set()

    def test_a_dry_run_kubectl_apply_creates_nothing(
        self, tmp_workspace, engine_temp_root
    ):
        before = relative_tree(tmp_workspace)
        executor = AzCliExecutor(workspace=tmp_workspace, dry_run=True)

        result = executor.kubectl_apply(
            cluster_name="cluster",
            resource_group="rg",
            subscription="sub",
            files=["https://example.com/config.yaml"],
            step_name="step-1",
            site_name="site-1",
        )

        assert result.success is True
        assert relative_tree(tmp_workspace) == before
        assert relative_tree(engine_temp_root) == set()

    def test_a_deployment_writes_its_parameters_outside_the_workspace(
        self, tmp_workspace, sample_bicep_template, engine_temp_root, monkeypatch
    ):
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")
        before = relative_tree(tmp_workspace)

        responses = [_SUBMIT_OK, _show_result("Succeeded", outputs={})]
        try:
            with patch.object(executor, "_run_az", side_effect=responses):
                result = executor.deploy_resource_group(
                    subscription="sub-123",
                    resource_group="rg-test",
                    template_path=sample_bicep_template,
                    parameters={"location": "eastus"},
                    deployment_name="test-deploy",
                    step_name="step-1",
                    site_name="site-1",
                )

            assert result.success is True
            assert relative_tree(tmp_workspace) == before
            assert not (tmp_workspace / ".siteops").exists()
            assert executor.tmp_dir.parent == engine_temp_root
        finally:
            executor.close()


class TestEngineScratchAllocation:
    """Allocation is lazy, private, unique, and owned by one executor."""

    def test_an_explicit_temp_root_is_honored(self, tmp_workspace, tmp_path, monkeypatch):
        selected = tmp_path / "selected" / "temp"
        monkeypatch.setenv(TEMP_DIR_ENV, str(selected))
        executor = AzCliExecutor(workspace=tmp_workspace)

        try:
            scratch = executor.tmp_dir

            assert scratch.parent == selected, (
                "a temp root that does not exist yet is created, not ignored"
            )
        finally:
            executor.close()

    def test_injected_runtime_paths_win_over_the_environment(
        self, tmp_workspace, tmp_path, engine_temp_root
    ):
        injected = RuntimePaths(
            temp_root=tmp_path / "injected-temp",
        )
        executor = AzCliExecutor(workspace=tmp_workspace, runtime_paths=injected)

        try:
            scratch = executor.tmp_dir

            assert scratch.parent == injected.temp_root
            assert relative_tree(engine_temp_root) == set()
        finally:
            executor.close()

    @pytest.mark.skipif(os.name != "posix", reason="POSIX mode, Windows uses ACLs")
    def test_scratch_is_owner_only_from_creation(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)
        try:
            assert stat.S_IMODE(executor.tmp_dir.stat().st_mode) == 0o700
        finally:
            executor.close()

    @pytest.mark.skipif(os.name != "posix", reason="POSIX mode, Windows uses ACLs")
    def test_a_parameter_file_is_owner_only_from_creation(self, tmp_workspace):
        """Resolved parameters can carry a secret, so there is no readable
        window between creation and a later chmod."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        try:
            params_path = executor._write_params_file({"k": "v"}, "step", "site")

            assert stat.S_IMODE(params_path.stat().st_mode) == 0o600
        finally:
            executor.close()

    def test_a_supplied_temp_root_keeps_its_own_permissions(
        self, tmp_workspace, engine_temp_root
    ):
        before = engine_temp_root.stat().st_mode
        executor = AzCliExecutor(workspace=tmp_workspace)

        try:
            executor._write_params_file({"k": "v"}, "step", "site")

            assert engine_temp_root.stat().st_mode == before
        finally:
            executor.close()

    def test_a_parameter_file_is_not_named_after_authored_text(self, tmp_workspace):
        """A site or step name is authored input. Using it as a file name lets
        it traverse, collide, or carry a character the platform rejects."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        try:
            params_path = executor._write_params_file(
                {"k": "v"},
                "../../escaped-step",
                "../../escaped-site",
            )

            assert params_path.parent == executor.tmp_dir
            assert "escaped" not in params_path.name
            assert params_path.name.startswith("params-")
            assert params_path.name.endswith(".json")
        finally:
            executor.close()

    def test_two_writes_never_collide(self, tmp_workspace):
        """Same site, same step, same second: the names still differ."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        try:
            first = executor._write_params_file({"k": "1"}, "step", "site")
            second = executor._write_params_file({"k": "2"}, "step", "site")

            assert first != second
            assert first.exists() and second.exists()
        finally:
            executor.close()

    def test_concurrent_executors_allocate_distinct_scratch(
        self, tmp_workspace, engine_temp_root
    ):
        executors = [AzCliExecutor(workspace=tmp_workspace) for _ in range(8)]
        allocated: list[Path] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(len(executors))

        def allocate(executor):
            try:
                barrier.wait(timeout=10)
                allocated.append(executor.tmp_dir)
            except BaseException as error:  # surfaced below
                errors.append(error)

        threads = [
            threading.Thread(target=allocate, args=(executor,)) for executor in executors
        ]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

            assert errors == []
            assert len(allocated) == len(executors)
            assert len(set(allocated)) == len(executors)
            assert all(path.parent == engine_temp_root for path in allocated)
        finally:
            for executor in executors:
                executor.close()

    def test_one_executor_allocates_once_under_concurrency(self, tmp_workspace):
        """Double-checked lazy allocation: parallel first uses share one
        directory rather than orphaning the loser's."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        seen: list[Path] = []
        barrier = threading.Barrier(8)

        def allocate():
            barrier.wait(timeout=10)
            seen.append(executor.tmp_dir)

        threads = [threading.Thread(target=allocate) for _ in range(8)]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

            assert len(seen) == 8
            assert len(set(seen)) == 1
            assert len(list(executor.runtime_paths.temp_root.iterdir())) == 1
        finally:
            executor.close()


class TestEngineScratchRelease:
    """`close()` releases what this executor created, and nothing else."""

    def test_close_removes_only_engine_owned_scratch(
        self, tmp_workspace, engine_temp_root
    ):
        operator_file = engine_temp_root / "operator-owned.txt"
        operator_file.write_text("keep me", encoding="utf-8")
        root_mode_before = engine_temp_root.stat().st_mode

        executor = AzCliExecutor(workspace=tmp_workspace)
        scratch = executor.tmp_dir
        executor._write_params_file({"k": "v"}, "step", "site")

        executor.close()

        assert not scratch.exists()
        assert engine_temp_root.exists(), "the caller's root is not the engine's to delete"
        assert operator_file.read_text(encoding="utf-8") == "keep me"
        assert engine_temp_root.stat().st_mode == root_mode_before

    def test_close_without_an_allocation_is_a_no_op(self, tmp_workspace, engine_temp_root):
        executor = AzCliExecutor(workspace=tmp_workspace)

        executor.close()

        assert engine_temp_root.exists()
        assert relative_tree(engine_temp_root) == set()

    def test_close_is_repeatable(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)
        scratch = executor.tmp_dir

        executor.close()
        executor.close()

        assert not scratch.exists()

    def test_the_executor_still_works_after_close(self, tmp_workspace):
        """A reused executor allocates a fresh directory rather than writing
        into a released one."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        try:
            first = executor.tmp_dir
            executor.close()

            second = executor.tmp_dir
            params_path = executor._write_params_file({"k": "v"}, "step", "site")

            assert second != first
            assert second.exists()
            assert params_path.parent == second
        finally:
            executor.close()

    def test_a_cleanup_failure_is_reported_and_not_raised(self, tmp_workspace, caplog):
        """`close()` runs in a `finally` around real work, so raising here
        would replace the deployment's own error."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        scratch = executor.tmp_dir

        with patch(
            "siteops.executor.shutil.rmtree",
            side_effect=OSError(39, "Directory not empty", str(scratch)),
        ), caplog.at_level(logging.WARNING, logger="siteops.executor"):
            executor.close()

        assert "Directory not empty" in caplog.text
        assert scratch.name in caplog.text
        assert str(scratch.parent) not in caplog.text, (
            "a private path is reported bounded, not with its account-bearing prefix"
        )
        # The real directory is still there. Remove it so the test leaves none.
        executor._scratch_dir = scratch
        executor.close()
        assert not scratch.exists()


class TestTransientDeploymentFilesAreReleased:
    """A parameter file holds resolved secrets. No path may leak one."""

    def _executor(self, workspace, monkeypatch):
        executor = AzCliExecutor(workspace=workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")
        return executor

    def test_no_parameter_file_survives_a_successful_deployment(
        self, tmp_workspace, sample_bicep_template, monkeypatch
    ):
        executor = self._executor(tmp_workspace, monkeypatch)
        try:
            responses = [_SUBMIT_OK, _show_result("Succeeded", outputs={})]
            with patch.object(executor, "_run_az", side_effect=responses):
                result = executor.deploy_resource_group(
                    subscription="sub-123",
                    resource_group="rg-test",
                    template_path=sample_bicep_template,
                    parameters={"location": "eastus"},
                    deployment_name="test-deploy",
                    step_name="step-1",
                    site_name="site-1",
                )

            assert result.success is True
            assert list(executor.tmp_dir.iterdir()) == []
        finally:
            executor.close()

    def test_the_parameter_file_is_gone_before_the_poll(
        self, tmp_workspace, sample_bicep_template, monkeypatch
    ):
        """Eager deletion: ARM holds the parameters inline after the submit, so
        the file must not survive for the whole poll deadline."""
        executor = self._executor(tmp_workspace, monkeypatch)
        observed: list[list[str]] = []
        responses = [_SUBMIT_OK, _show_result("Succeeded", outputs={})]

        def record(args, **kwargs):
            observed.append(sorted(p.name for p in executor.tmp_dir.iterdir()))
            return responses[len(observed) - 1]

        try:
            with patch.object(executor, "_run_az", side_effect=record):
                executor.deploy_resource_group(
                    subscription="sub-123",
                    resource_group="rg-test",
                    template_path=sample_bicep_template,
                    parameters={"location": "eastus"},
                    deployment_name="test-deploy",
                    step_name="step-1",
                    site_name="site-1",
                )

            assert len(observed[0]) == 1, "the submit needs the parameter file"
            assert observed[1] == [], "the poll must not hold the parameter file"
        finally:
            executor.close()

    def test_no_parameter_file_survives_a_failed_deployment(
        self, tmp_workspace, sample_bicep_template, monkeypatch
    ):
        executor = self._executor(tmp_workspace, monkeypatch)
        try:
            failure = ToolCallResult(False, "", "ERROR: Deployment template validation failed.")
            with patch.object(executor, "_run_az", side_effect=[failure]):
                result = executor.deploy_resource_group(
                    subscription="sub-123",
                    resource_group="rg-test",
                    template_path=sample_bicep_template,
                    parameters={"location": "eastus"},
                    deployment_name="test-deploy",
                    step_name="step-1",
                    site_name="site-1",
                )

            assert result.success is False
            assert list(executor.tmp_dir.iterdir()) == []
        finally:
            executor.close()

    def test_no_parameter_file_survives_a_submit_timeout(
        self, tmp_workspace, sample_bicep_template, monkeypatch
    ):
        executor = self._executor(tmp_workspace, monkeypatch)
        sentinel = ENGINE_TIMEOUT_SENTINEL.format(
            timeout=DEFAULT_DEPLOYMENT_SUBMIT_TIMEOUT_SECONDS
        )
        try:
            responses = [ToolCallResult(False, "", sentinel), _show_result("Succeeded", outputs={})]
            with patch.object(executor, "_run_az", side_effect=responses):
                result = executor.deploy_resource_group(
                    subscription="sub-123",
                    resource_group="rg-test",
                    template_path=sample_bicep_template,
                    parameters={"location": "eastus"},
                    deployment_name="test-deploy",
                    step_name="step-1",
                    site_name="site-1",
                )

            assert result.success is True
            assert list(executor.tmp_dir.iterdir()) == []
        finally:
            executor.close()

    def test_no_parameter_file_survives_a_cancelled_run(
        self, tmp_workspace, sample_bicep_template, monkeypatch
    ):
        """Ctrl-C during a deployment still runs the release path."""
        executor = self._executor(tmp_workspace, monkeypatch)
        try:
            with patch.object(executor, "_run_az", side_effect=KeyboardInterrupt()):
                with pytest.raises(KeyboardInterrupt):
                    executor.deploy_resource_group(
                        subscription="sub-123",
                        resource_group="rg-test",
                        template_path=sample_bicep_template,
                        parameters={"location": "eastus"},
                        deployment_name="test-deploy",
                        step_name="step-1",
                        site_name="site-1",
                    )

            assert list(executor.tmp_dir.iterdir()) == []
        finally:
            executor.close()

    def test_a_write_failure_leaves_no_half_written_file(self, tmp_workspace):
        """A value that will not serialize fails after the file exists."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        try:
            with pytest.raises(TypeError):
                executor._write_params_file({"k": object()}, "step", "site")

            assert list(executor.tmp_dir.iterdir()) == []
        finally:
            executor.close()

    def test_a_deployment_without_parameters_allocates_nothing(
        self, tmp_workspace, sample_bicep_template, engine_temp_root, monkeypatch
    ):
        executor = self._executor(tmp_workspace, monkeypatch)
        try:
            responses = [_SUBMIT_OK, _show_result("Succeeded", outputs={})]
            with patch.object(executor, "_run_az", side_effect=responses):
                result = executor.deploy_resource_group(
                    subscription="sub-123",
                    resource_group="rg-test",
                    template_path=sample_bicep_template,
                    parameters={},
                    deployment_name="test-deploy",
                    step_name="step-1",
                    site_name="site-1",
                )

            assert result.success is True
            assert executor._scratch_dir is None
            assert relative_tree(engine_temp_root) == set()
        finally:
            executor.close()


class TestAnUnusableTempRootFailsClearly:
    """An explicitly selected root is an instruction, not a suggestion."""

    @pytest.mark.parametrize(
        "value",
        ["", "   ", "relative/path", "./also-relative"],
    )
    def test_an_unsupported_temp_dir_value_is_rejected(
        self, tmp_workspace, monkeypatch, value
    ):
        monkeypatch.setenv(TEMP_DIR_ENV, value)
        executor = AzCliExecutor(workspace=tmp_workspace)

        with pytest.raises(RuntimePathError) as error:
            executor.tmp_dir

        assert TEMP_DIR_ENV in str(error.value)

    def test_an_unusable_temp_dir_fails_the_deployment_rather_than_the_engine(
        self, tmp_workspace, sample_bicep_template, monkeypatch
    ):
        monkeypatch.setenv(TEMP_DIR_ENV, "relative/path")
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        with patch.object(executor, "_run_az") as mock_az:
            result = executor.deploy_resource_group(
                subscription="sub-123",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={"location": "eastus"},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is False
        assert TEMP_DIR_ENV in result.error
        assert not mock_az.called, "nothing may be submitted without its parameters"

    def test_an_unusable_temp_dir_fails_the_arc_proxy_cleanly(
        self, tmp_workspace, monkeypatch
    ):
        monkeypatch.setenv(TEMP_DIR_ENV, "relative/path")
        executor = AzCliExecutor(workspace=tmp_workspace)
        monkeypatch.setattr(executor, "_az_path", "/usr/bin/az")

        with patch("siteops.executor.subprocess.Popen") as popen:
            with executor._arc_proxy("cluster", "rg", "sub") as session:
                kubeconfig = session.kubeconfig
                assert kubeconfig is None

        popen.assert_not_called()


class TestTheArcProxyKubeconfigIsEngineOwned:
    """The per-proxy kubeconfig holds a bearer token and is transient."""

    def _running_proxy(self):
        process = MagicMock()
        process.poll.return_value = None
        process.stdout = io.StringIO("")
        process.stderr = io.StringIO("")
        return MagicMock(return_value=process)

    def test_the_kubeconfig_lives_in_engine_scratch_and_is_released(
        self, tmp_workspace, engine_temp_root
    ):
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"

        try:
            with patch("siteops.executor.subprocess.Popen", self._running_proxy()), \
                 patch("siteops.executor.time.sleep"), \
                 patch("siteops.executor._probe_arc_proxy_ready", return_value=True):
                with executor._arc_proxy("cluster", "rg", "sub") as session:
                    kubeconfig = session.kubeconfig
                    assert kubeconfig is not None
                    kubeconfig_path = Path(kubeconfig)

                    assert kubeconfig_path.parent == executor.tmp_dir
                    assert kubeconfig_path.parent.parent == engine_temp_root
                    assert not (tmp_workspace / ".siteops").exists()

            assert not kubeconfig_path.exists(), (
                "a token-bearing file must not outlive the proxy"
            )
        finally:
            executor.close()

        assert not kubeconfig_path.parent.exists()
        assert engine_temp_root.exists()

    def test_the_kubeconfig_is_released_when_the_proxy_never_starts(
        self, tmp_workspace, engine_temp_root
    ):
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"
        failed = MagicMock()
        failed.poll.return_value = 1
        failed.stdout = io.StringIO("")
        failed.stderr = io.StringIO("ERROR: Authentication failed.")

        try:
            with patch(
                "siteops.executor.subprocess.Popen", MagicMock(return_value=failed)
            ), patch("siteops.executor.time.sleep"), \
                 patch("siteops.executor._probe_arc_proxy_ready", return_value=False):
                with executor._arc_proxy("cluster", "rg", "sub") as session:
                    kubeconfig = session.kubeconfig
                    assert kubeconfig is None

            assert list(executor.tmp_dir.iterdir()) == []
        finally:
            executor.close()


# Azure CLI stderr captured for a subscription that the account signed in to
# Azure CLI cannot see. Azure CLI rejects it locally, before any request
# reaches Azure.
_SUBSCRIPTION_NOT_FOUND_STDERR = (
    "ERROR: Subscription '00000000-0000-0000-0000-000000000001' not found. "
    "Check the spelling and casing and try again.\n"
)
_TENANT_LEVEL_ACCOUNT_STDERR = (
    "ERROR: Subscription '00000000-0000-0000-0000-000000000001' not found. "
    "Profile has tenant-level account only.\n"
)
# What `az connectedk8s proxy` prints when the extension is missing and stdin
# cannot answer its install prompt.
_EXTENSION_PROMPT_REFUSED_STDERR = (
    "ERROR: The command requires the extension connectedk8s. Unable to prompt "
    "for extension install confirmation as no tty available. Run 'az config "
    "set extension.use_dynamic_install=yes_without_prompt' to allow installing "
    "extensions without prompt.\n"
)
_EXTENSION_NOT_INSTALLED_STDERR = (
    "ERROR: The extension connectedk8s is not installed. Please install the "
    "extension via `az extension add -n connectedk8s`.\n"
)
# Captured on Windows, where the null device counts as a terminal: Azure CLI
# writes its install question to stdout and then fails reading the answer.
_EXTENSION_PROMPT_WINDOWS_STDOUT = (
    "The command requires the extension connectedk8s. Do you want to install it "
    "now? The command will continue to run after the extension is installed. "
    "(Y/n): "
)
_END_OF_INPUT_STDERR = (
    "ERROR: The command failed with an unexpected error. Here is the traceback:\n"
    "ERROR: EOF when reading a line\n"
    "Traceback (most recent call last):\n"
    '  File "knack/prompting.py", line 22, in _input\n'
    "EOFError: EOF when reading a line\n"
)
# Captured with `extension.use_dynamic_install` set to `no`.
_EXTENSION_NOT_RECOGNIZED_STDERR = (
    "ERROR: 'connectedk8s' is misspelled or not recognized by the system.\n"
    "If the command is from an extension, please make sure the corresponding "
    "extension is installed.\n"
)
# Azure CLI's question for a template parameter without a value, and its error
# where stdin is not a terminal.
_PARAMETER_PROMPT_STDOUT = "Please provide string value for 'location' (? for help): "
_MISSING_PARAMETERS_STDERR = "ERROR: Missing input parameters: location\n"


class TestAzureCliNeverWaitsForInput:
    """Every `az` process gets empty stdin, so a prompt fails instead of blocking."""

    @pytest.fixture(autouse=True)
    def _isolated_slots(self):
        with _arc_port_lock:
            _allocated_arc_port_slots.clear()
        with patch("siteops.executor.os.killpg", create=True), \
             patch("siteops.executor.os.getpgid", create=True):
            yield
        with _arc_port_lock:
            _allocated_arc_port_slots.clear()

    def test_run_az_gives_az_empty_stdin(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)
        # The interpreter stands in for `az` and reports what it reads from stdin.
        executor._az_path = sys.executable

        call = executor._run_az(["-c", "import sys; print(repr(sys.stdin.read()))"], timeout=30)

        assert call.success and call.stdout.strip() == "''"

    def test_arc_proxy_gives_az_empty_stdin(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"
        process = MagicMock()
        process.poll.return_value = None
        process.wait.return_value = 0
        process.stdout = io.StringIO("")
        process.stderr = io.StringIO("")
        popen = MagicMock(return_value=process)

        try:
            with patch("siteops.executor.subprocess.Popen", popen), \
                 patch("siteops.executor._probe_arc_proxy_ready", return_value=True):
                with executor._arc_proxy("cluster", "rg", "sub") as session:
                    kubeconfig = session.kubeconfig
                    assert kubeconfig is not None
        finally:
            executor.close()

        assert popen.call_args.kwargs["stdin"] is subprocess.DEVNULL


class TestKubectlNeverWaitsForInput:
    """Every kubectl process gets empty stdin, so a prompt fails instead of blocking."""

    def test_run_kubectl_gives_kubectl_empty_stdin(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._kubectl_path = "/usr/bin/kubectl"
        completed = subprocess.CompletedProcess([], 0, "", "")

        with patch("siteops.executor.subprocess.run", return_value=completed) as run:
            executor._run_kubectl(["apply", "-f", "config.yaml"], kubeconfig="proxy.kubeconfig")

        assert run.call_args.kwargs["stdin"] is subprocess.DEVNULL

    def test_the_readiness_probe_gives_kubectl_empty_stdin(self):
        proxy = MagicMock()
        proxy.poll.return_value = None
        connection = MagicMock()
        connection.__enter__ = MagicMock(return_value=connection)
        connection.__exit__ = MagicMock(return_value=False)
        completed = subprocess.CompletedProcess([], 0, "", "")

        with patch("siteops.executor.socket.create_connection", return_value=connection), \
             patch("siteops.executor.subprocess.run", return_value=completed) as run:
            assert _probe_arc_proxy_ready(proxy, 47021, timeout_s=5, kubectl_path="/usr/bin/kubectl")

        assert run.call_args.kwargs["stdin"] is subprocess.DEVNULL


class TestArcProxyProcessGroup:
    """The proxy starts in its own process group, so cleanup stops it as one."""

    def test_a_proxy_that_exited_keeps_its_group_until_the_stop_ends_what_it_left(self, monkeypatch):
        # The launcher exited by itself, and a process it started still runs in its group.
        launcher = PosixLauncher()
        launcher.exited = True
        system = PosixSystem(monkeypatch, launcher, {launcher.pid + 1: (launcher.pid, "S")})
        with recording_warnings() as recorder:
            ended = _stop_arc_proxy(launcher, "FactoryBlue", process_supervision.PosixProcessGroup())
        # Reaped only after the group signal, so the group ID could not name another group.
        assert ended and launcher.events == [("killpg", 9), "reap"]
        assert system.members[launcher.pid + 1][1] == "Z"
        assert recorder.documents() == []

    @staticmethod
    def _asked_group(monkeypatch, reaped):
        """A running launcher's group, and the requests and waits its tree gets, in order.

        With `reaped`, something else reaps the launcher right before the
        request, so the check just before the signal finds no child, as after
        a SIGCHLD handler reaped it.
        """
        launcher = PosixLauncher()
        launcher.stdout, launcher.stderr = io.StringIO(""), io.StringIO("")
        system = PosixSystem(monkeypatch, launcher, {launcher.pid + 1: (launcher.pid, "S")})
        # A member left in a group Site Ops cannot signal makes the stop unconfirmed, without the full wait.
        monkeypatch.setattr(process_supervision, "STOP_SECONDS", 0.2)
        tree, requests = process_supervision.PosixProcessGroup(), []
        ask, wait = tree.ask_to_stop, tree.wait_for_launcher

        def reaped_then_asked(process):
            requests.append("ask")
            system.reaped_elsewhere = reaped
            return ask(process)

        def recorded_wait(process, timeout):
            requests.append(timeout)
            wait(process, timeout)

        monkeypatch.setattr(tree, "ask_to_stop", reaped_then_asked)
        monkeypatch.setattr(tree, "wait_for_launcher", recorded_wait)
        return launcher, system, tree, requests

    @staticmethod
    def _assert_asked_only_while_the_group_was_its_own(launcher, system, requests, reaped, recorder):
        if reaped:
            # One request, with no signal and no wait, and the member left makes the end unconfirmed.
            assert (system.signals, launcher.events, requests) == ([], [], ["ask"])
            assert system.members[launcher.pid + 1][1] == "S"
            assert [document["code"] for document in recorder.documents()] == [ARC_PROXY_EXIT_UNCONFIRMED]
        else:
            # SIGTERM to the launcher's own group, then SIGKILL, and the reap only after both.
            assert system.signals == [(launcher.pid, signal.SIGTERM), (launcher.pid, 9)]
            assert launcher.events == [("killpg", signal.SIGTERM), ("killpg", 9), "reap"]
            assert requests == ["ask", 5] and system.members[launcher.pid + 1][1] == "Z"
            assert recorder.documents() == []

    @pytest.mark.parametrize("reaped", [False, True], ids=["running", "reaped-before-the-request"])
    def test_the_stop_asks_a_proxys_group_only_while_its_launcher_is_unreaped(self, monkeypatch, reaped):
        launcher, system, tree, requests = self._asked_group(monkeypatch, reaped)
        with recording_warnings() as recorder:
            ended = _stop_arc_proxy(launcher, "FactoryBlue", tree)
        assert ended is not reaped
        self._assert_asked_only_while_the_group_was_its_own(launcher, system, requests, reaped, recorder)

    @pytest.mark.parametrize("reaped", [False, True], ids=["running", "reaped-before-the-request"])
    def test_a_startup_timeout_asks_a_proxys_group_only_while_its_launcher_is_unreaped(
        self, tmp_workspace, monkeypatch, reaped,
    ):
        launcher, system, tree, requests = self._asked_group(monkeypatch, reaped)
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"
        try:
            with patch("siteops.executor.subprocess.Popen", return_value=launcher), \
                 patch.object(process_supervision, "process_tree", lambda: tree), \
                 patch("siteops.executor._probe_arc_proxy_ready", return_value=False), \
                 patch("siteops.executor._arc_proxy_port_open", return_value=False), \
                 recording_warnings() as recorder:
                with executor._arc_proxy("FactoryBlue", "rg", "sub") as session:
                    assert session.kubeconfig is None and session.diagnostic.category == "timeout"
                    # The timeout asked before the session, and waited only when the request was sent.
                    assert requests == (["ask"] if reaped else ["ask", 5])
        finally:
            executor.close()
        # The final stop finds the launcher exited, so it asks nothing more.
        self._assert_asked_only_while_the_group_was_its_own(launcher, system, requests, reaped, recorder)

    @pytest.fixture(autouse=True)
    def _isolated_slots(self):
        with _arc_port_lock:
            _allocated_arc_port_slots.clear()
        yield
        with _arc_port_lock:
            _allocated_arc_port_slots.clear()

    @pytest.mark.parametrize("platform", [
        "posix",
        pytest.param("nt", marks=pytest.mark.skipif(os.name != "nt", reason="Windows process flags")),
    ])
    def test_the_proxy_gets_a_new_group_without_a_child_callback(self, tmp_workspace, platform):
        # Replaces only the executor's and the supervisor's `os` names, never the shared module.
        platform_os = SimpleNamespace(**{
            **vars(os), "name": platform, "setsid": MagicMock(),
            "killpg": MagicMock(), "getpgid": MagicMock(return_value=12345),
        })
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"
        process = MagicMock()
        process.poll.return_value = None
        process.wait.return_value = 0
        process.stdout = io.StringIO("")
        process.stderr = io.StringIO("")
        popen = MagicMock(return_value=process)

        try:
            with patch("siteops.executor.os", platform_os), \
                 patch("siteops.process_supervision.os", platform_os), \
                 patch("siteops.executor.subprocess.Popen", popen), \
                 patch("siteops.executor._probe_arc_proxy_ready", return_value=True):
                with executor._arc_proxy("cluster", "rg", "sub") as session:
                    assert session.kubeconfig is not None
        finally:
            executor.close()

        options = popen.call_args.kwargs
        assert "preexec_fn" not in options
        if platform == "nt":
            # Suspended until it joins the job, and in a group that CTRL_BREAK_EVENT can reach.
            assert options["creationflags"] == (
                subprocess.CREATE_NEW_PROCESS_GROUP | process_supervision._CREATE_SUSPENDED
            )
            assert "start_new_session" not in options
        else:
            assert options["start_new_session"] is True
            assert "creationflags" not in options
        # The stop request goes through the proxy's tree, which looks up no group by process ID.
        platform_os.getpgid.assert_not_called()
        platform_os.killpg.assert_not_called()
        process.send_signal.assert_called_once_with(
            signal.CTRL_BREAK_EVENT if platform == "nt" else signal.SIGTERM
        )


def _stubborn_proxy(honors):
    """An Arc proxy launcher that exits only on the stop requests it honors."""
    # Above the Linux and macOS limits, so a stray signal reaches no real process.
    return StubbornProcess(honors, pid=2**22 + 7, stdout=io.StringIO(""), stderr=io.StringIO(""))


# A launcher that ignores every stop request and starts a process that does the
# same, so only the forced stop of the whole tree ends them. The child beats into
# a file until a stop file appears, or for 30 seconds at most.
_LAUNCHER = r"""
import os, signal, subprocess, sys, time
for name in ("SIGTERM", "SIGBREAK"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), signal.SIG_IGN)
subprocess.Popen(
    [sys.executable, "-c", sys.argv[1], sys.argv[2]],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
deadline = time.monotonic() + 30
while time.monotonic() < deadline and not os.path.exists(sys.argv[2] + ".stop"):
    time.sleep(0.1)
"""
_CHILD = r"""
import os, signal, sys, time
for name in ("SIGTERM", "SIGBREAK"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), signal.SIG_IGN)
beat, deadline = sys.argv[1], time.monotonic() + 30
while time.monotonic() < deadline and not os.path.exists(beat + ".stop"):
    with open(beat, "a") as stream:
        stream.write(".")
    time.sleep(0.05)
"""


def _beats(path: Path, *, within: float) -> bool:
    """Whether the heartbeat file grows within the given seconds."""
    import time

    def size():
        try:
            return path.stat().st_size
        except FileNotFoundError:
            return 0

    deadline, first = time.monotonic() + within, size()
    while time.monotonic() < deadline:
        time.sleep(0.1)
        if size() > first:
            return True
    return False


class TestAForcedArcProxyStopIsAWarning:
    """Stopping the proxy reports a kill, or an unconfirmed exit, as a registered warning."""

    @pytest.fixture(autouse=True)
    def _isolated_slots(self):
        with _arc_port_lock:
            _allocated_arc_port_slots.clear()
        yield
        with _arc_port_lock:
            _allocated_arc_port_slots.clear()

    def _stop(self, monkeypatch, tmp_workspace, proxy, body=None):
        """Run one proxy session around `proxy` and return what its stop left behind."""
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"
        raised = kubeconfig = None
        try:
            with patch("siteops.executor.subprocess.Popen", return_value=proxy), \
                 patch("siteops.executor._probe_arc_proxy_ready", return_value=True), \
                 recording_warnings() as recorder:
                try:
                    with executor._arc_proxy("FactoryBlue", "customerA", "sub") as session:
                        kubeconfig = session.kubeconfig
                        if body is not None:
                            body()
                except Exception as error:
                    raised = error
            with _arc_port_lock:
                held = set(_allocated_arc_port_slots)
            return SimpleNamespace(
                codes=[document["code"] for document in recorder.documents()],
                documents=recorder.documents(), kubeconfig_left=Path(kubeconfig).exists(),
                held=held, raised=raised,
            )
        finally:
            executor.close()

    @pytest.mark.parametrize(("honors", "requests", "codes"), [
        pytest.param({"stop", "kill"}, ["stop"], [], id="cooperative"),
        pytest.param({"kill"}, ["stop", "kill"], [ARC_PROXY_STOP_FORCED], id="ignores-stop"),
        pytest.param(set(), ["stop", "kill"], [ARC_PROXY_EXIT_UNCONFIRMED], id="ignores-kill"),
    ])
    @pytest.mark.parametrize("redacted", [False, True], ids=["local", "redacted"])
    def test_the_stop_is_reported_only_when_it_needed_force(
        self, tmp_workspace, monkeypatch, caplog, honors, requests, codes, redacted,
    ):
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", str(int(redacted)))
        proxy = _stubborn_proxy(honors)
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"

        try:
            with patch("siteops.executor.subprocess.Popen", return_value=proxy), \
                 patch("siteops.executor._probe_arc_proxy_ready", return_value=True), \
                 caplog.at_level(logging.WARNING, logger="siteops"), recording_warnings() as recorder:
                with executor._arc_proxy("FactoryBlue", "customerA", "sub") as session:
                    kubeconfig = session.kubeconfig
        finally:
            executor.close()

        # The bounded stop sequence is unchanged. Only its report is new.
        assert (proxy.requests, proxy.unbounded_waits) == (requests, 0)
        assert recorder.documents() == [public_document(REGISTRY[code].member, "warning") for code in codes]
        messages = [
            record.getMessage() for record in caplog.records
            if getattr(record, "siteops_diagnostic", None) in {ARC_PROXY_STOP_FORCED, ARC_PROXY_EXIT_UNCONFIRMED}
        ]
        assert len(messages) == len(codes)
        for message in messages:
            assert ("cluster 'FactoryBlue'" in message) is not redacted
            assert kubeconfig not in message and "customerA" not in message

    def test_a_refused_stop_signal_and_an_unconfirmed_kill_is_a_warning(self, tmp_workspace, monkeypatch):
        class RefusesSignals(StubbornProcess):
            def send_signal(self, signum):
                super().send_signal(signum)
                raise PermissionError(1, "Operation not permitted")

        proxy = RefusesSignals(set(), pid=2**22 + 7, stdout=io.StringIO(""), stderr=io.StringIO(""))
        stopped = self._stop(monkeypatch, tmp_workspace, proxy)

        assert (proxy.requests, proxy.unbounded_waits) == (["stop", "kill"], 0)
        assert stopped.documents == [public_document(REGISTRY[ARC_PROXY_EXIT_UNCONFIRMED].member, "warning")]

    @pytest.mark.parametrize(("exited_before_kill", "codes", "requests"), [
        pytest.param(False, [ARC_PROXY_STOP_FORCED], ["stop", "kill"], id="fallback-kill-confirmed"),
        pytest.param(True, [], ["stop"], id="already-exited"),
    ])
    def test_a_refused_stop_signal_reports_what_the_fallback_observed(
        self, tmp_workspace, monkeypatch, exited_before_kill, codes, requests,
    ):
        class RefusesSignals(StubbornProcess):
            def send_signal(self, signum):
                super().send_signal(signum)
                if exited_before_kill:
                    self.returncode = 0
                raise ProcessLookupError(3, "No such process")

        proxy = RefusesSignals({"kill"}, pid=2**22 + 7, stdout=io.StringIO(""), stderr=io.StringIO(""))
        stopped = self._stop(monkeypatch, tmp_workspace, proxy)

        assert proxy.requests == requests
        assert stopped.codes == codes

    @pytest.mark.parametrize("failing", ["kill", "wait"])
    def test_a_failing_forced_stop_still_cleans_up_and_keeps_the_step_error(
        self, tmp_workspace, monkeypatch, failing,
    ):
        class FailsToStop(StubbornProcess):
            def kill(self):
                super().kill()
                if failing == "kill":
                    raise PermissionError(5, "Access is denied")

            def wait(self, timeout=None):
                if failing == "wait" and "kill" in self.requests:
                    raise OSError(10, "No child processes")
                return super().wait(timeout)

        proxy = FailsToStop(set(), pid=2**22 + 7, stdout=io.StringIO(""), stderr=io.StringIO(""))
        step_error = RuntimeError("kubectl step error")

        def step_fails():
            raise step_error

        stopped = self._stop(monkeypatch, tmp_workspace, proxy, body=step_fails)

        assert proxy.requests == ["stop", "kill"]
        assert stopped.raised is step_error
        assert stopped.codes == [ARC_PROXY_EXIT_UNCONFIRMED]
        assert (stopped.kubeconfig_left, stopped.held) == (False, set())

    @pytest.mark.parametrize(("refuses_signal", "kill_fails", "observed"), [
        pytest.param(False, False, "The Arc proxy for cluster 'FactoryBlue' did not stop when asked, so Site Ops "
                     f"ended it and {process_supervision.TREE_SCOPE}.", id="ignored-then-ended"),
        pytest.param(False, True, "The Arc proxy for cluster 'FactoryBlue' did not stop when asked, and Site Ops "
                     "could not end it. The `az connectedk8s proxy` process it started has since exited. "
                     "A process that the proxy started can still be running.",
                     id="ignored-then-exited-on-its-own"),
        pytest.param(True, False, "Site Ops could not ask the Arc proxy for cluster 'FactoryBlue' to stop, so it "
                     f"ended it and {process_supervision.TREE_SCOPE}.", id="unreachable-then-ended"),
        pytest.param(True, True, "Site Ops could not ask the Arc proxy for cluster 'FactoryBlue' to stop or end it. "
                     "The `az connectedk8s proxy` process it started has since exited. "
                     "A process that the proxy started can still be running.",
                     id="unreachable-then-exited-on-its-own"),
    ])
    def test_the_forced_stop_warning_states_only_what_was_observed(
        self, tmp_workspace, monkeypatch, caplog, refuses_signal, kill_fails, observed,
    ):
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")

        class Observed(StubbornProcess):
            def send_signal(self, signum):
                super().send_signal(signum)
                if refuses_signal:
                    raise PermissionError(1, "Operation not permitted")

            def kill(self):
                super().kill()
                if kill_fails:
                    # It exits by itself while Site Ops's own kill is refused.
                    self.returncode = 0
                    raise PermissionError(5, "Access is denied")

        proxy = Observed(set() if kill_fails else {"kill"}, pid=2**22 + 7,
                         stdout=io.StringIO(""), stderr=io.StringIO(""))
        with caplog.at_level(logging.WARNING, logger="siteops"):
            stopped = self._stop(monkeypatch, tmp_workspace, proxy)

        assert stopped.codes == [ARC_PROXY_STOP_FORCED]
        (message,) = [record.getMessage() for record in caplog.records
                      if getattr(record, "siteops_diagnostic", None) == ARC_PROXY_STOP_FORCED]
        assert message == observed

    def test_a_failing_reader_join_still_releases_the_port_and_removes_the_kubeconfig(
        self, tmp_workspace, monkeypatch,
    ):
        monkeypatch.setattr(
            "siteops.executor._ProxyOutputDrainer.join",
            lambda self, timeout=None: (_ for _ in ()).throw(RuntimeError("reader join failed")),
        )
        stopped = self._stop(monkeypatch, tmp_workspace, _stubborn_proxy({"stop", "kill"}))

        assert str(stopped.raised) == "reader join failed"
        assert (stopped.kubeconfig_left, stopped.held) == (False, set())

    def test_an_interrupt_during_the_stop_still_cleans_up(self, tmp_workspace, monkeypatch):
        class InterruptedWait(StubbornProcess):
            def wait(self, timeout=None):
                if "kill" in self.requests:
                    raise KeyboardInterrupt
                return super().wait(timeout)

        proxy = InterruptedWait(set(), pid=2**22 + 7, stdout=io.StringIO(""), stderr=io.StringIO(""))
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"
        try:
            with patch("siteops.executor.subprocess.Popen", return_value=proxy), \
                 patch("siteops.executor._probe_arc_proxy_ready", return_value=True), \
                 pytest.raises(KeyboardInterrupt):
                with executor._arc_proxy("FactoryBlue", "customerA", "sub") as session:
                    kubeconfig = session.kubeconfig
            with _arc_port_lock:
                held = set(_allocated_arc_port_slots)
            assert (Path(kubeconfig).exists(), held) == (False, set())
        finally:
            executor.close()

    def test_a_forced_stop_ends_the_launcher_and_every_process_it_started(
        self, tmp_workspace, tmp_path, monkeypatch, caplog,
    ):
        """The forced stop confirms that the launcher and the process it started have both stopped."""
        beat = tmp_path / "child.beat"
        # The base interpreter, because a virtual environment's launcher on
        # Windows would add a process between Site Ops and this launcher.
        python = getattr(sys, "_base_executable", None) or sys.executable
        launch = [python, "-c", _LAUNCHER, _CHILD, str(beat)]
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"
        processes = []
        real_popen = subprocess.Popen

        def popen(args, **options):
            process = real_popen(launch, **options)
            processes.append(process)
            return process

        try:
            with patch("siteops.executor.subprocess.Popen", side_effect=popen), \
                 patch("siteops.executor._probe_arc_proxy_ready", return_value=True), \
                 caplog.at_level(logging.WARNING, logger="siteops"), recording_warnings() as recorder:
                with executor._arc_proxy("FactoryBlue", "customerA", "sub"):
                    assert _beats(beat, within=20), "the launcher's child never started"
            launcher_exited = processes[0].poll() is not None
            child_running = _beats(beat, within=3)
        finally:
            beat.with_name(beat.name + ".stop").write_text("")
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
            executor.close()

        assert launcher_exited
        assert not child_running
        assert [document["code"] for document in recorder.documents()] == [ARC_PROXY_STOP_FORCED]
        assert f"so Site Ops ended it and {process_supervision.TREE_SCOPE}." in caplog.text
        assert "can still be running" not in caplog.text
        guidance = recorder.documents()[0]["guidance"]
        assert "whether Site Ops ended the proxy together with the processes it supervises" in guidance


class TestSubscriptionNotVisible:
    """Azure CLI's local subscription refusal is a definite failure, not an unknown one."""

    @pytest.mark.parametrize(
        "stderr", [_SUBSCRIPTION_NOT_FOUND_STDERR, _TENANT_LEVEL_ACCOUNT_STDERR]
    )
    def test_submit_fails_without_an_unconfirmed_effect(
        self, tmp_workspace, sample_bicep_template, stderr
    ):
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"

        def submit(args, timeout=None, **kwargs):
            if "show" in args:
                raise AssertionError("A rejected submission must not be polled.")
            return ToolCallResult(False, "", stderr)

        with patch.object(executor, "_run_az", side_effect=submit) as run_az:
            result = executor.deploy_resource_group(
                subscription="00000000-0000-0000-0000-000000000001",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert run_az.call_count == 1
        assert result.success is False
        assert result.unconfirmed is None
        assert result.error.startswith(
            "The target subscription is not visible to the account signed in to "
            "Azure CLI. No deployment was started."
        )
        assert "`az account list`" in result.error
        assert stderr.strip() in result.error

    def test_wait_poll_fails_fast_with_the_same_cause(self, tmp_workspace):
        executor = AzCliExecutor(workspace=tmp_workspace)
        condition = SimpleNamespace(
            type="arm-tag",
            resource_id="/subscriptions/x/resourceGroups/rg/providers/A.B/c/d",
            tag_key="state",
            expected_value="ready",
            failure_pattern=None,
        )
        with patch.object(
            executor, "_run_az", return_value=ToolCallResult(False, "", _TENANT_LEVEL_ACCOUNT_STDERR)
        ):
            call = executor._evaluate_arm_tag(condition, "sub")
            state, observed, error = call.state, call.observed, call.error

        assert state.value == "failed"
        assert observed is None
        assert "not visible to the account signed in to Azure CLI" in error
        assert "No deployment was started" not in error


class TestMissingParameterPrompt:
    """A parameter question Azure CLI cannot ask stops the submission definitely."""

    @pytest.mark.parametrize(("stdout", "stderr"), [
        ("", _MISSING_PARAMETERS_STDERR),
        (_PARAMETER_PROMPT_STDOUT, _END_OF_INPUT_STDERR),
    ])
    def test_submit_fails_without_an_unconfirmed_effect(
        self, tmp_workspace, sample_bicep_template, stdout, stderr,
    ):
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"

        def submit(args, timeout=None, **kwargs):
            if "show" in args:
                raise AssertionError("A rejected submission must not be polled.")
            return ToolCallResult(False, stdout, stderr)

        with patch.object(executor, "_run_az", side_effect=submit) as run_az:
            result = executor.deploy_resource_group(
                subscription="sub",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert run_az.call_count == 1
        assert result.success is False
        assert result.unconfirmed is None
        assert result.error.startswith(
            "Template parameters have no value, so the deployment was rejected "
            "before any resource changed."
        )
        assert "location" in result.error

    def test_end_of_input_without_a_parameter_question_stays_unconfirmed(
        self, tmp_workspace, sample_bicep_template,
    ):
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"

        with patch.object(
            executor, "_run_az", return_value=ToolCallResult(False, "", _END_OF_INPUT_STDERR)
        ):
            result = executor.deploy_resource_group(
                subscription="sub",
                resource_group="rg-test",
                template_path=sample_bicep_template,
                parameters={},
                deployment_name="test-deploy",
                step_name="step-1",
                site_name="site-1",
            )

        assert result.success is False
        assert result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED


class TestArcProxyStartupDiagnostics:
    """The startup failure names what was observed, and only that."""

    @pytest.fixture(autouse=True)
    def _isolated_slots(self):
        with _arc_port_lock:
            _allocated_arc_port_slots.clear()
        with patch("siteops.executor.os.killpg", create=True), \
             patch("siteops.executor.os.getpgid", create=True):
            yield
        with _arc_port_lock:
            _allocated_arc_port_slots.clear()

    def test_message_says_bound_only_when_the_port_opened(self):
        opened = _arc_proxy_timeout_message(47021, bound=True, wait=180)
        unopened = _arc_proxy_timeout_message(47021, bound=False, wait=180)

        assert "opened local port 47021 but did not become responsive" in opened
        assert "did not open local port 47021" in unopened
        assert "bound" not in unopened
        assert "opened" not in unopened

    def test_port_check_reflects_a_listener(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        try:
            assert _arc_proxy_port_open(port) is True
        finally:
            listener.close()
        assert _arc_proxy_port_open(port) is False

    @pytest.mark.parametrize(("bound", "expected"), [
        (False, "did not open local port"),
        (True, "opened local port"),
    ])
    @pytest.mark.parametrize("redacted", [False, True])
    def test_timeout_reports_whether_the_port_opened(
        self, tmp_workspace, monkeypatch, caplog, bound, expected, redacted,
    ):
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", str(int(redacted)))
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"
        alive = MagicMock()
        alive.poll.return_value = None
        alive.wait.return_value = 0
        alive.stdout = io.StringIO("")
        alive.stderr = io.StringIO("FactoryBlue PRIVATE_PROVIDER_STDERR")
        popen = MagicMock(return_value=alive)

        try:
            with patch("siteops.executor.subprocess.Popen", popen), \
                 patch("siteops.executor._probe_arc_proxy_ready", return_value=False), \
                 patch("siteops.executor._arc_proxy_port_open", return_value=bound), \
                 caplog.at_level(logging.ERROR, logger="siteops.executor"):
                with executor._arc_proxy("FactoryBlue", "customerA", "InvalidTemplateCustomer") as session:
                    kubeconfig = session.kubeconfig
                    assert kubeconfig is None
        finally:
            executor.close()

        messages = " ".join(record.getMessage() for record in caplog.records)
        assert expected in messages
        argv = popen.call_args.args[0]
        port = int(argv[argv.index("--port") + 1])
        assert _arc_proxy_timeout_message(port, bound=bound, wait=180) in messages
        assert all(value not in messages for value in (
            "FactoryBlue", "customerA", "InvalidTemplateCustomer", "PRIVATE_PROVIDER_STDERR",
        ))
        if not bound:
            assert "bound" not in messages

    @pytest.mark.parametrize(("stdout", "stderr"), [
        ("", _EXTENSION_PROMPT_REFUSED_STDERR),
        (_EXTENSION_PROMPT_WINDOWS_STDOUT, _END_OF_INPUT_STDERR),
        ("", _EXTENSION_NOT_RECOGNIZED_STDERR),
        ("", _EXTENSION_NOT_INSTALLED_STDERR),
    ])
    @pytest.mark.parametrize("redacted", [False, True])
    def test_missing_extension_names_the_install_command(
        self, tmp_workspace, monkeypatch, caplog, stdout, stderr, redacted,
    ):
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", str(int(redacted)))
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"
        exited = MagicMock()
        exited.poll.return_value = 1
        exited.stdout = io.StringIO(stdout)
        exited.stderr = io.StringIO(stderr + "\nFactoryBlue PRIVATE_PROVIDER_STDERR")

        try:
            with patch("siteops.executor.subprocess.Popen", MagicMock(return_value=exited)), \
                 patch("siteops.executor._probe_arc_proxy_ready", return_value=False), \
                 caplog.at_level(logging.ERROR, logger="siteops.executor"):
                with executor._arc_proxy("cluster", "rg", "sub") as session:
                    kubeconfig = session.kubeconfig
                    assert kubeconfig is None
        finally:
            executor.close()

        messages = " ".join(record.getMessage() for record in caplog.records)
        assert "Arc proxy needs the Azure CLI connectedk8s extension" in messages
        assert "`az extension add --name connectedk8s`" in messages
        if redacted:
            assert "Azure CLI reported:" not in messages
            assert "FactoryBlue" not in messages and "PRIVATE_PROVIDER_STDERR" not in messages

    def test_an_extension_installed_on_first_use_is_not_reported_missing(
        self, tmp_workspace, caplog,
    ):
        executor = AzCliExecutor(workspace=tmp_workspace)
        executor._az_path = "/usr/bin/az"
        exited = MagicMock()
        exited.poll.return_value = 1
        exited.stdout = io.StringIO("")
        exited.stderr = io.StringIO(
            "WARNING: The command requires the extension connectedk8s. It will be "
            "installed first.\nERROR: Authentication failed.\n"
        )

        try:
            with patch("siteops.executor.subprocess.Popen", MagicMock(return_value=exited)), \
                 patch("siteops.executor._probe_arc_proxy_ready", return_value=False), \
                 caplog.at_level(logging.ERROR, logger="siteops.executor"):
                with executor._arc_proxy("cluster", "rg", "sub") as session:
                    kubeconfig = session.kubeconfig
                    assert kubeconfig is None
        finally:
            executor.close()

        messages = " ".join(record.getMessage() for record in caplog.records)
        assert "Arc proxy exited unexpectedly" in messages
        assert "needs the Azure CLI connectedk8s extension" not in messages


class TestProbeAzureCliExtension:
    """`az extension show` decides availability locally and never blocks a plan alone."""

    def _run(self, *, returncode=0, stdout="", stderr="", captured=None):
        def fake_run(cmd, **kwargs):
            if captured is not None:
                captured["cmd"] = cmd
                captured.update(kwargs)
            return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)

        return fake_run

    def test_installed_extension_reports_its_version(self):
        captured: dict[str, object] = {}
        document = {"name": "connectedk8s", "version": "1.11.1", "path": "C:/private"}
        with patch(
            "siteops.process_supervision.run_text",
            side_effect=self._run(stdout=json.dumps(document), captured=captured),
        ):
            probe = probe_azure_cli_extension("/usr/bin/az")

        assert probe == AzureCliExtensionProbe(AzureCliExtensionStatus.INSTALLED, "1.11.1")
        assert captured["cmd"][1:5] == ["extension", "show", "--name", "connectedk8s"]
        assert captured["timeout"] == AZURE_CLI_EXTENSION_PROBE_TIMEOUT_SECONDS
        assert "AZURE_HTTP_USER_AGENT" in captured["env"]

    def test_installed_extension_without_a_version_is_still_installed(self):
        with patch("siteops.process_supervision.run_text", side_effect=self._run(stdout="not json")):
            probe = probe_azure_cli_extension("/usr/bin/az")

        assert probe == AzureCliExtensionProbe(AzureCliExtensionStatus.INSTALLED, None)

    def test_not_installed_is_missing(self):
        responses = {
            "extension": (1, "", _EXTENSION_NOT_INSTALLED_STDERR),
            "config": (
                1,
                "",
                "ERROR: Configuration 'extension.use_dynamic_install' is not set.\n",
            ),
        }
        calls: list[list[str]] = []
        with patch(
            "siteops.process_supervision.run_text",
            side_effect=self._dispatch(responses, calls),
        ):
            probe = probe_azure_cli_extension("/usr/bin/az")

        assert probe.status is AzureCliExtensionStatus.MISSING
        assert calls[1][1:4] == ["config", "get", "extension.use_dynamic_install"]

    @pytest.mark.parametrize("config", [
        (0, json.dumps({"name": "use_dynamic_install", "value": "yes_without_prompt"}), ""),
        (1, "", "ERROR: 'config' is misspelled or not recognized by the system.\n"),
        subprocess.TimeoutExpired(cmd="az", timeout=20),
    ])
    def test_install_on_first_use_or_unreadable_setting_is_unknown(self, config):
        """Azure CLI set to install extensions without a prompt adds a missing one itself."""
        responses = {
            "extension": (1, "", _EXTENSION_NOT_INSTALLED_STDERR),
            "config": config,
        }
        with patch(
            "siteops.process_supervision.run_text",
            side_effect=self._dispatch(responses, []),
        ):
            probe = probe_azure_cli_extension("/usr/bin/az")

        assert probe.status is AzureCliExtensionStatus.UNKNOWN

    def _dispatch(self, responses, calls):
        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            response = responses[cmd[1]]
            if isinstance(response, BaseException):
                raise response
            returncode, stdout, stderr = response
            return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)

        return fake_run

    @pytest.mark.parametrize("failure", [
        subprocess.TimeoutExpired(cmd="az", timeout=20),
        OSError("cannot start"),
    ])
    def test_an_inconclusive_probe_is_unknown(self, failure):
        with patch("siteops.process_supervision.run_text", side_effect=failure):
            probe = probe_azure_cli_extension("/usr/bin/az")

        assert probe.status is AzureCliExtensionStatus.UNKNOWN

    def test_an_unrecognized_error_is_unknown(self):
        with patch(
            "siteops.process_supervision.run_text",
            side_effect=self._run(returncode=1, stderr="ERROR: unexpected failure"),
        ):
            probe = probe_azure_cli_extension("/usr/bin/az")

        assert probe.status is AzureCliExtensionStatus.UNKNOWN
