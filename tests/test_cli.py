"""Unit tests for the Site Ops CLI module.

Tests cover:
- Argument parsing
- Command routing
- Output formatting
- Exit codes
"""

import _thread
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from siteops import cli as cli_module
from siteops import process_supervision
from siteops.cli import (
    cmd_deploy,
    cmd_plan,
    cmd_sites,
    cmd_validate,
    main,
    resolve_manifest_path,
    setup_logging,
)
from siteops.diagnostics import REGISTRY, ValidationResult, public_entry
from siteops.models import Site
from siteops.planning import (
    DiagnosticSeverity,
    OperationIdentity,
    OperationKind,
    PlanBuildResult,
    PlanDiagnostic,
    PlanIntent,
    PlanNotExecutableError,
    PlanStatus,
    TargetKind,
)
from siteops.results import (
    OperationResult,
    OperationStatus,
    RunResult,
    SiteResult,
)
from tests.diagnostic_helpers import published
from tests.test_deploy_result_integrity import (
    _UNPRINTABLE_INTEGER,
    _result_renderer,
    _write_arm_template,
    _write_manifest,
)


def _prepared_plan(*operations):
    target = SimpleNamespace(kind=TargetKind.RESOURCE_GROUP, subscription="sub", operations=operations)
    return SimpleNamespace(
        executable=True,
        status=PlanStatus.PLANNED,
        plan=SimpleNamespace(targets=(target,)),
    )


class TestResolveManifestPath:
    """Tests for manifest path resolution."""

    def test_relative_path(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        result = resolve_manifest_path(Path("manifests/deploy.yaml"), workspace)

        assert result == workspace / "manifests" / "deploy.yaml"

    def test_absolute_path(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        absolute_path = tmp_path / "other" / "manifest.yaml"

        result = resolve_manifest_path(absolute_path, workspace)

        assert result == absolute_path

    def test_current_dir_relative(self, tmp_path):
        workspace = tmp_path

        result = resolve_manifest_path(Path("manifest.yaml"), workspace)

        assert result == workspace / "manifest.yaml"


class TestSetupLogging:
    """Tests for logging configuration.

    `setup_logging` reconfigures process-wide state, so each case restores what
    it changed. Leaving the root logger at DEBUG with a stale handler, or the
    executor logger pinned, changes what any later test sees through `caplog`.
    """

    @pytest.fixture(autouse=True)
    def _restore_logging(self):
        import logging

        root = logging.getLogger()
        executor = logging.getLogger("siteops.executor")
        saved = (root.level, root.handlers[:], executor.level)
        try:
            yield
        finally:
            root.setLevel(saved[0])
            root.handlers[:] = saved[1]
            executor.setLevel(saved[2])

    def test_setup_logging_default(self):
        import logging

        setup_logging(verbose=False)

        # Executor logger should be WARNING level when not verbose
        executor_logger = logging.getLogger("siteops.executor")
        assert executor_logger.level == logging.WARNING

    def test_setup_logging_verbose(self):
        import logging

        # Reset the executor logger level before testing verbose mode
        executor_logger = logging.getLogger("siteops.executor")
        executor_logger.setLevel(logging.NOTSET)

        # Reset root logger handlers
        root_logger = logging.getLogger()
        for handler in root_logger.handlers[:]:
            root_logger.removeHandler(handler)

        setup_logging(verbose=True)

        # In verbose mode, executor logger should NOT be set to WARNING
        # (it remains NOTSET so it inherits DEBUG from root)
        assert executor_logger.level == logging.NOTSET


class TestCmdValidate:
    """Tests for the validate command."""

    def test_validate_success(self, complete_workspace, capsys):
        """Test successful validation returns exit code 0."""
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest_path = complete_workspace / "manifests" / "test-manifest.yaml"

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = None

        exit_code = cmd_validate(args, orchestrator)

        assert exit_code == 0
        captured = capsys.readouterr()
        assert "+ Manifest is valid: test-manifest" in captured.out
        assert captured.out.isascii()

    def test_validate_manifest_not_found(self, complete_workspace, capsys):
        """Test validate with missing manifest returns exit code 1."""
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.manifest = Path("nonexistent.yaml")
        args.workspace = complete_workspace
        args.selector = None

        exit_code = cmd_validate(args, orchestrator)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "Manifest not found" in captured.err

    def test_validate_failure(self, complete_workspace, capsys):
        """Test validation failure returns exit code 1."""
        from siteops.orchestrator import Orchestrator

        # Create manifest with missing template
        manifest_data = {
            "name": "invalid",
            "sites": ["test-site"],
            "steps": [{"name": "step1", "template": "nonexistent.bicep"}],
        }
        manifest_path = complete_workspace / "manifests" / "invalid.yaml"
        with open(manifest_path, "w", encoding="utf-8") as f:
            yaml.dump(manifest_data, f)

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = None

        exit_code = cmd_validate(args, orchestrator)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Template not found" in captured.err

    def test_plan_describe_shows_the_deployment_plan(self, complete_workspace, capsys):
        """A compile-free description still names the selected plan shape."""
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest_path = complete_workspace / "manifests" / "test-manifest.yaml"

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = None
        args.describe = True

        exit_code = cmd_plan(args, orchestrator)

        assert exit_code == 0
        captured = capsys.readouterr()
        assert "Plan shape only. Run `siteops plan` without --describe" in captured.out
        assert "Deployment plan: test-manifest" in captured.out
        assert "Sites" in captured.out
        assert "Steps" in captured.out

    def test_plan_describe_json_emits_one_document(
        self,
        complete_workspace,
        capsys,
    ):
        from siteops.orchestrator import Orchestrator

        manifest_path = (
            complete_workspace / "manifests" / "test-manifest.yaml"
        )
        args = Namespace(
            manifest=manifest_path,
            workspace=complete_workspace,
            selector=None,
            describe=True,
            output="json",
            projection="local-private",
            verbose=False,
        )

        exit_code = cmd_plan(
            args,
            Orchestrator(complete_workspace),
        )

        captured = capsys.readouterr()
        document = json.loads(captured.out)
        assert exit_code == 0
        assert captured.err == ""
        assert document["apiVersion"] == "siteops/v1alpha1"
        assert document["kind"] == "DeploymentPlan"
        assert document["projection"] == "local-private"
        assert document["status"] == "planned"
        assert "Manifest is valid" not in captured.out

    def test_plan_describe_json_defaults_to_publishable_in_ci(
        self,
        complete_workspace,
        capsys,
        monkeypatch,
    ):
        from siteops.orchestrator import Orchestrator

        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
        manifest_path = (
            complete_workspace / "manifests" / "test-manifest.yaml"
        )
        args = Namespace(
            manifest=manifest_path,
            workspace=complete_workspace,
            selector=None,
            describe=True,
            output="json",
            projection=None,
            verbose=False,
        )

        exit_code = cmd_plan(
            args,
            Orchestrator(complete_workspace),
        )

        captured = capsys.readouterr()
        document = json.loads(captured.out)
        assert exit_code == 0
        assert document["projection"] == "publishable"
        assert "test-site" not in captured.out
        assert "eastus" not in captured.out

    @pytest.mark.parametrize("output", ["plain", "json"])
    @pytest.mark.parametrize("redacted", [False, True])
    def test_plan_output_omits_private_authored_values_when_redacted(
        self,
        complete_workspace,
        capsys,
        monkeypatch,
        output,
        redacted,
    ):
        from siteops.orchestrator import Orchestrator

        secret = "PRIVATE_MANIFEST_SENTINEL"
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1" if redacted else "0")
        manifest_path = complete_workspace / "manifests" / "test-manifest.yaml"
        document = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        document["name"] = secret
        document["description"] = secret
        document["steps"].append(
            {
                "name": secret,
                "type": "kubectl",
                "operation": "apply",
                "arc": {"name": secret, "resourceGroup": secret},
                "files": [f"https://example.invalid/{secret}.yaml"],
            }
        )
        manifest_path.write_text(yaml.safe_dump(document), encoding="utf-8")
        args = Namespace(
            manifest=manifest_path,
            workspace=complete_workspace,
            selector=None,
            describe=True,
            output=output,
            projection=None,
            verbose=False,
        )

        with (
            patch(
                "siteops.orchestrator.TemplateCompilationSession",
                side_effect=AssertionError("Describe must not compile"),
            ),
            patch("subprocess.Popen", side_effect=AssertionError("No live process")),
        ):
            exit_code = cmd_plan(args, Orchestrator(complete_workspace))

        captured = capsys.readouterr()
        assert exit_code == 0
        assert (secret not in captured.out) is redacted
        assert secret not in captured.err
        if output == "json":
            assert json.loads(captured.out)["projection"] == (
                "publishable" if redacted else "local-private"
            )

    def test_plan_failure_json_uses_typed_envelope(
        self,
        complete_workspace,
        capsys,
        monkeypatch,
    ):
        from siteops.orchestrator import Orchestrator

        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
        manifest_path = complete_workspace / "manifests" / "invalid-json.yaml"
        manifest_path.write_text(
            yaml.safe_dump(
                {
                    "name": "private-manifest",
                    "sites": ["test-site"],
                    "steps": [
                        {
                            "name": "private-step",
                            "template": "private/missing.bicep",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        args = Namespace(
            manifest=manifest_path,
            workspace=complete_workspace,
            selector=None,
            describe=True,
            output="json",
            projection=None,
            verbose=False,
        )

        exit_code = cmd_plan(
            args,
            Orchestrator(complete_workspace),
        )

        captured = capsys.readouterr()
        document = json.loads(captured.out)
        assert exit_code == 1
        assert document["status"] == "invalid"
        assert document["diagnostics"][0] == published("plan.validation-failed")
        assert "private-manifest" not in captured.out
        assert "private-step" not in captured.out
        assert "private/missing.bicep" not in captured.out

    def test_local_private_json_fails_closed_when_redaction_is_enabled(
        self,
        complete_workspace,
        capsys,
        monkeypatch,
    ):
        from siteops.orchestrator import Orchestrator

        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
        manifest_path = (
            complete_workspace / "manifests" / "test-manifest.yaml"
        )
        args = Namespace(
            manifest=manifest_path,
            workspace=complete_workspace,
            selector=None,
            describe=True,
            output="json",
            projection="local-private",
            verbose=False,
        )

        exit_code = cmd_plan(
            args,
            Orchestrator(complete_workspace),
        )

        captured = capsys.readouterr()
        assert exit_code == 1
        assert captured.out == ""
        assert "local-private" in captured.err

    def test_validate_library_manifest_prints_note(self, complete_workspace, capsys):
        """A library/partial manifest (no `sites:` and no `selector:`)
        validates ✓ but prints a Note explaining `-l` will be required
        at deploy time. Eliminates the validate-passes-then-deploy-
        fails surprise class."""
        from siteops.orchestrator import Orchestrator

        manifest_data = {
            "name": "library",
            "steps": [{"name": "step1", "template": "templates/test.bicep"}],
        }
        manifest_path = complete_workspace / "manifests" / "library.yaml"
        with open(manifest_path, "w", encoding="utf-8") as f:
            yaml.dump(manifest_data, f)

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = None

        exit_code = cmd_validate(args, orchestrator)

        assert exit_code == 0
        captured = capsys.readouterr()
        assert "Manifest is valid" in captured.out
        assert "library manifest" in captured.out
        assert "-l" in captured.out

    def test_validate_library_with_explicit_site_does_not_suggest_selector(
        self, complete_workspace, capsys,
    ):
        from siteops.orchestrator import Orchestrator

        manifest_path = complete_workspace / "manifests" / "library.yaml"
        manifest_path.write_text(
            yaml.safe_dump({
                "name": "library",
                "steps": [{"name": "step1", "template": "templates/test.bicep"}],
            }), encoding="utf-8",
        )
        site = Site.from_data({
            "name": "operator-one",
            "subscription": "00000000-0000-0000-0000-000000000001",
            "resourceGroup": "rg-example",
            "location": "eastus",
        }, source="explicit test", default_name="operator-one")
        args = Namespace(manifest=manifest_path, workspace=complete_workspace, selector=None)
        with patch("siteops.cli._explicit_site", return_value=site):
            assert cmd_validate(args, Orchestrator(complete_workspace)) == 0
        output = capsys.readouterr().out
        assert "Manifest is valid" in output
        assert "Pass `-l" not in output

    @pytest.mark.parametrize("request_plan", [False, True])
    def test_library_validation_and_targeted_planning(
        self, complete_workspace, capsys, request_plan
    ):
        """A library validates independently but planning requires targets."""
        from siteops.orchestrator import Orchestrator

        manifest_data = {
            "name": "library",
            "steps": [{"name": "step1", "template": "templates/test.bicep"}],
        }
        manifest_path = complete_workspace / "manifests" / "library.yaml"
        with open(manifest_path, "w", encoding="utf-8") as f:
            yaml.dump(manifest_data, f)

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = None
        if request_plan:
            args.describe = True
            exit_code = cmd_plan(args, orchestrator)
        else:
            exit_code = cmd_validate(args, orchestrator)

        assert exit_code == (1 if request_plan else 0)
        captured = capsys.readouterr()
        if request_plan:
            assert "has no targeting" in captured.out
            assert "-l <key>=<value>" in captured.out
        else:
            assert "Manifest is valid" in captured.out
            assert "library manifest" in captured.out
        assert "Traceback" not in captured.out and "Traceback" not in captured.err
        assert "NoTargetingError" not in captured.out
        assert "NoTargetingError" not in captured.err

    def test_validate_verbose_not_shown_on_failure(self, complete_workspace, capsys):
        """Test plan is not shown when validation fails."""
        from siteops.orchestrator import Orchestrator

        # Create invalid manifest
        manifest_data = {
            "name": "invalid",
            "sites": ["test-site"],
            "steps": [{"name": "step1", "template": "nonexistent.bicep"}],
        }
        manifest_path = complete_workspace / "manifests" / "invalid.yaml"
        with open(manifest_path, "w", encoding="utf-8") as f:
            yaml.dump(manifest_data, f)

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = None
        args.describe = True

        exit_code = cmd_plan(args, orchestrator)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "Template not found" in captured.out
        assert "Deployment plan:" not in captured.out

    def test_validate_with_selector(self, complete_workspace):
        """Test validate passes selector to orchestrator."""
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest_path = complete_workspace / "manifests" / "test-manifest.yaml"

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = "environment=test"

        with patch.object(orchestrator, "validate") as mock_validate:
            mock_validate.return_value = ValidationResult()

            cmd_validate(args, orchestrator)

            call_kwargs = mock_validate.call_args.kwargs
            assert call_kwargs["selector"] == "environment=test"


class TestCmdSites:
    """Tests for the sites command."""

    def test_sites_list_all(self, complete_workspace, capsys):
        """Test listing all sites."""
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.name = None
        args.workspace = complete_workspace
        args.selector = None

        exit_code = cmd_sites(args, orchestrator)

        assert exit_code == 0
        captured = capsys.readouterr()
        assert "test-site" in captured.out
        assert "Sites (1)" in captured.out

    def test_sites_with_selector(self, multi_site_workspace, capsys):
        """Test filtering sites by selector."""
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(multi_site_workspace)

        args = Namespace()
        args.name = None
        args.workspace = multi_site_workspace
        args.selector = "environment=dev"

        exit_code = cmd_sites(args, orchestrator)

        assert exit_code == 0
        captured = capsys.readouterr()
        assert "dev-eastus" in captured.out
        assert "dev-westus" in captured.out
        assert "prod-eastus" not in captured.out

    def test_sites_no_match(self, complete_workspace, capsys):
        """When the operator passed a selector and got nothing, exit
        non-zero so wrapper scripts surface the failure. Bare `sites`
        on an empty workspace stays exit 0."""
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.name = None
        args.workspace = complete_workspace
        args.selector = "nonexistent=value"

        exit_code = cmd_sites(args, orchestrator)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "No Sites matched" in captured.err

    def test_sites_redacted_no_match_omits_selector(
        self,
        complete_workspace,
        capsys,
        monkeypatch,
    ):
        from siteops.orchestrator import Orchestrator

        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
        args = Namespace(
            name=None,
            workspace=complete_workspace,
            selector="private-label=private-value",
        )

        assert cmd_sites(args, Orchestrator(complete_workspace)) == 1

        error = capsys.readouterr().err
        assert "Error: No Sites matched the selector." in error
        assert "private-label" not in error
        assert "private-value" not in error

    def test_sites_path_form_name_resolves(self, tmp_path, capsys):
        """`siteops sites regions/eu/munich-dev` resolves the nested
        site via the trusted-file fast path. Without parity to deploy,
        the path-form would compare against `Site.name` (basename only)
        and return no match."""
        from siteops.orchestrator import Orchestrator

        # Build a workspace with one nested site.
        sites = tmp_path / "sites" / "regions" / "eu"
        sites.mkdir(parents=True)
        (tmp_path / "manifests").mkdir()
        (sites / "munich-dev.yaml").write_text(
            "apiVersion: siteops/v1\n"
            "kind: Site\n"
            "name: munich-dev\n"
            "subscription: 00000000-0000-0000-0000-000000000000\n"
            "resourceGroup: rg-munich-dev\n"
            "location: westeurope\n",
            encoding="utf-8",
        )

        orchestrator = Orchestrator(tmp_path)

        args = Namespace()
        args.name = "regions/eu/munich-dev"
        args.workspace = tmp_path
        args.selector = None
        args.output = "plain"
        args.show_sources = False

        exit_code = cmd_sites(args, orchestrator)

        assert exit_code == 0
        captured = capsys.readouterr()
        assert "munich-dev" in captured.out

    def test_sites_empty_workspace(self, tmp_path, capsys):
        """Test no sites in workspace."""
        from siteops.orchestrator import Orchestrator

        # Create minimal workspace structure
        (tmp_path / "sites").mkdir()
        (tmp_path / "manifests").mkdir()

        orchestrator = Orchestrator(tmp_path)

        args = Namespace()
        args.name = None
        args.workspace = tmp_path
        args.selector = None

        exit_code = cmd_sites(args, orchestrator)

        assert exit_code == 0
        captured = capsys.readouterr()
        assert "No Sites found" in captured.out

    def test_sites_shows_labels(self, complete_workspace, capsys):
        """Test sites output includes labels."""
        from siteops.orchestrator import Orchestrator

        # Add labels to test site
        site_path = complete_workspace / "sites" / "test-site.yaml"
        with open(site_path, "r", encoding="utf-8") as f:
            site_data = yaml.safe_load(f)
        site_data["labels"] = {"environment": "test", "region": "eastus"}
        with open(site_path, "w", encoding="utf-8") as f:
            yaml.dump(site_data, f)

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.name = None
        args.workspace = complete_workspace
        args.selector = None

        exit_code = cmd_sites(args, orchestrator)

        assert exit_code == 0
        captured = capsys.readouterr()
        assert "labels:" in captured.out
        assert "environment: test" in captured.out

    def test_sites_shows_properties(self, complete_workspace, capsys):
        """Test sites output includes properties by default."""
        from siteops.orchestrator import Orchestrator

        # Add properties to test site
        site_path = complete_workspace / "sites" / "test-site.yaml"
        with open(site_path, "r", encoding="utf-8") as f:
            site_data = yaml.safe_load(f)
        site_data["properties"] = {"mqtt": {"broker": "localhost"}}
        with open(site_path, "w", encoding="utf-8") as f:
            yaml.dump(site_data, f)

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.name = None
        args.workspace = complete_workspace
        args.selector = None

        exit_code = cmd_sites(args, orchestrator)

        assert exit_code == 0
        captured = capsys.readouterr()
        assert "properties:" in captured.out
        assert "mqtt" in captured.out

    def test_sites_positional_name(self, multi_site_workspace, capsys):
        """Positional name scopes to one site, equivalent to -l name=<NAME>."""
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(multi_site_workspace)

        args = Namespace()
        args.name = None
        args.workspace = multi_site_workspace
        args.name = "dev-eastus"
        args.selector = None
        args.output = "plain"

        exit_code = cmd_sites(args, orchestrator)

        assert exit_code == 0
        captured = capsys.readouterr()
        assert "dev-eastus" in captured.out
        assert "dev-westus" not in captured.out
        assert "prod-eastus" not in captured.out

    def test_sites_positional_and_selector_rejected(self, multi_site_workspace, capsys):
        """Combining positional name and -l name= is rejected to avoid ambiguity."""
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(multi_site_workspace)

        args = Namespace()
        args.name = None
        args.workspace = multi_site_workspace
        args.name = "dev-eastus"
        args.selector = "name=prod-eastus"
        args.output = "plain"

        exit_code = cmd_sites(args, orchestrator)

        assert exit_code == 1
        assert "either the positional `name` or `-l name=" in capsys.readouterr().err


class TestCmdDeploy:
    """Tests for the deploy command."""

    def test_deploy_success(self, complete_workspace):
        """Deploy executes the plan it prepared, rather than rebuilding it."""
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest_path = complete_workspace / "manifests" / "test-manifest.yaml"

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = None
        args.parallel = None
        args.yes = True
        prepared = _prepared_plan()

        with (
            patch.object(orchestrator, "build_plan", return_value=prepared) as build,
            patch.object(orchestrator, "execute_plan") as execute,
            patch("siteops.cli._write_run_result"),
        ):
            execute.return_value = MagicMock(spec=RunResult, exit_code=0)

            exit_code = cmd_deploy(args, orchestrator)

        assert exit_code == 0
        build.assert_called_once_with(
            manifest_path, selector=None, parallel_override=None,
            intent=PlanIntent.EXECUTABLE,
        )
        assert execute.call_args.args[0] is prepared

    def test_deploy_manifest_not_found(self, complete_workspace, capsys):
        """Test deploy with missing manifest returns exit code 1."""
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.manifest = Path("nonexistent.yaml")
        args.workspace = complete_workspace
        args.selector = None
        args.parallel = None

        exit_code = cmd_deploy(args, orchestrator)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "Manifest not found" in captured.out + captured.err

    def test_deploy_no_sites_matched(self, complete_workspace, capsys):
        """Test deploy with no matching sites returns exit code 0."""
        from siteops.orchestrator import Orchestrator

        manifest_data = {
            "name": "no-match",
            "siteSelector": "nonexistent=value",
            "steps": [{"name": "step1", "template": "templates/test.bicep"}],
        }
        manifest_path = complete_workspace / "manifests" / "no-match.yaml"
        with open(manifest_path, "w", encoding="utf-8") as f:
            yaml.dump(manifest_data, f)

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = None
        args.parallel = None

        exit_code = cmd_deploy(args, orchestrator)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "No Sites matched" in captured.err

    def test_deploy_generic_manifest_no_selector_errors(self, complete_workspace, capsys):
        """Generic manifest (no targeting) without `-l` is a hard error."""
        from siteops.orchestrator import Orchestrator

        manifest_data = {
            "name": "generic",
            "steps": [{"name": "step1", "template": "templates/test.bicep"}],
        }
        manifest_path = complete_workspace / "manifests" / "generic.yaml"
        with open(manifest_path, "w", encoding="utf-8") as f:
            yaml.dump(manifest_data, f)

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = None
        args.parallel = None

        exit_code = cmd_deploy(args, orchestrator)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "has no targeting" in captured.err

    def test_deploy_duplicate_non_name_selector_key_errors(self, complete_workspace, capsys):
        """Duplicate non-name selector key surfaces as exit 1 with clear error."""
        from siteops.orchestrator import Orchestrator

        manifest_data = {
            "name": "test",
            "sites": ["test-site"],
            "steps": [{"name": "step1", "template": "templates/test.bicep"}],
        }
        manifest_path = complete_workspace / "manifests" / "test.yaml"
        with open(manifest_path, "w", encoding="utf-8") as f:
            yaml.dump(manifest_data, f)

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = "env=prod,env=dev"
        args.parallel = None

        exit_code = cmd_deploy(args, orchestrator)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "may only appear once" in captured.err

    def test_deploy_unresolved_site_in_manifest_exits_cleanly(self, complete_workspace, capsys):
        """A manifest `sites:` entry that does not resolve to a workspace
        file must surface as a clean error and exit 1, not a Python
        traceback. `FileNotFoundError` is `OSError`, not `ValueError`."""
        from siteops.orchestrator import Orchestrator

        manifest_data = {
            "name": "missing-site",
            "sites": ["does-not-exist"],
            "steps": [{"name": "step1", "template": "templates/test.bicep"}],
        }
        manifest_path = complete_workspace / "manifests" / "missing-site.yaml"
        with open(manifest_path, "w", encoding="utf-8") as f:
            yaml.dump(manifest_data, f)

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = None
        args.parallel = None

        exit_code = cmd_deploy(args, orchestrator)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "does-not-exist" in captured.err

    def test_deploy_malformed_yaml_exits_cleanly(self, complete_workspace, capsys):
        """A manifest with broken YAML must exit 1 with a one-line
        Error, not a 30-line yaml.YAMLError traceback. Manifest.from_file
        raises yaml.YAMLError before resolve_sites. The command catches both."""
        from siteops.orchestrator import Orchestrator

        # Tab inside indentation breaks the YAML parser.
        manifest_path = complete_workspace / "manifests" / "broken.yaml"
        manifest_path.write_text(
            "name: broken\nsites:\n\t- test-site\nsteps:\n  - name: x\n    template: t.bicep\n",
            encoding="utf-8",
        )

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = None
        args.parallel = None

        exit_code = cmd_deploy(args, orchestrator)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "Error:" in captured.err
        assert "Traceback" not in captured.err

    def test_deploy_cli_selector_no_match_errors_with_diagnostic(self, complete_workspace, capsys):
        """CLI selector matching zero workspace sites exits 1 with a
        diagnostic listing the workspace label values."""
        from siteops.orchestrator import Orchestrator

        # The manifest exists. The CLI selector overrides it and matches
        # nothing.
        manifest_data = {
            "name": "test",
            "sites": ["test-site"],
            "steps": [{"name": "step1", "template": "templates/test.bicep"}],
        }
        manifest_path = complete_workspace / "manifests" / "test.yaml"
        with open(manifest_path, "w", encoding="utf-8") as f:
            yaml.dump(manifest_data, f)

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = "nonexistent=value"
        args.parallel = None

        exit_code = cmd_deploy(args, orchestrator)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "matched no Sites" in captured.err
        # Diagnostic should mention the missing label so the operator
        # sees the typo.
        assert "nonexistent" in captured.err

    def test_deploy_redacted_selector_no_match_omits_selector(
        self,
        complete_workspace,
        capsys,
        monkeypatch,
    ):
        """Published diagnostics keep the failure and omit selector identity."""
        from siteops.orchestrator import Orchestrator

        manifest_data = {
            "name": "test",
            "sites": ["test-site"],
            "steps": [{"name": "step1", "template": "templates/test.bicep"}],
        }
        manifest_path = complete_workspace / "manifests" / "test.yaml"
        with open(manifest_path, "w", encoding="utf-8") as f:
            yaml.dump(manifest_data, f)

        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
        args = Namespace(
            manifest=manifest_path,
            workspace=complete_workspace,
            selector="private-label=private-value",
            parallel=None,
        )

        assert cmd_deploy(args, Orchestrator(complete_workspace)) == 1

        error = capsys.readouterr().err
        assert "No Sites matched the selected criteria" in error
        assert "private-label" not in error
        assert "private-value" not in error

    def test_deploy_cli_name_typo_errors_with_workspace_names(
        self, complete_workspace, capsys
    ):
        """CLI `-l name=X` for an unknown name lists workspace site names."""
        from siteops.orchestrator import Orchestrator

        manifest_data = {
            "name": "test",
            "sites": ["test-site"],
            "steps": [{"name": "step1", "template": "templates/test.bicep"}],
        }
        manifest_path = complete_workspace / "manifests" / "test.yaml"
        with open(manifest_path, "w", encoding="utf-8") as f:
            yaml.dump(manifest_data, f)

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = "name=does-not-exist"
        args.parallel = None

        exit_code = cmd_deploy(args, orchestrator)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "does-not-exist" in captured.err
        # The diagnostic should list at least one real workspace site.
        assert "test-site" in captured.err

    def test_deploy_fails_when_a_site_in_scope_will_not_load(
        self, multi_site_workspace, capsys
    ):
        """A selector resolves against every site, so one that fails to load
        leaves the target set smaller than the selector names. Deploying the
        remainder would report success for a fleet the operator did not get."""
        from siteops.orchestrator import Orchestrator

        # A tab inside indentation breaks the YAML parser.
        broken = multi_site_workspace / "sites" / "broken-site.yaml"
        broken.write_text("name: broken-site\n\tlabels:\n", encoding="utf-8")

        orchestrator = Orchestrator(multi_site_workspace)
        manifest_path = multi_site_workspace / "manifests" / "multi-site.yaml"

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = multi_site_workspace
        args.selector = None
        args.parallel = None

        with patch.object(
            orchestrator.executor, "deploy_resource_group"
        ) as mock_deploy:
            exit_code = cmd_deploy(args, orchestrator)

        assert exit_code == 1
        mock_deploy.assert_not_called()
        captured = capsys.readouterr()
        assert "broken-site" in captured.err
        assert "target set is incomplete" in captured.err

    def test_deploy_no_steps(self, complete_workspace, capsys):
        """Test deploy with no steps returns exit code 0."""
        from siteops.orchestrator import Orchestrator

        manifest_data = {
            "name": "no-steps",
            "sites": ["test-site"],
            "steps": [],
        }
        manifest_path = complete_workspace / "manifests" / "no-steps.yaml"
        with open(manifest_path, "w", encoding="utf-8") as f:
            yaml.dump(manifest_data, f)

        orchestrator = Orchestrator(complete_workspace)

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = None
        args.parallel = None

        exit_code = cmd_deploy(args, orchestrator)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "no steps" in captured.err.lower()

    def test_deploy_failure_returns_exit_code_1(self, complete_workspace):
        """Test failed deployment returns exit code 1."""
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest_path = complete_workspace / "manifests" / "test-manifest.yaml"

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = None
        args.parallel = None
        args.yes = True
        prepared = _prepared_plan()

        with (
            patch.object(orchestrator, "build_plan", return_value=prepared) as build,
            patch.object(orchestrator, "execute_plan") as execute,
            patch("siteops.cli._write_run_result"),
        ):
            execute.return_value = MagicMock(spec=RunResult, exit_code=1)

            exit_code = cmd_deploy(args, orchestrator)

        assert exit_code == 1
        build.assert_called_once()
        assert execute.call_args.args[0] is prepared

    def test_deploy_with_parallel_override(self, complete_workspace):
        """Test deploy passes parallel override to orchestrator."""
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest_path = complete_workspace / "manifests" / "test-manifest.yaml"

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = None
        args.parallel = 3
        args.yes = True
        prepared = _prepared_plan()

        with (
            patch.object(orchestrator, "build_plan", return_value=prepared) as build,
            patch.object(orchestrator, "execute_plan") as execute,
            patch("siteops.cli._write_run_result"),
        ):
            execute.return_value = MagicMock(spec=RunResult, exit_code=0)

            cmd_deploy(args, orchestrator)

            call_kwargs = build.call_args.kwargs
            assert call_kwargs["parallel_override"] == 3
            assert execute.call_args.args[0] is prepared

    def test_deploy_negative_parallel_rejected(self, complete_workspace, capsys):
        """Negative --parallel value is rejected at argparse time."""
        with patch.object(
            sys,
            "argv",
            [
                "siteops",
                "-w",
                str(complete_workspace),
                "deploy", "--yes",
                "manifests/test-manifest.yaml",
                "--parallel",
                "-1",
            ],
        ):
            with pytest.raises(SystemExit) as exc_info:
                main()
        assert exc_info.value.code == 2  # argparse error exit code
        assert "--parallel must be >= 0" in capsys.readouterr().err

    def test_deploy_parallel_max_alias(self, complete_workspace):
        """`--parallel max` is accepted and parses to the same value as `0`."""
        for alias in ("max", "auto", "0"):
            with patch.object(
                sys,
                "argv",
                [
                    "siteops",
                    "-w",
                    str(complete_workspace),
                    "deploy", "--yes",
                    "manifests/test-manifest.yaml",
                    "--parallel",
                    alias,
                ],
            ):
                with patch("siteops.cli.cmd_deploy") as mock_cmd:
                    mock_cmd.return_value = 0
                    with pytest.raises(SystemExit):
                        main()
                    args = mock_cmd.call_args[0][0]
                    assert args.parallel == 0, f"alias {alias!r} did not parse to 0"

    def test_deploy_parallel_invalid_string_rejected(self, complete_workspace, capsys):
        """A non-int, non-alias string for --parallel is rejected."""
        with patch.object(
            sys,
            "argv",
            [
                "siteops",
                "-w",
                str(complete_workspace),
                "deploy", "--yes",
                "manifests/test-manifest.yaml",
                "--parallel",
                "bogus",
            ],
        ):
            with pytest.raises(SystemExit):
                main()
        assert "must be a non-negative integer or 'max' / 'auto'" in capsys.readouterr().err

    def test_deploy_with_selector(self, complete_workspace):
        """Test deploy passes selector to orchestrator."""
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest_path = complete_workspace / "manifests" / "test-manifest.yaml"

        args = Namespace()
        args.manifest = manifest_path
        args.workspace = complete_workspace
        args.selector = "environment=dev"
        args.parallel = None
        args.yes = True
        prepared = _prepared_plan()

        with (
            patch.object(orchestrator, "build_plan", return_value=prepared) as build,
            patch.object(orchestrator, "execute_plan") as execute,
            patch("siteops.cli._write_run_result"),
        ):
            execute.return_value = MagicMock(spec=RunResult, exit_code=0)

            cmd_deploy(args, orchestrator)

            call_kwargs = build.call_args.kwargs
            assert call_kwargs["selector"] == "environment=dev"
            assert execute.call_args.args[0] is prepared


class TestMainArgumentParsing:
    """Tests for CLI argument parsing."""

    def test_help_shows_commands(self, capsys):
        """Test help shows available commands."""
        with patch.object(sys, "argv", ["siteops", "--help"]):
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code == 0

        captured = capsys.readouterr()
        assert "deploy" in captured.out
        assert "validate" in captured.out
        assert "sites" in captured.out

    def test_help_leads_with_operator_work_and_distinguishes_global_options(self, capsys):
        with patch.object(sys, "argv", ["siteops", "--help"]):
            with pytest.raises(SystemExit) as stopped:
                main()
        assert stopped.value.code == 0
        help_text = capsys.readouterr().out
        rows = help_text.split("positional arguments:", 1)[1].split("options:", 1)[0]
        order = re.findall(
            r"^    (browse|inputs|sites|validate|plan|deploy|project|source|index|cache)\s",
            rows, flags=re.MULTILINE,
        )
        assert order == [
            "browse", "inputs", "sites", "validate", "plan", "deploy",
            "project", "source", "index", "cache",
        ]
        assert "Global options such as -w, --project and --approved-source go before the command." in help_text
        assert "siteops --approved-source official project pin ./factory --release <release>" in help_text

    @pytest.mark.parametrize("command", ["validate", "plan", "deploy"])
    def test_misplaced_project_is_not_interpreted_as_projection(
        self, capsys, command,
    ):
        with (
            patch.object(
                sys, "argv",
                ["siteops", command, "aio-install", "--project", "publishable",
                 "--output", "json"],
            ),
            patch("siteops.cli.open_command_context", side_effect=AssertionError("No content read")),
        ):
            with pytest.raises(SystemExit) as stopped:
                main()
        assert stopped.value.code == 2
        error = capsys.readouterr().err
        assert error == (
            "siteops: error: --project is a global option. Put it before the command: "
            f"siteops --project DIRECTORY {command} ...\n"
        )

    @pytest.mark.parametrize(("arguments", "expected"), [
        (["plan", "aio-install", "-w", "workspace"], "-w is a global option"),
        (["inputs", "aio-install", "--workspace=workspace"], "--workspace is a global option"),
        (["sites", "-v"], "-v is a global option"),
        (["deploy", "aio-install", "--trust-policy", "p", "--trusted-root", "r"],
         "--trust-policy and --trusted-root are global options. Put them before the command: "
         "siteops --trust-policy FILE --trusted-root FILE deploy ..."),
        (["project", "pin", "--approved-source", "official"],
         "Put it before the command: siteops --approved-source NAME project pin ..."),
        (["source", "list", "--extra-sites-dir", "d"], "--extra-sites-dir is a global option"),
    ])
    def test_global_option_after_the_command_names_the_option_and_its_place(
        self, capsys, arguments, expected,
    ):
        with (
            patch.object(sys, "argv", ["siteops", *arguments]),
            patch("siteops.cli.open_command_context", side_effect=AssertionError("No content read")),
            patch("siteops.cli.cmd_project", side_effect=AssertionError("No project write")),
            patch("siteops.cli.cmd_source", side_effect=AssertionError("No source read")),
        ):
            with pytest.raises(SystemExit) as stopped:
                main()
        assert stopped.value.code == 2
        error = capsys.readouterr().err
        assert expected in error
        assert "usage:" not in error and "unrecognized arguments" not in error

    def test_other_unknown_arguments_keep_the_usage_error(self, capsys):
        with patch.object(sys, "argv", ["siteops", "plan", "aio-install", "--bogus"]):
            with pytest.raises(SystemExit) as stopped:
                main()
        assert stopped.value.code == 2
        assert "unrecognized arguments: --bogus" in capsys.readouterr().err

    @pytest.mark.parametrize("arguments", [[], ["project"], ["source"], ["cache"]])
    def test_bare_group_prints_its_help(self, capsys, arguments):
        with patch.object(sys, "argv", ["siteops", *arguments]):
            with pytest.raises(SystemExit) as stopped:
                main()
        assert stopped.value.code == 2
        error = capsys.readouterr().err
        assert error.startswith(f"usage: siteops {' '.join(arguments)}".rstrip() + " [-h]")
        assert "the following arguments are required" not in error

    @pytest.mark.parametrize(("arguments", "expected"), [
        (["--help"], "Environment:\n  SITEOPS_REDACT_OUTPUT"),
        (["--help"], "SITEOPS_CACHE_DIR"),
        (["--help"], "SITEOPS_EXTRA_SITES_DIRS"),
        (["--help"], "  GH_TOKEN                  Optional GitHub token for source metadata requests."),
        (["--help"], "Redaction is on by default when GITHUB_ACTIONS or"),
        (["project", "--help"], "Pin a verified published release"),
        (["project", "show", "--help"], "Output format (default: plain)"),
        (["cache", "--help"], "SITEOPS_CACHE_DIR selects the cache directory"),
        (["cache", "remove", "--help"], "Cache entry kind, as shown by cache list"),
        (["index", "--help"], "For content authors:"),
        (["browse", "--help"], "Resolve the remote reference again before browsing"),
        (["browse", "--help"], "Include partials"),
        (["plan", "--help"], "0, max or auto for no limit"),
    ])
    def test_help_documents_groups_outputs_and_environment(self, capsys, arguments, expected):
        with patch.object(sys, "argv", ["siteops", *arguments]):
            with pytest.raises(SystemExit) as stopped:
                main()
        assert stopped.value.code == 0
        output = capsys.readouterr().out
        assert expected in output or expected in " ".join(output.split())

    def test_root_help_follows_the_published_journey_without_migration_text(self, capsys):
        with patch.object(sys, "argv", ["siteops", "--help"]):
            with pytest.raises(SystemExit) as stopped:
                main()
        assert stopped.value.code == 0
        help_text = capsys.readouterr().out
        journey = [
            "siteops source enroll official",
            'siteops browse --source "official@<release>"',
            'siteops inputs <manifest> --source "official@<release>"',
            'siteops deploy <manifest> --source "official@<release>" --input "<name>=<value>"',
            'siteops -w ./workspace plan <manifest> --input "<name>=<value>"',
        ]
        positions = [help_text.index(line) for line in journey]
        assert positions == sorted(positions)
        flat = " ".join(help_text.split())
        assert "an alternative to an approved source" in flat
        assert "required to create or use a workspace pin" not in flat
        assert "docs/" not in help_text
        assert "To see a deployment plan" not in flat

    def test_source_enrollment_rejects_abbreviated_authority_option(self, capsys):
        with (
            patch.object(
                sys, "argv",
                ["siteops", "source", "enroll", "approved", "--sour", "github:example/repo"],
            ),
            patch("siteops.cli.cmd_source", side_effect=AssertionError("No source enrollment")),
        ):
            with pytest.raises(SystemExit) as stopped:
                main()
        assert stopped.value.code == 2
        assert "unrecognized arguments: --sour" in capsys.readouterr().err

    @pytest.mark.parametrize(("arguments", "expected"), [
        (["source", "--help"], "Enroll or renew an approved source"),
        (["source", "enroll", "--help"], "--trust-policy FILE"),
        (["source", "show", "--help"], "private"),
        (["source", "list", "--help"], "private"),
        (["source", "remove", "--help"], "workspace pin"),
        (["project", "pin", "--help"], "@RELEASE"),
    ])
    def test_source_and_project_help_explain_requiredness_and_effects(
        self, capsys, arguments, expected,
    ):
        with patch.object(sys, "argv", ["siteops", *arguments]):
            with pytest.raises(SystemExit) as stopped:
                main()
        assert stopped.value.code == 0
        assert expected in capsys.readouterr().out

    @pytest.mark.parametrize(("option", "first", "second"), [
        ("-w", "one", "two"),
        ("--project", "one", "two"),
        ("--trust-policy", "one.json", "two.json"),
        ("--trusted-root", "one.jsonl", "two.jsonl"),
        ("--approved-source", "one", "two"),
    ])
    def test_repeated_global_content_and_trust_selection_fails_before_use(
        self, capsys, option, first, second,
    ):
        with (
            patch.object(sys, "argv", ["siteops", option, first, option, second, "sites"]),
            patch("siteops.cli.open_command_context", side_effect=AssertionError("No source read")),
        ):
            with pytest.raises(SystemExit) as stopped:
                main()
        assert stopped.value.code == 2
        output = capsys.readouterr().err
        assert option in output and "only once" in output
        assert first not in output and second not in output

    @pytest.mark.parametrize("arguments", [
        ["browse", "--source", "github:example/one", "--source", "github:example/two"],
        ["browse", "--ref", "first", "--ref", "second"],
        ["project", "pin", "--source", "github:example/one", "--source", "github:example/two"],
        ["project", "pin", "--release", "v1", "--release", "v2"],
        ["project", "pin", "--release-workspace", "one", "--release-workspace", "two"],
        ["source", "enroll", "approved", "--source", "github:example/one",
         "--source", "github:example/two"],
    ])
    def test_repeated_publisher_or_access_selection_fails_before_use(
        self, capsys, arguments,
    ):
        with (
            patch.object(sys, "argv", ["siteops", *arguments]),
            patch("siteops.cli.cmd_browse", side_effect=AssertionError("No remote read")),
            patch("siteops.cli.cmd_project", side_effect=AssertionError("No project write")),
            patch("siteops.cli.cmd_source", side_effect=AssertionError("No source enrollment")),
        ):
            with pytest.raises(SystemExit) as stopped:
                main()
        assert stopped.value.code == 2
        assert "only once" in capsys.readouterr().err

    def test_browse_auth_option_is_rejected_before_any_read(self, capsys):
        with (
            patch.object(sys, "argv", ["siteops", "browse", "--source", "github:example/one", "--auth", "cli"]),
            patch("siteops.cli.cmd_browse", side_effect=AssertionError("No remote read")),
        ):
            with pytest.raises(SystemExit) as stopped:
                main()
        assert stopped.value.code == 2
        assert "unrecognized arguments: --auth" in capsys.readouterr().err

    @pytest.mark.parametrize("command", ["plan", "deploy"])
    def test_repeated_parallel_cap_does_not_silently_change_fleet_concurrency(
        self, capsys, command,
    ):
        with (
            patch.object(
                sys, "argv",
                ["siteops", command, "aio-install", "--parallel", "3", "-p", "0"],
            ),
            patch("siteops.cli.open_command_context", side_effect=AssertionError("No Site read")),
        ):
            with pytest.raises(SystemExit) as stopped:
                main()
        assert stopped.value.code == 2
        assert "--parallel" in capsys.readouterr().err

    def test_version_flag(self, capsys):
        """Test --version shows version."""
        from siteops import __version__

        with patch.object(sys, "argv", ["siteops", "--version"]):
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code == 0

        captured = capsys.readouterr()
        assert __version__ in captured.out

    def test_deploy_requires_manifest(self, complete_workspace, capsys):
        """Test deploy command requires manifest argument."""
        with patch.object(
            sys,
            "argv",
            ["siteops", "-w", str(complete_workspace), "deploy", "--yes"],
        ):
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code != 0

    def test_validate_requires_manifest(self, complete_workspace, capsys):
        """Test validate command requires manifest argument."""
        with patch.object(
            sys,
            "argv",
            ["siteops", "-w", str(complete_workspace), "validate"],
        ):
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code != 0

    @pytest.mark.parametrize("arguments", [
        ["validate", "aio-install", "--plan"],
        ["validate", "aio-install", "--read-resources"],
        ["deploy", "aio-install", "--dry-run"],
        ["deploy", "aio-install", "--dry-run=true"],
        ["plan", "aio-install", "--read-resources"],
        ["deploy", "aio-install", "--read-resources"],
        *[[command, "aio-install", "--offline"]
          for command in ("inputs", "validate", "plan", "deploy")],
        ["browse", "--offline"],
    ])
    def test_removed_preview_options_fail_before_content_access(self, capsys, arguments):
        with (
            patch.object(sys, "argv", ["siteops", *arguments]),
            patch("siteops.cli.open_command_context", side_effect=AssertionError("No content read")),
        ):
            with pytest.raises(SystemExit) as stopped:
                main()
        assert stopped.value.code == 2
        output = capsys.readouterr()
        assert output.out == ""
        assert "unrecognized arguments:" in output.err
        assert arguments[-1].split("=")[0] in output.err or "--dry-run" in output.err

    def test_deploy_parallel_flag(self, complete_workspace):
        """Test -p/--parallel flag is parsed correctly."""
        manifest_path = complete_workspace / "manifests" / "test-manifest.yaml"

        with patch.object(
            sys,
            "argv",
            [
                "siteops",
                "-w",
                str(complete_workspace),
                "deploy", "--yes",
                str(manifest_path),
                "-p",
                "5",
            ],
        ):
            with patch("siteops.cli.cmd_deploy") as mock_cmd:
                mock_cmd.return_value = 0
                with pytest.raises(SystemExit):
                    main()

                args = mock_cmd.call_args[0][0]
                assert args.parallel == 5

    def test_deploy_selector_flag(self, complete_workspace):
        """Test -l/--selector flag is parsed correctly."""
        manifest_path = complete_workspace / "manifests" / "test-manifest.yaml"

        with patch.object(
            sys,
            "argv",
            [
                "siteops",
                "-w",
                str(complete_workspace),
                "deploy", "--yes",
                str(manifest_path),
                "-l",
                "env=prod",
            ],
        ):
            with patch("siteops.cli.cmd_deploy") as mock_cmd:
                mock_cmd.return_value = 0
                with pytest.raises(SystemExit):
                    main()

                args = mock_cmd.call_args[0][0]
                assert args.selector == "env=prod"

    def test_deploy_selector_flag_repeatable(self, complete_workspace):
        """Multiple -l flags merge into a single comma-joined string."""
        manifest_path = complete_workspace / "manifests" / "test-manifest.yaml"

        with patch.object(
            sys,
            "argv",
            [
                "siteops",
                "-w",
                str(complete_workspace),
                "deploy", "--yes",
                str(manifest_path),
                "-l",
                "name=a",
                "-l",
                "name=b",
                "-l",
                "env=prod",
            ],
        ):
            with patch("siteops.cli.cmd_deploy") as mock_cmd:
                mock_cmd.return_value = 0
                with pytest.raises(SystemExit):
                    main()

                args = mock_cmd.call_args[0][0]
                # Joined in CLI order. Downstream parse_selector applies the
                # name-OR and non-name-error rules.
                assert args.selector == "name=a,name=b,env=prod"

    def test_plan_describe_flag(self, complete_workspace):
        """Plan description is independent of global log verbosity."""
        manifest_path = complete_workspace / "manifests" / "test-manifest.yaml"

        with patch.object(
            sys,
            "argv",
            [
                "siteops",
                "-w",
                str(complete_workspace),
                "plan",
                str(manifest_path),
                "--describe",
            ],
        ):
            with patch("siteops.cli.cmd_plan") as mock_cmd:
                mock_cmd.return_value = 0
                with pytest.raises(SystemExit):
                    main()

                args = mock_cmd.call_args[0][0]
                assert args.describe is True
                assert args.verbose is False

    def test_plan_command_defaults_to_executable_preflight(
        self,
        complete_workspace,
    ):
        manifest_path = (
            complete_workspace
            / "manifests"
            / "test-manifest.yaml"
        )

        with patch.object(
            sys,
            "argv",
            [
                "siteops",
                "-w",
                str(complete_workspace),
                "plan",
                str(manifest_path),
                "--output",
                "json",
                "--projection",
                "publishable",
            ],
        ):
            with patch("siteops.cli.cmd_plan") as mock_cmd:
                mock_cmd.return_value = 0
                with pytest.raises(SystemExit):
                    main()

                args = mock_cmd.call_args[0][0]
                assert args.describe is False
                assert args.output == "json"
                assert args.projection == "publishable"

    def test_verbose_is_global_and_reaches_every_subcommand(self, complete_workspace):
        """Global verbosity does not change the plan's preparation intent."""
        manifest_path = complete_workspace / "manifests" / "test-manifest.yaml"

        with patch.object(
            sys,
            "argv",
            [
                "siteops",
                "-v",
                "-w",
                str(complete_workspace),
                "plan",
                str(manifest_path),
            ],
        ):
            with patch("siteops.cli.cmd_plan") as mock_cmd:
                mock_cmd.return_value = 0
                with pytest.raises(SystemExit):
                    main()

                args = mock_cmd.call_args[0][0]
                assert args.verbose is True
                assert args.describe is False

    def test_sites_show_sources_flag(self, complete_workspace):
        """`--show-sources` names what it does. It used to be spelled `-v`."""
        with patch.object(
            sys,
            "argv",
            [
                "siteops",
                "-w",
                str(complete_workspace),
                "sites",
                "--show-sources",
            ],
        ):
            with patch("siteops.cli.cmd_sites") as mock_cmd:
                mock_cmd.return_value = 0
                with pytest.raises(SystemExit):
                    main()

                args = mock_cmd.call_args[0][0]
                assert args.show_sources is True

    def test_sites_selector_flag(self, complete_workspace):
        """Test sites -l flag is parsed correctly."""
        with patch.object(
            sys,
            "argv",
            [
                "siteops",
                "-w",
                str(complete_workspace),
                "sites",
                "-l",
                "region=eastus",
            ],
        ):
            with patch("siteops.cli.cmd_sites") as mock_cmd:
                mock_cmd.return_value = 0
                with pytest.raises(SystemExit):
                    main()

                args = mock_cmd.call_args[0][0]
                assert args.selector == "region=eastus"

    def test_workspace_default_when_no_discovery(self, tmp_path, monkeypatch):
        """When -w is omitted and cwd has no workspaces/ shape, defaults to cwd."""
        monkeypatch.chdir(tmp_path)
        with patch.object(
            sys,
            "argv",
            ["siteops", "sites"],
        ):
            with patch("siteops.cli.cmd_sites") as mock_cmd:
                mock_cmd.return_value = 0
                with pytest.raises(SystemExit):
                    main()

                args = mock_cmd.call_args[0][0]
                assert args.workspace == tmp_path.resolve()

    def test_workspace_auto_discovered_from_workspaces_dir(self, tmp_path, monkeypatch):
        """When cwd has workspaces/<single>/ with workspace shape, auto-discover it."""
        ws = tmp_path / "workspaces" / "iot-operations"
        (ws / "sites").mkdir(parents=True)
        (ws / "manifests").mkdir()
        monkeypatch.chdir(tmp_path)
        with patch.object(
            sys,
            "argv",
            ["siteops", "sites"],
        ):
            with patch("siteops.cli.cmd_sites") as mock_cmd:
                mock_cmd.return_value = 0
                with pytest.raises(SystemExit):
                    main()

                args = mock_cmd.call_args[0][0]
                assert args.workspace == ws.resolve()

    def test_workspace_auto_discovery_ambiguous_falls_back(self, tmp_path, monkeypatch):
        """When workspaces/ contains multiple workspace-shaped dirs, fall back to cwd."""
        for name in ("a", "b"):
            ws = tmp_path / "workspaces" / name
            (ws / "sites").mkdir(parents=True)
            (ws / "manifests").mkdir()
        monkeypatch.chdir(tmp_path)
        with patch.object(
            sys,
            "argv",
            ["siteops", "sites"],
        ):
            with patch("siteops.cli.cmd_sites") as mock_cmd:
                mock_cmd.return_value = 0
                with pytest.raises(SystemExit):
                    main()

                args = mock_cmd.call_args[0][0]
                # Ambiguous discovery: caller falls back to cwd, which here
                # is not itself a valid workspace but is still passed through
                # for the orchestrator to error on (preserves prior behavior).
                assert args.workspace == tmp_path.resolve()


class TestImportingTheCli:
    """Importing the CLI reads no execution setting and changes no environment value."""

    def _run(self, script: str, **environment: str) -> subprocess.CompletedProcess[str]:
        env = {key: value for key, value in os.environ.items() if key != "AZURE_HTTP_USER_AGENT"}
        env.update(environment)
        return subprocess.run(
            [sys.executable, "-c", script, "--help"], env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=120, check=False,
        )

    def test_help_runs_with_unusable_execution_settings(self):
        result = self._run(
            "from siteops.cli import main; main()",
            SITEOPS_ARC_PROXY_WAIT="3m",
            SITEOPS_ARC_PROXY_MAX_PORT_RETRIES="many",
            SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS="",
        )
        assert result.returncode == 0, result.stderr
        assert "SITEOPS_ARC_PROXY_WAIT" in result.stdout

    def test_import_leaves_the_azure_cli_user_agent_unset(self):
        result = self._run(
            "import os, siteops.cli; print(os.environ.get('AZURE_HTTP_USER_AGENT', '<unset>'))"
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "<unset>"


class TestPrintValue:
    """Tests for _print_value helper function."""

    def test_print_simple_dict(self, capsys):
        """Test printing a simple flat dictionary."""
        from siteops.cli import _print_value

        _print_value({"key1": "value1", "key2": 42}, indent=0)

        captured = capsys.readouterr()
        assert "key1: value1" in captured.out
        assert "key2: 42" in captured.out

    def test_print_nested_dict(self, capsys):
        """Test printing a nested dictionary."""
        from siteops.cli import _print_value

        _print_value(
            {
                "outer": {
                    "inner": "value",
                    "number": 123,
                }
            },
            indent=0,
        )

        captured = capsys.readouterr()
        assert "outer:" in captured.out
        assert "inner: value" in captured.out
        assert "number: 123" in captured.out

    def test_print_deeply_nested_dict(self, capsys):
        """Test printing a deeply nested dictionary."""
        from siteops.cli import _print_value

        _print_value(
            {
                "level1": {
                    "level2": {
                        "level3": {
                            "deepValue": "found",
                        }
                    }
                }
            },
            indent=0,
        )

        captured = capsys.readouterr()
        assert "level1:" in captured.out
        assert "level2:" in captured.out
        assert "level3:" in captured.out
        assert "deepValue: found" in captured.out

    def test_print_simple_list(self, capsys):
        """Simple lists use inline YAML spelling rather than Python reprs."""
        from siteops.cli import _print_value

        _print_value({"items": ["a", "b", "c"]}, indent=0)

        captured = capsys.readouterr()
        assert "items: [a, b, c]" in captured.out

    def test_print_uses_yaml_scalars(self, capsys):
        from siteops.cli import _print_value

        _print_value(
            {"enabled": False, "on": True, "unset": None, "empty": "", "text": "2608", "nested": {}},
            indent=0,
        )

        output = capsys.readouterr().out.splitlines()
        assert output == [
            "enabled: false",
            "on: true",
            "unset: null",
            "empty: ''",
            "text: '2608'",
            "nested: {}",
        ]

    def test_print_complex_list(self, capsys):
        """Test printing a list of dictionaries."""
        from siteops.cli import _print_value

        _print_value(
            {
                "endpoints": [
                    {"host": "10.0.1.100", "port": 4840},
                    {"host": "10.0.1.101", "port": 4840},
                ]
            },
            indent=0,
        )

        captured = capsys.readouterr()
        assert "endpoints:" in captured.out
        assert "[0]:" in captured.out
        assert "host: 10.0.1.100" in captured.out
        assert "port: 4840" in captured.out
        assert "[1]:" in captured.out
        assert "host: 10.0.1.101" in captured.out

    def test_print_empty_list(self, capsys):
        """Test printing an empty list."""
        from siteops.cli import _print_value

        _print_value({"items": []}, indent=0)

        captured = capsys.readouterr()
        assert "items: []" in captured.out

    def test_print_mixed_structure(self, capsys):
        """Test printing a mixed structure with dicts and lists."""
        from siteops.cli import _print_value

        _print_value(
            {
                "brokerConfig": {
                    "memoryProfile": "Medium",
                    "frontendReplicas": 2,
                },
                "tags": ["env:dev", "team:platform"],
                "clusterName": "my-cluster",
            },
            indent=0,
        )

        captured = capsys.readouterr()
        assert "brokerConfig:" in captured.out
        assert "memoryProfile: Medium" in captured.out
        assert "frontendReplicas: 2" in captured.out
        assert "tags: ['env:dev', 'team:platform']" in captured.out
        assert "clusterName: my-cluster" in captured.out

    def test_print_with_indentation(self, capsys):
        """Test that indentation is applied correctly."""
        from siteops.cli import _print_value

        _print_value({"key": "value"}, indent=4)

        captured = capsys.readouterr()
        assert "    key: value" in captured.out

    def test_print_bare_list_with_dicts(self, capsys):
        """Test printing a bare list of dicts (not wrapped in a dict key)."""
        from siteops.cli import _print_value

        _print_value(
            [{"name": "item1", "value": 10}, {"name": "item2", "value": 20}],
            indent=0,
        )

        captured = capsys.readouterr()
        # Bare list with dicts should show indexed items
        assert "[0]:" in captured.out
        assert "[1]:" in captured.out
        assert "name: item1" in captured.out
        assert "name: item2" in captured.out

    def test_print_bare_list_simple(self, capsys):
        """Test printing a bare list of simple values."""
        from siteops.cli import _print_value

        _print_value(["alpha", "beta", "gamma"], indent=0)

        captured = capsys.readouterr()
        # Bare list with simple values should show dash-prefixed items
        assert "- alpha" in captured.out
        assert "- beta" in captured.out
        assert "- gamma" in captured.out

    def test_print_scalar_value(self, capsys):
        """Test printing a scalar value directly."""
        from siteops.cli import _print_value

        _print_value("just a string", indent=2)

        captured = capsys.readouterr()
        assert "  just a string" in captured.out


class TestCmdSitesParameterDisplay:
    """Tests for parameter display in cmd_sites."""

    def test_sites_shows_parameters_as_key_values(self, tmp_path, capsys, monkeypatch):
        """Test that parameters are shown as key-value pairs, not just keys."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "sites").mkdir()

        site_file = workspace / "sites" / "test-site.yaml"
        site_file.write_text(
            """
apiVersion: siteops/v1
kind: Site
name: test-site
subscription: "00000000-0000-0000-0000-000000000000"
resourceGroup: rg-test
location: eastus
parameters:
  clusterName: my-cluster
  customLocationName: my-cl
  defaultDataflowInstanceCount: 1
"""
        )

        import sys
        from argparse import Namespace

        from siteops.cli import cmd_sites
        from siteops.orchestrator import Orchestrator

        monkeypatch.setattr(sys, "argv", ["siteops", "-w", str(workspace), "sites"])

        orchestrator = Orchestrator(workspace)
        args = Namespace(selector=None, show_sources=False)

        cmd_sites(args, orchestrator)

        captured = capsys.readouterr()
        # Should show actual values, not just keys
        assert "clusterName: my-cluster" in captured.out
        assert "customLocationName: my-cl" in captured.out
        assert "defaultDataflowInstanceCount: 1" in captured.out
        # Should NOT show as array of keys
        assert "['clusterName'" not in captured.out

    def test_sites_shows_nested_parameters(self, tmp_path, capsys, monkeypatch):
        """Test that nested parameters are displayed with proper structure."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "sites").mkdir()

        site_file = workspace / "sites" / "test-site.yaml"
        site_file.write_text(
            """
apiVersion: siteops/v1
kind: Site
name: test-site
subscription: "00000000-0000-0000-0000-000000000000"
resourceGroup: rg-test
location: eastus
parameters:
  clusterName: my-cluster
  brokerConfig:
    memoryProfile: Medium
    frontendReplicas: 2
    backendWorkers: 4
"""
        )

        from argparse import Namespace

        from siteops.cli import cmd_sites
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(workspace)
        args = Namespace(selector=None, show_sources=False)

        cmd_sites(args, orchestrator)

        captured = capsys.readouterr()
        # Should show nested structure
        assert "brokerConfig:" in captured.out
        assert "memoryProfile: Medium" in captured.out
        assert "frontendReplicas: 2" in captured.out
        assert "backendWorkers: 4" in captured.out

    def test_sites_shows_overlay_values(self, tmp_path, capsys):
        """Test that overlay values are displayed (merged correctly)."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "sites").mkdir()
        (workspace / "sites.local").mkdir()

        # Base site with placeholder values
        site_file = workspace / "sites" / "test-site.yaml"
        site_file.write_text(
            """
apiVersion: siteops/v1
kind: Site
name: test-site
subscription: "00000000-0000-0000-0000-000000000000"
resourceGroup: rg-placeholder
location: eastus
parameters:
  clusterName: placeholder-cluster
"""
        )

        # Overlay with real values
        overlay_file = workspace / "sites.local" / "test-site.yaml"
        overlay_file.write_text(
            """
subscription: "real-subscription-id"
resourceGroup: rg-real
parameters:
  clusterName: real-cluster
"""
        )

        from argparse import Namespace

        from siteops.cli import cmd_sites
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(workspace)
        args = Namespace(selector=None, show_sources=False)

        cmd_sites(args, orchestrator)

        captured = capsys.readouterr()
        # Should show overlay values, not base values
        assert "real-subscription-id" in captured.out
        assert "rg-real" in captured.out
        assert "clusterName: real-cluster" in captured.out
        # Should NOT show placeholder values
        assert "00000000-0000-0000-0000-000000000000" not in captured.out
        assert "rg-placeholder" not in captured.out
        assert "placeholder-cluster" not in captured.out


class TestCmdSitesShowSourcesProvenance:
    """`--show-sources` annotates every leaf with its source file."""

    def test_show_sources_annotates_every_leaf(self, tmp_path, capsys):
        workspace = tmp_path / "workspace"
        (workspace / "sites" / "shared").mkdir(parents=True)
        (workspace / "sites" / "shared" / "base.yaml").write_text(
            """
apiVersion: siteops/v1
kind: SiteTemplate
name: base
subscription: shared-sub
labels:
  team: platform
properties:
  defaultRelease: r1
""",
            encoding="utf-8",
        )
        (workspace / "sites" / "munich.yaml").write_text(
            """
apiVersion: siteops/v1
kind: Site
name: munich
inherits: shared/base.yaml
resourceGroup: rg-munich
location: eastus
labels:
  environment: dev
""",
            encoding="utf-8",
        )

        from argparse import Namespace

        from siteops.cli import cmd_sites
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(workspace)
        args = Namespace(name=None, selector="name=munich", show_sources=True, output="plain")

        cmd_sites(args, orchestrator)

        captured = capsys.readouterr()
        # Inherited values point at the shared template.
        assert "subscription:   shared-sub" in captured.out
        assert "shared/base.yaml" in captured.out
        # Site-defined values point at the leaf file.
        assert "rg-munich" in captured.out
        assert "sites/munich.yaml" in captured.out
        # Inherited and site-defined labels are both annotated.
        assert "team: platform" in captured.out
        assert "environment: dev" in captured.out

    def test_non_verbose_skips_provenance(self, tmp_path, capsys):
        """The bare listing skips the provenance walk to stay fast."""
        workspace = tmp_path / "workspace"
        (workspace / "sites").mkdir(parents=True)
        (workspace / "sites" / "munich.yaml").write_text(
            """
apiVersion: siteops/v1
kind: Site
name: munich
subscription: "00000000-0000-0000-0000-000000000000"
resourceGroup: rg
location: eastus
""",
            encoding="utf-8",
        )

        from argparse import Namespace

        from siteops.cli import cmd_sites
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(workspace)
        args = Namespace(name=None, selector=None, show_sources=False, output="plain")

        cmd_sites(args, orchestrator)

        captured = capsys.readouterr()
        # No origin annotation in non-verbose output.
        assert "# sites/" not in captured.out


class TestPlanOutputIsSeparateFromLogVerbosity:
    """Planning and log verbosity are independent command choices."""

    def _args(self, workspace, manifest, **overrides):
        from argparse import Namespace

        values = {
            "manifest": manifest,
            "workspace": workspace,
            "selector": None,
            "verbose": False,
        }
        values.update(overrides)
        return Namespace(**values)

    @pytest.mark.parametrize("verbose", [False, True])
    def test_validate_never_builds_a_plan(
        self, complete_workspace, verbose
    ):
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(complete_workspace, manifest, verbose=verbose)

        with patch.object(
            orchestrator,
            "build_plan",
            side_effect=AssertionError("Validate must remain compile-free"),
        ) as build_plan:
            exit_code = cmd_validate(args, orchestrator)

        assert exit_code == 0
        build_plan.assert_not_called()

    def test_deploy_prepares_once_and_executes_that_plan(self, complete_workspace):
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(
            complete_workspace, manifest, yes=True, parallel=None,
            output="plain",
        )

        completed_run = MagicMock(spec=RunResult, exit_code=0)
        prepared = _prepared_plan()
        with (
            patch.object(
                orchestrator,
                "build_plan",
                return_value=prepared,
            ) as build_plan,
            patch(
                "siteops.cli.render_plain_plan",
                side_effect=AssertionError("Unattended approval must not reveal a private plan"),
            ) as render_plan,
            patch.object(
                orchestrator,
                "execute_plan",
                return_value=completed_run,
            ) as execute,
            patch("siteops.cli._write_run_result") as write_result,
        ):
            exit_code = cmd_deploy(args, orchestrator)

        assert exit_code == 0
        build_plan.assert_called_once_with(
            manifest, selector=None, parallel_override=None,
            intent=PlanIntent.EXECUTABLE,
        )
        render_plan.assert_not_called()
        write_result.assert_called_once()
        execute.assert_called_once()
        assert execute.call_args.args[0] is prepared
        assert callable(execute.call_args.kwargs["progress"])

    @pytest.mark.parametrize(
        ("describe", "intent"),
        [
            (False, PlanIntent.EXECUTABLE),
            (True, PlanIntent.DESCRIBE),
        ],
    )
    def test_plan_delegates_preparation_intent_once(
        self,
        complete_workspace,
        describe,
        intent,
    ):
        manifest = (
            complete_workspace
            / "manifests"
            / "test-manifest.yaml"
        )
        args = self._args(
            complete_workspace,
            manifest,
            describe=describe,
            output="plain",
            projection=None,
        )
        orchestrator = MagicMock()
        orchestrator.validate.return_value = ValidationResult()
        orchestrator.skipped_sites = []
        from siteops.orchestrator import Orchestrator

        result = Orchestrator(complete_workspace).build_plan(manifest, intent=PlanIntent.DESCRIBE)
        orchestrator.build_plan.return_value = result

        with patch(
            "siteops.cli.render_plain_plan",
            return_value="plan\n",
        ):
            exit_code = cmd_plan(args, orchestrator)

        assert exit_code == 0
        orchestrator.validate.assert_not_called()
        orchestrator.build_plan.assert_called_once_with(
            manifest,
            None,
            intent=intent,
            parallel_override=None,
        )

    def test_deploy_refuses_invalid_inputs_before_compilation(
        self,
        complete_workspace,
    ):
        manifest = (
            complete_workspace
            / "manifests"
            / "test-manifest.yaml"
        )
        args = self._args(
            complete_workspace,
            manifest,
            yes=True,
            parallel=None,
        )
        from siteops.orchestrator import Orchestrator

        document = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        document["steps"].append(
            {
                "name": "apply",
                "type": "kubectl",
                "operation": "apply",
                "arc": {"name": "cluster", "resourceGroup": "rg"},
                "files": ["missing.yaml"],
            }
        )
        manifest.write_text(yaml.safe_dump(document), encoding="utf-8")
        orchestrator = Orchestrator(complete_workspace)
        with (
            patch(
                "siteops.orchestrator.TemplateCompilationSession",
                side_effect=AssertionError("Invalid inputs must not compile"),
            ),
            patch.object(
                orchestrator.executor, "deploy_resource_group"
            ) as deploy,
        ):
            exit_code = cmd_deploy(args, orchestrator)

        assert exit_code == 1
        deploy.assert_not_called()

    def test_plan_without_targeting_returns_typed_invalid_document(
        self,
        complete_workspace,
        capsys,
    ):
        from siteops.orchestrator import Orchestrator

        manifest = complete_workspace / "manifests" / "library.yaml"
        manifest.write_text(
            """
apiVersion: siteops/v1
kind: Manifest
name: library
steps:
  - name: deploy
    template: templates/test.bicep
""",
            encoding="utf-8",
        )
        args = self._args(
            complete_workspace,
            manifest,
            describe=False,
            output="json",
            projection="publishable",
            parallel=None,
        )

        exit_code = cmd_plan(
            args,
            Orchestrator(complete_workspace),
        )

        document = json.loads(capsys.readouterr().out)
        assert exit_code == 1
        assert document["intent"] == "executable"
        assert document["diagnostics"][0]["code"] == (
            "plan.targeting-required"
        )

    def test_plan_rejects_an_incomplete_target_set(
        self,
        multi_site_workspace,
        capsys,
    ):
        from siteops.orchestrator import Orchestrator

        manifest = (
            multi_site_workspace
            / "manifests"
            / "multi-site.yaml"
        )
        (multi_site_workspace / "sites" / "bad-site.yaml").write_text(
            "name: bad-site\n\tlabels:\n", encoding="utf-8"
        )
        args = self._args(
            multi_site_workspace,
            manifest,
            describe=False,
            output="json",
            projection="publishable",
            parallel=None,
        )
        orchestrator = Orchestrator(multi_site_workspace)

        exit_code = cmd_plan(args, orchestrator)

        document = json.loads(capsys.readouterr().out)
        assert exit_code == 1
        assert any(item["code"] == "plan.target-set-incomplete" for item in document["diagnostics"])
        assert any(item["code"] == "content.syntax-invalid" for item in document["diagnostics"])
        assert "bad-site" not in json.dumps(document)

    def test_plan_reports_composition_error_without_traceback(
        self,
        complete_workspace,
        capsys,
    ):
        from siteops.composition import CompositionError
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(
            complete_workspace,
            manifest,
            describe=False,
            parallel=None,
        )

        with (
            patch.object(
                orchestrator,
                "build_plan",
                side_effect=CompositionError("reference does not resolve"),
            ),
            patch.object(orchestrator, "execute_plan") as execute,
        ):
            exit_code = cmd_plan(args, orchestrator)

        captured = capsys.readouterr()
        assert exit_code == 1
        assert "Error: reference does not resolve" in captured.err
        assert "Traceback" not in captured.err
        execute.assert_not_called()

    def test_redacted_plan_suppresses_composition_details(
        self,
        complete_workspace,
        capsys,
        monkeypatch,
    ):
        from siteops.composition import CompositionError
        from siteops.orchestrator import Orchestrator

        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(
            complete_workspace,
            manifest,
            describe=False,
            parallel=None,
        )
        detail = "private-set references private-resource"

        with (
            patch.object(
                orchestrator,
                "build_plan",
                side_effect=CompositionError(detail),
            ),
            patch.object(orchestrator, "execute_plan") as execute,
        ):
            exit_code = cmd_plan(args, orchestrator)

        captured = capsys.readouterr()
        assert exit_code == 1
        assert detail not in captured.err
        assert "Resource composition failed" in captured.err
        execute.assert_not_called()

    def test_redacted_plan_suppresses_parameter_selection_details(
        self,
        complete_workspace,
        capsys,
        monkeypatch,
    ):
        from siteops.models import ParameterSelectionError
        from siteops.orchestrator import Orchestrator

        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(
            complete_workspace,
            manifest,
            describe=False,
            parallel=None,
        )
        detail = "private-site selected private-set"

        with (
            patch.object(
                orchestrator,
                "build_plan",
                side_effect=ParameterSelectionError(detail),
            ),
            patch.object(orchestrator, "execute_plan") as execute,
        ):
            exit_code = cmd_plan(args, orchestrator)

        captured = capsys.readouterr()
        assert exit_code == 1
        assert detail not in captured.err
        assert "Parameter file selection failed" in captured.err
        execute.assert_not_called()


class TestVerboseSaysWhereTheOutputMoved:
    """`-v` changes logging, not Site provenance or plan preparation."""

    @pytest.mark.parametrize(
        ("verbose", "show_sources", "expected"),
        [(True, False, True), (True, True, False), (False, False, False)],
        ids=["verbose-without-flag", "verbose-with-flag", "neither"],
    )
    def test_sites_names_the_flag_that_shows_sources(
        self, complete_workspace, capsys, verbose, show_sources, expected
    ):
        from siteops.orchestrator import Orchestrator

        args = Namespace()
        args.workspace = complete_workspace
        args.site = None
        args.selector = None
        args.resolve = False
        args.verbose = verbose
        args.show_sources = show_sources

        cmd_sites(args, Orchestrator(complete_workspace))

        assert ("--show-sources" in capsys.readouterr().err) is expected


class TestAWorkspaceWhoseSitesAllFailIsDiagnosedAsSuch:
    """An empty result has two causes and they need different answers.

    A workspace with no site files needs one adding. A workspace whose site
    files were all rejected needs those files fixing, and telling the operator
    to add a site sends them to write a file they already have.
    """

    @pytest.fixture
    def broken_workspace(self, tmp_workspace):
        """A workspace whose only site carries a key the engine does not read."""
        (tmp_workspace / "sites" / "plant-east.yaml").write_text(
            "apiVersion: siteops/v1\nkind: Site\nname: plant-east\n"
            "subscription: sub\nlocation: eastus\nparamaters:\n  a: b\n",
            encoding="utf-8",
        )
        return tmp_workspace

    def _args(self, workspace, **overrides):
        args = Namespace()
        args.workspace = workspace
        args.site = None
        args.selector = None
        args.resolve = False
        args.verbose = False
        args.show_sources = False
        for key, value in overrides.items():
            setattr(args, key, value)
        return args

    def test_sites_reports_the_rejected_files_and_exits_nonzero(
        self, broken_workspace, capsys
    ):
        from siteops.orchestrator import Orchestrator

        exit_code = cmd_sites(self._args(broken_workspace), Orchestrator(broken_workspace))

        captured = capsys.readouterr()
        assert exit_code == 1
        assert "plant-east" in captured.err
        assert "No Sites found in the workspace" not in captured.out

    def test_an_empty_workspace_still_reports_an_empty_workspace(
        self, tmp_workspace, capsys
    ):
        """The other cause. Reporting rejected files here would be as wrong as
        the reverse."""
        from siteops.orchestrator import Orchestrator

        exit_code = cmd_sites(self._args(tmp_workspace), Orchestrator(tmp_workspace))

        captured = capsys.readouterr()
        assert exit_code == 0
        assert "No Sites found in the workspace" in captured.out

    def test_the_selector_explanation_names_the_rejected_files(self, broken_workspace):
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(broken_workspace)
        explanation = orchestrator.explain_no_match("environment=dev")

        assert "plant-east" in explanation
        assert "Add a site file" not in explanation

    def test_naming_a_rejected_site_reports_it_rather_than_raising(
        self, broken_workspace, capsys
    ):
        """`siteops sites <name>` is the direct way to ask why one site was
        rejected, so it has to answer rather than raise through as a
        traceback."""
        from siteops.orchestrator import Orchestrator

        args = self._args(broken_workspace)
        args.name = "plant-east"

        exit_code = cmd_sites(args, Orchestrator(broken_workspace))

        captured = capsys.readouterr()
        assert exit_code == 1
        assert "paramaters" in captured.err
        assert "Traceback" not in captured.err

    def test_a_missing_inherits_target_is_reported_rather_than_raising(
        self, tmp_workspace, capsys
    ):
        """A missing parent raises `FileNotFoundError`, not `ValueError`, so a
        handler covering only the latter still leaves a traceback."""
        from siteops.orchestrator import Orchestrator

        (tmp_workspace / "sites" / "plant-east.yaml").write_text(
            "apiVersion: siteops/v1\nkind: Site\nname: plant-east\n"
            "inherits: no-such-template.yaml\n",
            encoding="utf-8",
        )
        args = self._args(tmp_workspace)
        args.name = "plant-east"

        exit_code = cmd_sites(args, Orchestrator(tmp_workspace))

        captured = capsys.readouterr()
        assert exit_code == 1
        assert "no-such-template.yaml" in captured.err
        assert "Traceback" not in captured.err

    def test_show_sources_names_the_file_each_value_came_from(
        self, tmp_workspace, capsys
    ):
        """The provenance helper has its own tests. This is the command that
        has to call it, which is where an operator reads the answer."""
        from siteops.orchestrator import Orchestrator

        (tmp_workspace / "sites" / "base-site.yaml").write_text(
            "apiVersion: siteops/v1\nkind: SiteTemplate\n"
            "subscription: sub-from-parent\nlocation: eastus\n",
            encoding="utf-8",
        )
        (tmp_workspace / "sites" / "plant-east.yaml").write_text(
            "apiVersion: siteops/v1\nkind: Site\nname: plant-east\n"
            "inherits: base-site.yaml\nresourceGroup: rg-plant-east\n",
            encoding="utf-8",
        )
        args = self._args(tmp_workspace, show_sources=True)

        exit_code = cmd_sites(args, Orchestrator(tmp_workspace))

        captured = capsys.readouterr()
        assert exit_code == 0
        assert "base-site.yaml" in captured.out, (
            "the inherited value must name the file it came from"
        )


class TestDeployResultOutput:
    """The final result an operator or a pipeline actually consumes.

    These exercise the production call site rather than routing alone, so a
    document that reaches stdout is the one the reporting allowlist built.
    """

    def _args(self, workspace, manifest, **overrides):
        values = {
            "manifest": manifest,
            "workspace": workspace,
            "selector": None,
            "parallel": None,
            "yes": True,
            "verbose": False,
            "output": "json",
            "projection": None,
        }
        values.update(overrides)
        return Namespace(**values)

    def _run(self, *, interrupted=False, status=OperationStatus.SUCCEEDED):
        operation = OperationResult(
            identity=OperationIdentity(
                target="private-site",
                step="private-step",
            ),
            kind=OperationKind.DEPLOYMENT,
            status=status,
            elapsed=1.0,
            _deployment_name="private-deployment",
        )
        site = SiteResult.from_operations(
            target="private-site",
            kind=TargetKind.RESOURCE_GROUP,
            operations=(operation,),
            elapsed=1.0,
        )
        return RunResult.from_sites(
            (site,),
            elapsed=1.0,
            interrupted=interrupted,
        )

    def test_json_writes_one_publishable_run_document_to_stdout(
        self, complete_workspace, capsys
    ):
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(
            complete_workspace,
            manifest,
            projection="publishable",
        )

        prepared = _prepared_plan()
        with (
            patch.object(orchestrator, "build_plan", return_value=prepared) as build,
            patch.object(orchestrator, "execute_plan", return_value=self._run()) as execute,
        ):
            exit_code = cmd_deploy(args, orchestrator)

        captured = capsys.readouterr()
        document = json.loads(captured.out)
        assert exit_code == 0
        assert document["kind"] == "DeploymentRun"
        assert document["projection"] == "publishable"
        assert document["status"] == "succeeded"
        assert document["exitCode"] == 0
        assert document["summary"]["interrupted"] is False
        assert "private-site" not in captured.out
        assert "private-deployment" not in captured.out
        assert "Preparing executable deployment plan" in captured.err
        assert "private-site" not in captured.err
        build.assert_called_once()
        assert execute.call_args.args[0] is prepared
        assert isinstance(
            execute.call_args.kwargs["stop_requested"],
            threading.Event,
        )

    def test_progress_and_logging_stay_on_stderr(
        self, complete_workspace, capsys
    ):
        from siteops.orchestrator import Orchestrator
        from siteops.results import ProgressEvent, ProgressEventKind

        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(complete_workspace, manifest)

        def emit_progress(*_, **kwargs):
            kwargs["progress"](
                ProgressEvent(
                    kind=ProgressEventKind.TARGET_STARTED,
                    target="private-site",
                )
            )
            return self._run()

        with (
            patch.object(orchestrator, "build_plan", return_value=_prepared_plan()),
            patch.object(orchestrator, "execute_plan", side_effect=emit_progress),
        ):
            exit_code = cmd_deploy(args, orchestrator)

        captured = capsys.readouterr()
        assert exit_code == 0
        assert "[private-site] starting" in captured.err
        assert json.loads(captured.out)["kind"] == "DeploymentRun"

    @pytest.mark.parametrize("marker", ["GITHUB_ACTIONS", "TF_BUILD"])
    def test_a_ci_marker_defaults_json_to_the_publishable_projection(
        self, complete_workspace, capsys, monkeypatch, marker
    ):
        from siteops.orchestrator import Orchestrator
        from siteops.sanitize import REDACT_ENV

        monkeypatch.setenv(REDACT_ENV, "")
        monkeypatch.setenv(marker, "1")
        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(complete_workspace, manifest)

        with (
            patch.object(orchestrator, "build_plan", return_value=_prepared_plan()),
            patch.object(orchestrator, "execute_plan", return_value=self._run()),
        ):
            exit_code = cmd_deploy(args, orchestrator)

        captured = capsys.readouterr()
        assert exit_code == 0
        assert json.loads(captured.out)["projection"] == "publishable"
        assert "private-site" not in captured.out

    def test_an_explicit_private_projection_is_rejected_while_redacted(
        self, complete_workspace, capsys, monkeypatch
    ):
        from siteops.orchestrator import Orchestrator
        from siteops.sanitize import REDACT_ENV

        monkeypatch.setenv(REDACT_ENV, "1")
        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(
            complete_workspace,
            manifest,
            projection="local-private",
        )

        with (
            patch.object(orchestrator, "build_plan") as build,
            patch.object(orchestrator, "execute_plan") as execute,
        ):
            exit_code = cmd_deploy(args, orchestrator)

        captured = capsys.readouterr()
        assert exit_code == 1
        assert captured.out == ""
        assert "local-private output is unavailable" in captured.err
        build.assert_not_called()
        execute.assert_not_called()

    def _preparation_failure(self):
        return PlanNotExecutableError(
            PlanBuildResult(
                status=PlanStatus.INVALID,
                executable=False,
                plan=None,
                diagnostics=(
                    PlanDiagnostic(
                        code="validation.failed",
                        severity=DiagnosticSeverity.ERROR,
                        summary="Manifest validation failed.",
                        detail="private-site is missing private/path",
                    ),
                ),
                intent=PlanIntent.EXECUTABLE,
            )
        )

    def test_expected_preparation_failure_emits_a_typed_run_document(
        self, complete_workspace, capsys
    ):
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(
            complete_workspace,
            manifest,
            projection="publishable",
        )

        with (
            patch.object(orchestrator, "build_plan", return_value=self._preparation_failure().result),
            patch.object(orchestrator, "execute_plan") as execute,
        ):
            exit_code = cmd_deploy(args, orchestrator)

        captured = capsys.readouterr()
        document = json.loads(captured.out)
        assert exit_code == 1
        assert document["kind"] == "DeploymentRun"
        assert document["status"] == "invalid"
        assert document["exitCode"] == 1
        assert document["diagnostics"] == [
            published("run.validation-failed")
        ]
        assert "private-site" not in captured.out
        assert "private/path" not in captured.out
        execute.assert_not_called()

    @pytest.mark.parametrize("redacted", [False, True])
    def test_plain_preparation_failure_lists_every_blocking_diagnostic(
        self, complete_workspace, capsys, monkeypatch, redacted
    ):
        from siteops.orchestrator import Orchestrator

        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1" if redacted else "0")
        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        failure = PlanBuildResult(
            status=PlanStatus.INVALID,
            executable=False,
            plan=None,
            diagnostics=tuple(
                PlanDiagnostic(
                    code=code,
                    severity=DiagnosticSeverity.ERROR,
                    summary="Missing.",
                    detail=detail,
                )
                for code, detail in (
                    ("capability.arm-control-plane.missing", "Azure CLI was not found on PATH."),
                    ("capability.arc-proxy.missing", "Run `az extension add --name connectedk8s`."),
                )
            ),
            intent=PlanIntent.EXECUTABLE,
        )

        with (
            patch.object(orchestrator, "build_plan", return_value=failure),
            patch.object(orchestrator, "execute_plan") as execute,
        ):
            exit_code = cmd_deploy(
                self._args(complete_workspace, manifest, output="plain"), orchestrator,
            )

        error = capsys.readouterr().err
        assert exit_code == 1
        assert "Error:" in error
        assert ("plan.capability-unavailable" in error) is redacted
        assert "2 blocking problems" in error
        assert "`az extension add --name connectedk8s`" in error
        assert ("https://aka.ms/installazurecli" in error) is redacted
        assert ("Azure CLI was not found on PATH." in error) is not redacted
        execute.assert_not_called()

    def test_real_preparation_failure_emits_invalid_json_before_compilation(
        self, complete_workspace, capsys
    ):
        from siteops.orchestrator import Orchestrator

        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        document = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        document["steps"].append({
            "name": "apply",
            "type": "kubectl",
            "operation": "apply",
            "arc": {"name": "cluster", "resourceGroup": "rg"},
            "files": ["missing.yaml"],
        })
        manifest.write_text(yaml.safe_dump(document), encoding="utf-8")
        orchestrator = Orchestrator(complete_workspace)
        args = self._args(complete_workspace, manifest, projection="publishable")

        with patch(
            "siteops.orchestrator.TemplateCompilationSession",
            side_effect=AssertionError("Invalid preparation must not acquire tools"),
        ):
            exit_code = cmd_deploy(args, orchestrator)

        captured = capsys.readouterr()
        result = json.loads(captured.out)
        assert exit_code == result["exitCode"] == 1
        assert result["kind"] == "DeploymentRun"
        assert result["status"] == "invalid"
        assert result["summary"]["operations"]["total"] == 0
        assert "missing.yaml" not in captured.out

    def test_missing_manifest_in_json_mode_emits_invalid_run_document(
        self, complete_workspace, capsys
    ):
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        args = self._args(
            complete_workspace,
            complete_workspace / "manifests" / "missing.yaml",
        )
        with (
            patch.object(orchestrator, "build_plan") as build,
            patch.object(orchestrator, "execute_plan") as execute,
        ):
            exit_code = cmd_deploy(args, orchestrator)

        captured = capsys.readouterr()
        assert exit_code == 1
        document = json.loads(captured.out)
        assert document["status"] == "invalid"
        assert document["diagnostics"][0]["code"] == "lookup.missing"
        build.assert_not_called()
        execute.assert_not_called()

    def test_plain_preparation_failure_keeps_its_local_message(
        self, complete_workspace, capsys
    ):
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(complete_workspace, manifest, output="plain")

        with (
            patch.object(orchestrator, "build_plan", return_value=self._preparation_failure().result),
            patch.object(orchestrator, "execute_plan") as execute,
        ):
            exit_code = cmd_deploy(args, orchestrator)

        captured = capsys.readouterr()
        assert exit_code == 1
        assert captured.out == ""
        assert "private-site is missing private/path" in captured.err
        execute.assert_not_called()

    def test_an_unexpected_internal_failure_writes_no_run_document(
        self, complete_workspace, capsys
    ):
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(complete_workspace, manifest)

        with (
            patch.object(orchestrator, "build_plan", side_effect=RuntimeError("internal invariant")),
            patch.object(orchestrator, "execute_plan") as execute,
        ):
            with pytest.raises(RuntimeError):
                cmd_deploy(args, orchestrator)

        assert capsys.readouterr().out == ""
        execute.assert_not_called()

    def test_an_invalid_plan_emits_a_plan_document_and_never_executes(
        self, complete_workspace, capsys
    ):
        from siteops.orchestrator import Orchestrator

        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        document = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        document["steps"].append(
            {
                "name": "apply",
                "type": "kubectl",
                "operation": "apply",
                "arc": {"name": "cluster", "resourceGroup": "rg"},
                "files": ["missing.yaml"],
            }
        )
        manifest.write_text(yaml.safe_dump(document), encoding="utf-8")
        orchestrator = Orchestrator(complete_workspace)
        args = self._args(
            complete_workspace,
            manifest,
            describe=True,
            projection="publishable",
        )

        with (
            patch(
                "siteops.orchestrator.TemplateCompilationSession",
                side_effect=AssertionError("Describe must not compile"),
            ),
            patch.object(orchestrator, "execute_plan") as execute,
        ):
            exit_code = cmd_plan(args, orchestrator)

        captured = capsys.readouterr()
        plan_document = json.loads(captured.out)
        assert exit_code == 1
        assert plan_document["kind"] == "DeploymentPlan"
        execute.assert_not_called()

    def test_plain_output_reports_the_final_summary(
        self, complete_workspace, capsys
    ):
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(complete_workspace, manifest, output="plain")

        with (
            patch.object(orchestrator, "build_plan", return_value=_prepared_plan()),
            patch.object(orchestrator, "execute_plan", return_value=self._run()),
        ):
            exit_code = cmd_deploy(args, orchestrator)

        captured = capsys.readouterr()
        assert exit_code == 0
        assert "Deployment summary" in captured.out
        assert "private-site" in captured.out


class TestJsonResultForEveryExpectedError:
    """With `--output json`, an expected error still writes the command's one result document."""

    def _args(self, workspace, manifest, **overrides):
        values = {
            "command": "plan", "manifest": manifest, "workspace": workspace, "selector": None,
            "parallel": None, "yes": True, "verbose": False, "describe": False,
            "output": "json", "projection": "publishable",
        }
        values.update(overrides)
        return Namespace(**values)

    def _main(self, argv, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["siteops", *argv])
        with pytest.raises(SystemExit) as stopped:
            main()
        captured = capsys.readouterr()
        return stopped.value.code, captured.out, captured.err

    @pytest.mark.parametrize("projection", ["publishable", "local-private"])
    @pytest.mark.parametrize(("describe", "intent"), [(True, "describe"), (False, "executable")])
    @pytest.mark.parametrize("manifest", ["manifests/missing.yaml", "no-such-manifest"])
    def test_a_lookup_failure_keeps_the_requested_plan_intent(
        self, complete_workspace, capsys, projection, describe, intent, manifest,
    ):
        from siteops.orchestrator import Orchestrator

        args = self._args(
            complete_workspace, manifest, describe=describe, projection=projection,
        )

        exit_code = cmd_plan(args, Orchestrator(complete_workspace))

        document = json.loads(capsys.readouterr().out)
        assert exit_code == 1
        assert (document["status"], document["executable"], document["intent"]) == (
            "invalid", False, intent,
        )
        assert document["diagnostics"][0]["code"] == "lookup.missing"

    @pytest.mark.parametrize(("error", "code", "source"), [
        ("composition", "plan.composition-invalid", "composition.invalid"),
        ("parameters", "plan.parameter-selection-invalid", "parameter-selection.invalid"),
    ])
    def test_plan_reports_a_preparation_error_as_an_invalid_plan(
        self, complete_workspace, capsys, error, code, source,
    ):
        from siteops.composition import CompositionError
        from siteops.models import ParameterSelectionError
        from siteops.orchestrator import Orchestrator

        kind = CompositionError if error == "composition" else ParameterSelectionError
        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(complete_workspace, manifest, describe=True)

        with patch.object(orchestrator, "build_plan", side_effect=kind("private-set needs private-site")):
            exit_code = cmd_plan(args, orchestrator)

        captured = capsys.readouterr()
        document = json.loads(captured.out)
        assert exit_code == 1
        assert (document["kind"], document["status"], document["intent"]) == (
            "DeploymentPlan", "invalid", "describe",
        )
        assert document["diagnostics"][0] == published(code, source_code=source)
        assert "private-set" not in captured.out
        assert "Error: private-set needs private-site" in captured.err

    @pytest.mark.parametrize(("stage", "error", "code", "source"), [
        ("build_plan", "composition", "run.preparation-invalid", "composition.invalid"),
        ("build_plan", "parameters", "run.preparation-invalid", "parameter-selection.invalid"),
        ("check_execution", "subscriptions", "run.validation-failed", "validation.failed"),
        ("check_execution", "settings", "run.execution-setting-invalid", None),
    ])
    def test_deploy_reports_a_preparation_error_as_an_invalid_run(
        self, complete_workspace, capsys, stage, error, code, source,
    ):
        from siteops.composition import CompositionError
        from siteops.executor import ExecutionSettingError
        from siteops.models import MultipleSubscriptionSitesError, ParameterSelectionError
        from siteops.orchestrator import Orchestrator

        kind = {
            "composition": CompositionError, "parameters": ParameterSelectionError,
            "subscriptions": MultipleSubscriptionSitesError, "settings": ExecutionSettingError,
        }[error]
        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(complete_workspace, manifest, command="deploy")
        failure = kind("private-site and private-other share private-subscription")

        with (
            patch.object(orchestrator, "build_plan", **(
                {"side_effect": failure} if stage == "build_plan" else {"return_value": _prepared_plan()}
            )),
            patch.object(orchestrator, "check_execution", side_effect=failure),
            patch.object(orchestrator, "execute_plan") as execute,
        ):
            exit_code = cmd_deploy(args, orchestrator)

        captured = capsys.readouterr()
        document = json.loads(captured.out)
        assert exit_code == document["exitCode"] == 1
        assert (document["kind"], document["status"]) == ("DeploymentRun", "invalid")
        assert document["diagnostics"][0] == published(code, source_code=source)
        assert document["summary"]["operations"]["total"] == 0
        assert "private-" not in captured.out
        execute.assert_not_called()

    @pytest.mark.parametrize("error", ["subscriptions", "settings", "composition", "artifact"])
    def test_an_error_raised_by_execution_fabricates_no_preparation_result(
        self, complete_workspace, capsys, error,
    ):
        from siteops.artifacts import ArtifactError
        from siteops.composition import CompositionError
        from siteops.executor import ExecutionSettingError
        from siteops.models import MultipleSubscriptionSitesError
        from siteops.orchestrator import Orchestrator

        kind = {
            "composition": CompositionError, "subscriptions": MultipleSubscriptionSitesError,
            "settings": ExecutionSettingError, "artifact": ArtifactError,
        }[error]
        orchestrator = Orchestrator(complete_workspace)
        args = self._args(complete_workspace, complete_workspace / "manifests" / "test-manifest.yaml", command="deploy")

        with (
            patch.object(orchestrator, "build_plan", return_value=_prepared_plan()),
            patch.object(orchestrator, "execute_plan", side_effect=kind("raised after submission")),
            pytest.raises(kind),
        ):
            cmd_deploy(args, orchestrator)

        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize("projection", ["publishable", "local-private"])
    @pytest.mark.parametrize(("command", "kind"), [
        ("validate", "ValidationResult"), ("plan", "DeploymentPlan"), ("deploy", "DeploymentRun"),
    ])
    def test_a_failure_before_content_admission_publishes_its_registered_remedy(
        self, tmp_path, monkeypatch, capsys, command, kind, projection,
    ):
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
        project = tmp_path / "project"
        project.mkdir()
        options = ["--yes"] if command == "deploy" else []

        exit_code, out, err = self._main(
            ["--project", str(project), command, "aio-install", *options,
             "--output", "json", "--projection", projection],
            monkeypatch, capsys,
        )

        document = json.loads(out)
        assert exit_code == document.get("exitCode", 1) == 1
        assert (document["kind"], document["status"]) == (kind, "invalid")
        (diagnostic,) = document["diagnostics"]
        entry = public_entry(REGISTRY["project.pin-missing"].member, None)
        assert diagnostic["code"] == "project.pin-missing"
        assert (diagnostic["summary"], diagnostic["guidance"]) == (entry.summary, entry.guidance)
        assert "siteops project pin" in diagnostic["guidance"]
        assert "Workspace pin not found" in err
        assert str(project) not in out
        if projection == "publishable":
            renderer = _result_renderer()
            for platform, prefix in (("ado", "##vso[task.logissue type=error]"), ("github", "::error::")):
                logs, summary, valid = renderer.render(document, kind, exit_code, platform)
                assert valid
                assert [line for line in logs if line.startswith(f"{prefix}project.pin-missing: ")]
                assert any("siteops project pin" in line for line in summary)

    def test_a_source_failure_without_its_own_code_publishes_the_source_remedy(
        self, tmp_path, monkeypatch, capsys,
    ):
        from siteops.cache_filesystem import CacheError

        def refuse(**_options):
            raise CacheError("The cache entry identity is invalid.", code="cache.identity")

        monkeypatch.setattr("siteops.cli.open_command_context", refuse)
        exit_code, out, _ = self._main(
            ["-w", str(tmp_path), "plan", "aio-install", "--output", "json", "--projection", "publishable"],
            monkeypatch, capsys,
        )

        document = json.loads(out)
        assert exit_code == 1
        assert document["diagnostics"] == [published("source.unavailable")]

    @pytest.mark.parametrize("command", ["validate", "plan", "deploy"])
    @pytest.mark.parametrize("options", [
        ["--offline-content"],
        ["--approved-source", "official"],
    ], ids=["offline-content", "approved-source"])
    def test_an_option_refusal_writes_no_result_document(
        self, complete_workspace, monkeypatch, capsys, command, options,
    ):
        globals_, after = (options, []) if options[0] == "--approved-source" else ([], options)
        exit_code, out, err = self._main(
            ["-w", str(complete_workspace), *globals_, command, "test-manifest", *after,
             *(["--yes"] if command == "deploy" else []), "--output", "json", "--projection", "publishable"],
            monkeypatch, capsys,
        )

        assert (exit_code, out) == (1, "")
        assert "apply only to a workspace pin" in err or "applies only to a workspace pin" in err

    _KINDS = {"validate": "ValidationResult", "plan": "DeploymentPlan", "deploy": "DeploymentRun"}

    def _json(self, workspace, command, monkeypatch, capsys, *options):
        return self._main(
            ["-w", str(workspace), command, "test-manifest", *options, *(["--yes"] if command == "deploy" else []),
             "--output", "json", "--projection", "publishable"],
            monkeypatch, capsys,
        )

    @pytest.mark.parametrize("command", ["validate", "plan", "deploy"])
    @pytest.mark.parametrize("stage", ["lookup", "context"])
    def test_a_content_source_failure_publishes_the_source_remedy_in_every_command(
        self, complete_workspace, monkeypatch, capsys, command, stage,
    ):
        from siteops.github_source import _classify_status

        # The error GitHub's read timeout actually becomes.
        timeout = _classify_status(504)
        target = "siteops.cli.resolve_manifest_path" if stage == "lookup" else "siteops.cli.open_command_context"
        monkeypatch.setattr(target, lambda *args, **kwargs: (_ for _ in ()).throw(timeout))

        exit_code, out, err = self._json(complete_workspace, command, monkeypatch, capsys)

        document = json.loads(out)
        assert exit_code == document.get("exitCode", 1) == 1
        assert (document["kind"], document["status"]) == (self._KINDS[command], "invalid")
        entry = public_entry(REGISTRY["source.unavailable"].member, None)
        assert [(item["code"], item["summary"]) for item in document["diagnostics"]] == [
            ("source.unavailable", entry.summary),
        ]
        assert "GitHub did not respond within the read timeout." in err or stage == "lookup"

    @pytest.mark.parametrize("command", ["validate", "plan", "deploy"])
    @pytest.mark.parametrize("cause", [
        "unregistered-inspection-code", "plain-value-error-in-lookup", "plain-value-error-in-site-file",
        "artifact-outside-the-source-families",
    ])
    def test_a_cause_without_a_registered_diagnostic_writes_no_document_in_any_command(
        self, complete_workspace, tmp_path, monkeypatch, capsys, command, cause,
    ):
        from siteops.artifacts import ArtifactError
        from siteops.browse import BrowseError

        options = []
        if cause == "plain-value-error-in-site-file":
            site_file = tmp_path / "site.yaml"
            site_file.write_text("kind: Site\n", encoding="utf-8")
            options = ["--site-file", str(site_file)]
            target, error = "siteops.cli.load_direct_site", ValueError("synthetic Site loader defect")
        elif cause == "plain-value-error-in-lookup":
            target, error = "siteops.cli.resolve_manifest_path", ValueError("synthetic lookup defect")
        elif cause == "unregistered-inspection-code":
            target, error = "siteops.cli.resolve_manifest_path", BrowseError("inspect.novel", "A novel inspection failure.")
        else:
            target = "siteops.cli.open_command_context"
            error = ArtifactError("A novel artifact failure.", code="widget.broken")
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
        monkeypatch.setattr(target, lambda *args, **kwargs: (_ for _ in ()).throw(error))

        exit_code, out, err = self._json(complete_workspace, command, monkeypatch, capsys, *options)

        assert (exit_code, out) == (1, "")
        assert str(error) in err

    def test_a_plain_error_while_validate_loads_the_manifest_writes_no_document(
        self, complete_workspace, monkeypatch, capsys,
    ):
        from siteops.orchestrator import Orchestrator

        def fail(*_args, **_kwargs):
            raise ValueError("synthetic manifest loader defect")

        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
        monkeypatch.setattr(Orchestrator, "load_manifest", fail)
        exit_code, out, err = self._json(complete_workspace, "validate", monkeypatch, capsys)

        assert (exit_code, out) == (1, "")
        assert "synthetic manifest loader defect" in err

    @pytest.mark.parametrize(("code", "published_code"), [("widget.broken", None), ("cache.identity", "source.unavailable")])
    def test_deploy_publishes_a_preparation_artifact_failure_only_with_a_source_diagnostic(
        self, complete_workspace, monkeypatch, capsys, code, published_code,
    ):
        from siteops.artifacts import ArtifactError
        from siteops.orchestrator import Orchestrator

        def fail(*_args, **_kwargs):
            raise ArtifactError("The content changed during preparation.", code=code)

        monkeypatch.setattr(Orchestrator, "build_plan", fail)
        exit_code, out, _ = self._json(complete_workspace, "deploy", monkeypatch, capsys)

        assert exit_code == 1
        if published_code is None:
            assert out == ""
        else:
            assert [item["code"] for item in json.loads(out)["diagnostics"]] == [published_code]

    def test_an_unclassified_error_before_execution_writes_no_result_document(
        self, complete_workspace, monkeypatch, capsys,
    ):
        from siteops.orchestrator import Orchestrator

        def fail(*_args, **_kwargs):
            raise ValueError("an unclassified preparation defect")

        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
        monkeypatch.setattr(Orchestrator, "build_plan", fail)
        exit_code, out, err = self._main(
            ["-w", str(complete_workspace), "plan", "test-manifest", "--output", "json"], monkeypatch, capsys,
        )

        assert (exit_code, out) == (1, "")
        assert "an unclassified preparation defect" in err

    def test_a_command_that_wrote_its_result_gets_no_second_document(
        self, complete_workspace, monkeypatch, capsys,
    ):
        from siteops import cli

        def write_then_fail(args, orchestrator):
            cli._write_validation_result(
                ValidationResult(), json_output=True, projection=cli.PlanProjection.PUBLISHABLE,
            )
            raise ValueError("cleanup failed after the result")

        monkeypatch.setattr(cli, "cmd_validate", write_then_fail)
        exit_code, out, err = self._main(
            ["-w", str(complete_workspace), "validate", "test-manifest", "--output", "json"],
            monkeypatch, capsys,
        )

        assert exit_code == 1
        assert json.loads(out)["status"] == "valid"
        assert "Error: cleanup failed after the result" in err

    def test_an_error_after_deployment_starts_fabricates_no_result(
        self, complete_workspace, monkeypatch, capsys,
    ):
        from siteops.orchestrator import Orchestrator

        def fail_during_execution(*_args, **_kwargs):
            raise ValueError("run state is inconsistent")

        monkeypatch.setattr(Orchestrator, "build_plan", lambda *_args, **_kwargs: _prepared_plan())
        monkeypatch.setattr(Orchestrator, "execute_plan", fail_during_execution)

        exit_code, out, err = self._main(
            ["-w", str(complete_workspace), "deploy", "test-manifest", "--yes", "--output", "json"],
            monkeypatch, capsys,
        )

        assert exit_code == 1
        assert out == ""
        assert "Error: run state is inconsistent" in err


class TestCooperativeInterruption:
    """Ctrl-C asks a run to stop. It does not abandon it or cancel Azure work.

    No signal is delivered to the test process. Each case invokes the
    installed handler directly, which is the same callable the runtime would
    run, without racing pytest's own interpreter state.
    """

    def _args(self, workspace, manifest):
        return Namespace(
            manifest=manifest,
            workspace=workspace,
            selector=None,
            parallel=None,
            yes=True,
            verbose=False,
            output="plain",
            projection=None,
        )

    def _interrupted_run(self):
        operation = OperationResult(
            identity=OperationIdentity(target="site-a", step="deploy"),
            kind=OperationKind.DEPLOYMENT,
            status=OperationStatus.SUCCEEDED,
            elapsed=1.0,
        )
        site = SiteResult.from_operations(
            target="site-a",
            kind=TargetKind.RESOURCE_GROUP,
            operations=(operation,),
            elapsed=1.0,
        )
        return RunResult.from_sites((site,), elapsed=1.0, interrupted=True)

    def test_an_interrupt_sets_the_stop_event_and_keeps_the_final_result(
        self, complete_workspace, capsys
    ):
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(complete_workspace, manifest)
        previous = signal.getsignal(signal.SIGINT)
        observed = {}

        def interrupt_during_run(*_, **kwargs):
            stop_requested = kwargs["stop_requested"]
            observed["installed"] = signal.getsignal(signal.SIGINT)
            observed["set_before"] = stop_requested.is_set()
            observed["installed"](signal.SIGINT, None)
            observed["set_after"] = stop_requested.is_set()
            return self._interrupted_run()

        with (
            patch.object(orchestrator, "build_plan", return_value=_prepared_plan()),
            patch.object(orchestrator, "execute_plan", side_effect=interrupt_during_run),
        ):
            exit_code = cmd_deploy(args, orchestrator)

        captured = capsys.readouterr()
        assert observed["installed"] is not previous
        assert observed["set_before"] is False
        assert observed["set_after"] is True
        assert exit_code == 130
        assert signal.getsignal(signal.SIGINT) is previous
        assert "Stopping after the operations already in progress finish" in (
            captured.err
        )
        assert "waits for its own timeout" in captured.err
        assert "not cancelled" in captured.err
        assert "Deployment summary" in captured.out

    def test_a_repeated_interrupt_repeats_the_bounded_expectation(
        self, complete_workspace, capsys
    ):
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(complete_workspace, manifest)

        def interrupt_twice(*_, **kwargs):
            handler = signal.getsignal(signal.SIGINT)
            handler(signal.SIGINT, None)
            handler(signal.SIGINT, None)
            assert kwargs["stop_requested"].is_set()
            return self._interrupted_run()

        with (
            patch.object(orchestrator, "build_plan", return_value=_prepared_plan()),
            patch.object(orchestrator, "execute_plan", side_effect=interrupt_twice),
        ):
            exit_code = cmd_deploy(args, orchestrator)

        captured = capsys.readouterr()
        assert exit_code == 130
        assert captured.err.count("Stopping after the operations") == 2

    def test_the_handler_is_restored_when_a_run_raises(
        self, complete_workspace
    ):
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(complete_workspace, manifest)
        previous = signal.getsignal(signal.SIGINT)

        with (
            patch.object(orchestrator, "build_plan", return_value=_prepared_plan()),
            patch.object(orchestrator, "execute_plan", side_effect=RuntimeError("internal invariant")),
        ):
            with pytest.raises(RuntimeError):
                cmd_deploy(args, orchestrator)

        assert signal.getsignal(signal.SIGINT) is previous

    def test_no_handler_is_installed_off_the_main_thread(
        self, complete_workspace
    ):
        from siteops.orchestrator import Orchestrator

        orchestrator = Orchestrator(complete_workspace)
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        args = self._args(complete_workspace, manifest)
        previous = signal.getsignal(signal.SIGINT)
        observed = {}

        def record_disposition(*_, **kwargs):
            observed["installed"] = signal.getsignal(signal.SIGINT)
            observed["event"] = kwargs["stop_requested"]
            return self._interrupted_run()

        def run_off_main_thread():
            with (
                patch.object(orchestrator, "build_plan", return_value=_prepared_plan()),
                patch.object(orchestrator, "execute_plan", side_effect=record_disposition),
            ):
                observed["exit_code"] = cmd_deploy(args, orchestrator)

        worker = threading.Thread(target=run_off_main_thread)
        worker.start()
        worker.join()

        assert observed["installed"] is previous
        assert isinstance(observed["event"], threading.Event)
        assert observed["exit_code"] == 130
        assert signal.getsignal(signal.SIGINT) is previous


class _Started:
    def __init__(self):
        self.returncode, self.kills = None, 0

    def poll(self):
        return self.returncode


class _EndableTree:
    def kill(self, process):
        process.kills += 1
        process.returncode = -9
        return True

    @staticmethod
    def launcher_exited(process):
        return process.poll() is not None


_TERMINATION_SIGNALS = [name for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)]
# Another signal where the platform has one, so a second exit would show its own status.
_SECOND_TERMINATION = getattr(signal, _TERMINATION_SIGNALS[-1])


class TestTermination:
    """SIGTERM and SIGHUP end every Azure CLI tree, then Site Ops exits at once."""

    @pytest.fixture
    def trees(self, monkeypatch):
        registry = process_supervision._Trees()
        monkeypatch.setattr(process_supervision, "_TREES", registry)
        return registry

    @pytest.fixture
    def exits(self, monkeypatch):
        statuses = []
        monkeypatch.setattr(cli_module.os, "_exit", statuses.append)
        return statuses

    @pytest.fixture(autouse=True)
    def silenced(self, monkeypatch):
        # The real one would point this test process's own output at the null device.
        events = []
        monkeypatch.setattr(cli_module, "_silence_output", lambda: events.append("silenced"))
        # Each test is a run of its own, which a termination in another test has not ended.
        monkeypatch.setattr(cli_module, "_TERMINATING", _thread.allocate_lock())
        return events

    @pytest.fixture(autouse=True)
    def interrupts(self):
        # A termination on this thread ignores Ctrl+C, which the rest of the session needs back.
        previous = signal.getsignal(signal.SIGINT)
        yield previous
        if previous is not None and threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, previous)

    @pytest.fixture
    def handler(self):
        # As `main` installs it before any call starts.
        restore = cli_module._install_termination_handler()
        yield
        restore()

    def test_main_handles_termination_only_while_it_runs_and_keeps_sigint(self, monkeypatch):
        signals = [getattr(signal, name) for name in _TERMINATION_SIGNALS]
        previous = {signum: signal.getsignal(signum) for signum in [*signals, signal.SIGINT]}
        observed = {}

        def record():
            observed.update({signum: signal.getsignal(signum) for signum in [*signals, signal.SIGINT]})

        monkeypatch.setattr(cli_module, "_main", record)
        main()

        assert all(observed[signum] is cli_module._terminate for signum in signals)
        assert observed[signal.SIGINT] is previous[signal.SIGINT]
        assert {signum: signal.getsignal(signum) for signum in previous} == previous

    def test_no_termination_handler_is_installed_off_the_main_thread(self):
        previous = signal.getsignal(signal.SIGTERM)
        observed = {}

        def install():
            restore = cli_module._install_termination_handler()
            observed["installed"] = signal.getsignal(signal.SIGTERM)
            restore()

        worker = threading.Thread(target=install)
        worker.start()
        worker.join()
        assert observed["installed"] is previous

    @pytest.mark.parametrize("name", _TERMINATION_SIGNALS)
    def test_termination_ends_every_running_tree_then_exits_with_the_signal_status(
        self, name, trees, exits, capfd,
    ):
        signum = getattr(signal, name)
        here, there = _Started(), _Started()
        trees.admit(here_tree := _EndableTree())
        trees.enter(here_tree, here)

        def start_on_a_site_thread():
            trees.admit(there_tree := _EndableTree())
            trees.enter(there_tree, there)

        site = threading.Thread(target=start_on_a_site_thread)
        site.start()
        site.join()

        cli_module._terminate(signum, None)

        assert (here.kills, there.kills) == (1, 1)
        assert exits == [128 + signum]
        assert capfd.readouterr() == ("", "")
        with pytest.raises(process_supervision.ProcessSupervisionError):
            process_supervision.process_tree()

    def test_termination_exits_when_it_cannot_confirm_every_end(self, trees, exits, capfd, monkeypatch):
        monkeypatch.setattr(cli_module, "_TERMINATION_WAIT_SECONDS", 0.2)
        stuck = _Started()
        trees.admit(tree := SimpleNamespace(kill=lambda process: False))
        trees.enter(tree, stuck)

        cli_module._terminate(signal.SIGTERM, None)

        assert exits == [128 + signal.SIGTERM]
        assert capfd.readouterr() == ("", "")

    def test_termination_during_a_start_ends_that_tree_and_holds_the_thread(self, trees, exits, handler):
        launcher = _Started()
        tree = _EndableTree()
        reached = []

        def start():
            trees.admit(tree)
            # The signal arrives while this thread starts the call.
            cli_module._terminate(signal.SIGTERM, None)
            reached.append(("handler returned", list(exits), trees.stopping))
            trees.enter(tree, launcher)
            reached.append("back in the caller")

        starting = threading.Thread(target=start, daemon=True)
        starting.start()
        try:
            waited = time.monotonic() + 10
            while not exits and time.monotonic() < waited:
                time.sleep(0.01)
            assert (exits, launcher.kills) == ([128 + signal.SIGTERM], 1)
            # The start finished, but its thread never returned to code that could write a result.
            assert reached == [("handler returned", [], True)]
        finally:
            trees._released.set()
            starting.join(10)

    def test_site_ops_runs_no_command_when_no_thread_can_start_at_entry(self, monkeypatch, capsys):
        signals = [getattr(signal, name) for name in _TERMINATION_SIGNALS]
        previous = {signum: signal.getsignal(signum) for signum in signals}
        ran = []

        class NoThreads(threading.Thread):
            def start(self):
                raise RuntimeError("can't start new thread")

        # No thread can start from before Site Ops installs its termination handler.
        monkeypatch.setattr(cli_module, "threading", SimpleNamespace(**{**vars(threading), "Thread": NoThreads}))
        monkeypatch.setattr(cli_module, "_main", lambda: ran.append("command"))
        with pytest.raises(SystemExit) as exited:
            main()

        assert exited.value.code == 1 and ran == []
        assert "could not start the thread that ends its Azure CLI calls" in capsys.readouterr().err
        assert {signum: signal.getsignal(signum) for signum in signals} == previous
        assert cli_module._TERMINATION_WORKER is None

    def test_a_termination_during_a_start_ends_it_when_no_thread_can_start_at_the_signal(
        self, trees, exits, handler, monkeypatch,
    ):
        launcher = _Started()
        tree = _EndableTree()
        ended = []
        monkeypatch.setattr(cli_module.os, "_exit", lambda status: ended.append((status, launcher.kills)))
        # Long enough that an exit before the start finishes is not a matter of timing.
        monkeypatch.setattr(cli_module, "_TERMINATION_WAIT_SECONDS", 10)

        class NoThreads(threading.Thread):
            def start(self):
                raise RuntimeError("can't start new thread")

        def start():
            trees.admit(tree)
            # From here on, no thread can start.
            monkeypatch.setattr(cli_module, "threading", SimpleNamespace(**{**vars(threading), "Thread": NoThreads}))
            monkeypatch.setattr(cli_module, "_thread", SimpleNamespace(allocate_lock=_thread.allocate_lock))
            cli_module._terminate(signal.SIGTERM, None)
            trees.enter(tree, launcher)

        starting = threading.Thread(target=start, daemon=True)
        starting.start()
        try:
            waited = time.monotonic() + 20
            while not ended and time.monotonic() < waited:
                time.sleep(0.01)
            # Site Ops exits only after the start it interrupted is ended.
            assert ended == [(128 + signal.SIGTERM, 1)]
        finally:
            trees._released.set()
            starting.join(20)

    def test_a_termination_during_a_start_writes_no_result(self, tmp_path):
        # The output is silenced, so a result the thread wrote would leave this file instead.
        result = tmp_path / "result"
        site_ops = r"""
import signal, sys, time
from siteops import cli, process_supervision

cli._install_termination_handler()
stop_every_tree = process_supervision.stop_every_tree


def slow_stop(wait):
    ended = stop_every_tree(wait)
    # A slow end: the exit comes well after the call ends.
    time.sleep(0.5)
    return ended


process_supervision.stop_every_tree = slow_stop
start = process_supervision.subprocess.Popen


def interrupted_start(*args, **kwargs):
    signal.raise_signal(signal.SIGTERM)
    return start(*args, **kwargs)


process_supervision.subprocess.Popen = interrupted_start
try:
    process_supervision.run(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        timeout=30, env=None, stdout_limit=1024, stderr_limit=1024, tool="Azure CLI",
    )
except Exception as error:
    print("result:", type(error).__name__, flush=True)
with open(sys.argv[1], "w") as stream:
    stream.write("written")
"""
        completed = subprocess.run(
            [sys.executable, "-c", site_ops, str(result)], stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
        )
        assert (completed.stdout, completed.stderr) == (b"", b"")
        assert completed.returncode == 128 + signal.SIGTERM
        assert not result.exists()

    def test_a_termination_writes_nothing_while_the_calls_it_ended_report(self):
        site_ops = r"""
import logging, signal, sys
from siteops import cli, process_supervision

# As the engine reports a failed step, through a handler made before the signal.
report = logging.getLogger("site")
report.addHandler(logging.StreamHandler())
cli._install_termination_handler()


def stop_every_tree(wait):
    # What Site threads whose calls just ended write while the launchers exit.
    sys.stderr.write("Site Ops is stopping, so it ended Azure CLI.\n")
    sys.stderr.flush()
    report.error("Step failed.")
    print("result", flush=True)
    return True


process_supervision.stop_every_tree = stop_every_tree
signal.raise_signal(signal.SIGTERM)
"""
        completed = subprocess.run(
            [sys.executable, "-c", site_ops], stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
        )
        assert (completed.returncode, completed.stdout, completed.stderr) == (128 + signal.SIGTERM, b"", b"")

    @pytest.mark.parametrize("closed", [1, 2], ids=["stdout-closed", "stderr-closed"])
    def test_silencing_keeps_both_streams_open_when_one_started_closed(self, tmp_path, closed):
        result = tmp_path / "result"
        site_ops = r"""
import os, stat, sys
from siteops import cli

os.close(int(sys.argv[2]))
cli._silence_output()


def on_null(descriptor):
    try:
        info = os.fstat(descriptor)
    except OSError:
        return "closed"
    if os.name == "nt":
        return "null" if stat.S_ISCHR(info.st_mode) else "other"
    return "null" if os.path.samestat(info, os.stat(os.devnull)) else "other"


# Measured before opening the file, which could otherwise take a closed number.
state = f"{on_null(1)} {on_null(2)}"
with open(sys.argv[1], "w") as stream:
    stream.write(state)
"""
        subprocess.run(
            [sys.executable, "-c", site_ops, str(result), str(closed)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
        )
        assert result.read_text() == "null null"

    @pytest.mark.parametrize("starting", [False, True], ids=["main-thread", "worker"])
    def test_termination_silences_the_output_before_it_stops_anything(
        self, trees, exits, silenced, monkeypatch, starting,
    ):
        def stopping():
            silenced.append("stopping")
            return starting

        ignore = cli_module._ignore_interrupts

        def ignore_interrupts():
            silenced.append("ignored")
            return ignore()

        monkeypatch.setattr(cli_module, "_ignore_interrupts", ignore_interrupts)
        monkeypatch.setattr(process_supervision, "stop_after_start_on_this_thread", stopping)
        monkeypatch.setattr(process_supervision, "stop_every_tree", lambda wait: silenced.append("stopped"))
        monkeypatch.setattr(
            cli_module, "_TERMINATION_WORKER", SimpleNamespace(end=lambda signum: silenced.append("worker")),
        )
        cli_module._terminate(signal.SIGTERM, None)
        # Ctrl+C is ignored first, so it cannot cut short what follows. Once Site Ops is
        # stopping, other threads fail their calls and would report them.
        assert silenced == ["ignored", "silenced", "stopping", "worker" if starting else "stopped"]
        assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN

    @pytest.mark.parametrize("starting", [False, True], ids=["running", "starting"])
    def test_termination_exits_while_the_interrupted_thread_starts_a_thread(
        self, trees, exits, handler, starting,
    ):
        launcher, tree = _Started(), _EndableTree()
        returned = threading.Event()

        def terminate():
            try:
                if starting:
                    # The signal interrupts this thread while it starts a call, so the worker ends Site Ops.
                    trees.admit(tree)
                cli_module._terminate(signal.SIGTERM, None)
                if starting:
                    trees.enter(tree, launcher)
            finally:
                returned.set()

        # The signal interrupted a thread inside `threading.Thread.start`, which holds this lock.
        try:
            with threading._active_limbo_lock:
                _thread.start_new_thread(terminate, ())
                waited = time.monotonic() + 5
                while not exits and time.monotonic() < waited:
                    time.sleep(0.01)
                ended = list(exits)
        finally:
            trees._released.set()
            returned.wait(10)
        assert ended == [128 + signal.SIGTERM]
        assert launcher.kills == (1 if starting else 0)

    def test_a_second_termination_while_the_first_stops_changes_nothing(self, trees, exits, monkeypatch):
        events = []

        def stop_every_tree(wait):
            events.append("stopping")
            # A second signal while the first one waits for the launchers to exit.
            cli_module._terminate(_SECOND_TERMINATION, None)
            events.append("second returned")
            return True

        monkeypatch.setattr(process_supervision, "stop_every_tree", stop_every_tree)
        monkeypatch.setattr(cli_module.os, "_exit", lambda status: events.append(status))
        cli_module._terminate(signal.SIGTERM, None)
        # One wait, and the first signal's status.
        assert events == ["stopping", "second returned", 128 + signal.SIGTERM]

    @pytest.mark.parametrize("cut_short", ["by-ctrl-c-before-the-ignore", "after-the-ignore"])
    def test_a_termination_cut_short_before_its_exit_leaves_the_next_one_free(
        self, trees, exits, monkeypatch, interrupts, cut_short,
    ):
        ignore, attempts = cli_module._ignore_interrupts, []

        def ignore_once():
            attempts.append("ignore")
            if cut_short == "by-ctrl-c-before-the-ignore" and attempts.count("ignore") == 1:
                # `signal.signal` first runs a Ctrl+C that came just before, and Python's own handler raises.
                raise KeyboardInterrupt
            return ignore()

        def silence_once():
            attempts.append("silence")
            if cut_short == "after-the-ignore" and attempts.count("silence") == 1:
                raise RuntimeError

        monkeypatch.setattr(cli_module, "_ignore_interrupts", ignore_once)
        monkeypatch.setattr(cli_module, "_silence_output", silence_once)
        with pytest.raises(KeyboardInterrupt if cut_short == "by-ctrl-c-before-the-ignore" else RuntimeError):
            cli_module._terminate(signal.SIGTERM, None)
        assert exits == []
        # Ctrl+C acts as it did before the termination began.
        assert signal.getsignal(signal.SIGINT) is interrupts
        # The latch is free, so a later termination still ends Site Ops.
        cli_module._terminate(signal.SIGTERM, None)
        assert exits == [128 + signal.SIGTERM]
        assert attempts == (
            ["ignore", "ignore", "silence"] if cut_short == "by-ctrl-c-before-the-ignore"
            else ["ignore", "silence", "ignore", "silence"]
        )

    @pytest.mark.parametrize(
        ("handler", "moment"),
        [
            ("python", "latch"), ("python", "before-the-stop"), ("python", "stop"), ("python", "pending"),
            ("execution", "latch"),
        ],
    )
    def test_ctrl_c_during_a_termination_changes_nothing(self, tmp_path, handler, moment):
        record = tmp_path / "record"
        site_ops = r"""
import ctypes, signal, sys, threading
from siteops import cli, process_supervision

record, handler, moment = sys.argv[1:4]
if handler == "python":
    # Raises `KeyboardInterrupt` wherever Python runs it.
    signal.signal(signal.SIGINT, signal.default_int_handler)
else:
    cli._install_stop_handler(threading.Event())
cli._install_termination_handler()
get_handler = ctypes.pythonapi.PyOS_getsig
get_handler.argtypes = [ctypes.c_int]
get_handler.restype = ctypes.PYFUNCTYPE(None, ctypes.c_int)
# The handler a Ctrl+C reaches first, which only marks it for Python to run at its next check.
reach_python = get_handler(signal.SIGINT)


def ctrl_c(at):
    if at == moment:
        signal.raise_signal(signal.SIGINT)
    elif moment == "pending" and at == "before-the-stop":
        # A Ctrl+C that reached Python as the termination ignored SIGINT, before Python ran it.
        reach_python(signal.SIGINT)


class Latch:
    # The termination's latch, with a Ctrl+C right after the handler takes it.
    def __init__(self, lock):
        self._lock = lock

    def acquire(self, blocking=True):
        taken = self._lock.acquire(blocking)
        ctrl_c("latch")
        return taken

    def release(self):
        self._lock.release()


cli._TERMINATING = Latch(cli._TERMINATING)
starting = process_supervision.stop_after_start_on_this_thread


def stop_after_start_on_this_thread():
    ctrl_c("before-the-stop")
    return starting()


def stop_every_tree(wait):
    ctrl_c("stop")
    with open(record, "w") as stream:
        stream.write("stopped")
    return True


process_supervision.stop_after_start_on_this_thread = stop_after_start_on_this_thread
process_supervision.stop_every_tree = stop_every_tree
signal.raise_signal(signal.SIGTERM)
"""
        completed = subprocess.run(
            [sys.executable, "-c", site_ops, str(record), handler, moment],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
        )
        assert (completed.returncode, completed.stdout, completed.stderr) == (128 + signal.SIGTERM, b"", b"")
        assert record.read_text() == "stopped"

    def test_a_second_termination_on_a_held_thread_runs_no_second_exit(self, trees, exits, handler, monkeypatch):
        launcher, tree = _Started(), _EndableTree()
        returned, holding, second_returned = threading.Event(), threading.Event(), threading.Event()
        second = []

        class Held(threading.Event):
            def wait(self, timeout=None):
                holding.set()
                # A second signal wakes the thread a first one holds after its interrupted start.
                cli_module._terminate(_SECOND_TERMINATION, None)
                second.append(list(exits))
                second_returned.set()
                return super().wait(timeout)

        trees._released = Held()

        def start():
            try:
                trees.admit(tree)
                cli_module._terminate(signal.SIGTERM, None)
                trees.enter(tree, launcher)
            finally:
                returned.set()

        starting = threading.Thread(target=start, daemon=True)
        starting.start()
        try:
            assert holding.wait(10), "the start never reached the hold"
            # The second handler returned on the held thread instead of running an exit.
            assert second_returned.wait(10) and len(second) == 1
            waited = time.monotonic() + 10
            while not exits and time.monotonic() < waited:
                time.sleep(0.01)
            time.sleep(0.2)
            # Only the worker ended Site Ops, once, with the first signal's status.
            assert exits == [128 + signal.SIGTERM] and launcher.kills == 1
        finally:
            trees._released.set()
            returned.wait(10)

    @pytest.mark.parametrize("name", _TERMINATION_SIGNALS)
    def test_a_termination_signal_the_caller_ignores_stays_ignored(self, name):
        signum = getattr(signal, name)
        previous = signal.signal(signum, signal.SIG_IGN)
        try:
            restore = cli_module._install_termination_handler()
            try:
                assert signal.getsignal(signum) is signal.SIG_IGN
            finally:
                restore()
            assert signal.getsignal(signum) is signal.SIG_IGN
        finally:
            signal.signal(signum, previous)

    def test_a_termination_signal_with_a_handler_installed_outside_python_keeps_it(self, monkeypatch):
        changed = []

        def change(signum, handler):
            if handler is None:
                raise TypeError("signal handler must be signal.SIG_IGN, signal.SIG_DFL, or a callable object")
            changed.append(signum)
            # What `signal.signal` returns for a handler installed outside Python.
            return None

        # `signal.getsignal` reads such a handler, such as an embedding program's, as None.
        outside = SimpleNamespace(**{**vars(signal), "getsignal": lambda signum: None, "signal": change})
        monkeypatch.setattr(cli_module, "signal", outside)
        restore = cli_module._install_termination_handler()
        restore()
        assert changed == []
        assert cli_module._TERMINATION_WORKER is None

    @staticmethod
    def _termination_workers():
        return {thread for thread in threading.enumerate() if thread.name == "siteops-termination"}

    def _assert_nothing_left(self, before, previous):
        assert {signum: signal.getsignal(signum) for signum in previous} == previous
        assert cli_module._TERMINATION_WORKER is None
        # Only workers started since `before`: one that an earlier test restored can still be ending.
        for worker in self._termination_workers() - before:
            worker.join(10)
        assert not self._termination_workers() - before

    def test_restoring_the_termination_handlers_puts_each_back_when_ctrl_c_interrupts_it(self, monkeypatch):
        before = self._termination_workers()
        previous = {getattr(signal, name): signal.getsignal(getattr(signal, name)) for name in _TERMINATION_SIGNALS}
        restore = cli_module._install_termination_handler()
        try:
            assert len(self._termination_workers() - before) == 1
            pending = [KeyboardInterrupt()]

            def arrived(signum, handler):
                # `signal.signal` first runs a Ctrl+C that has arrived, and Python's own handler
                # raises before the change.
                if pending:
                    raise pending.pop()
                return signal.signal(signum, handler)

            monkeypatch.setattr(cli_module, "signal", SimpleNamespace(**{**vars(signal), "signal": arrived}))
            with pytest.raises(KeyboardInterrupt):
                restore()
            self._assert_nothing_left(before, previous)
        finally:
            for signum, disposition in previous.items():
                signal.signal(signum, disposition)

    def test_a_ctrl_c_while_the_termination_handlers_go_in_leaves_nothing_installed(self, monkeypatch):
        before = self._termination_workers()
        previous = {getattr(signal, name): signal.getsignal(getattr(signal, name)) for name in _TERMINATION_SIGNALS}
        last = getattr(signal, _TERMINATION_SIGNALS[-1])
        pending = [KeyboardInterrupt()]

        def arrived(signum, handler):
            # It arrives as the last handler goes in, after any other one is set.
            if signum == last and handler is cli_module._terminate and pending:
                raise pending.pop()
            return signal.signal(signum, handler)

        monkeypatch.setattr(cli_module, "signal", SimpleNamespace(**{**vars(signal), "signal": arrived}))
        try:
            with pytest.raises(KeyboardInterrupt):
                cli_module._install_termination_handler()
            self._assert_nothing_left(before, previous)
        finally:
            for signum, disposition in previous.items():
                signal.signal(signum, disposition)


class TestDocumentedInterruptBounds:
    """The published wait bounds are the ones the executor actually enforces.

    An interrupt cannot stop a call already running in a child process, so the
    documented bounds are the honest part of that promise. They are copied
    prose, which is what goes stale first.
    """

    def test_run_output_names_the_current_call_timeouts(self):
        from siteops.executor import (
            DEFAULT_DEPLOYMENT_SUBMIT_TIMEOUT_SECONDS,
            DEFAULT_KUBECTL_TIMEOUT_SECONDS,
            DEFAULT_WAIT_POLL_AZ_TIMEOUT_SECONDS,
        )

        document = " ".join(
            (
                Path(__file__).parent.parent / "docs" / "run-output.md"
            ).read_text(encoding="utf-8").split()
        )

        assert (
            f"{DEFAULT_WAIT_POLL_AZ_TIMEOUT_SECONDS} seconds for one "
            "deployment state read"
        ) in document
        assert (
            f"{DEFAULT_DEPLOYMENT_SUBMIT_TIMEOUT_SECONDS // 60} minutes for a "
            "deployment submission"
        ) in document
        assert (
            f"{DEFAULT_KUBECTL_TIMEOUT_SECONDS // 60} minutes for a kubectl "
            "operation"
        ) in document

@pytest.mark.parametrize(("options", "expected"), [
    (["--approved-source", "official"],
     "Error: --approved-source, --trust-policy and --trusted-root apply only to a workspace pin "
     "or --source content, not to a local workspace.\n"),
    (["--trust-policy", "policy.json", "--trusted-root", "root.jsonl"],
     "Error: --approved-source, --trust-policy and --trusted-root apply only to a workspace pin "
     "or --source content, not to a local workspace.\n"),
])
def test_trust_options_with_local_content_name_where_they_apply(
    complete_workspace, monkeypatch, capsys, options, expected,
):
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
    with patch.object(sys, "argv", [
        "siteops", "-w", str(complete_workspace), *options, "validate", "test-manifest",
    ]):
        with pytest.raises(SystemExit) as stopped:
            main()
    assert stopped.value.code == 1
    assert capsys.readouterr().err == expected


@pytest.mark.parametrize(("global_options", "options", "expected"), [
    ([], ["--offline-content"], "Error: --offline-content applies only to a workspace pin, not to a local workspace.\n"),
    (["--approved-source", "official"], [],
     "Error: --approved-source, --trust-policy and --trusted-root apply only to a workspace pin "
     "or --source content, not to a local workspace.\n"),
    (["--trust-policy", "policy.json", "--trusted-root", "root.jsonl"], [],
     "Error: --approved-source, --trust-policy and --trusted-root apply only to a workspace pin "
     "or --source content, not to a local workspace.\n"),
], ids=["offline-content", "approved-source", "trust-files"])
def test_browse_refuses_package_options_for_local_content_on_stderr(
    complete_workspace, monkeypatch, capsys, global_options, options, expected,
):
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
    with patch.object(sys, "argv", ["siteops", "-w", str(complete_workspace), *global_options, "browse", *options]):
        with pytest.raises(SystemExit) as stopped:
            main()
    output = capsys.readouterr()
    assert (stopped.value.code, output.out, output.err) == (1, "", expected)


def test_offline_content_with_local_content_names_where_it_applies(complete_workspace, monkeypatch, capsys):
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
    with patch.object(sys, "argv", [
        "siteops", "-w", str(complete_workspace), "validate", "test-manifest", "--offline-content",
    ]):
        with pytest.raises(SystemExit) as stopped:
            main()
    assert stopped.value.code == 1
    assert capsys.readouterr().err == (
        "Error: --offline-content applies only to a workspace pin, not to a local workspace.\n"
    )


def test_validate_reports_the_same_malformed_set_member_under_any_string_hash_seed(tmp_workspace):
    """String set order follows a per-process hash seed, so the first reported member must not."""
    names = ("alpha", "bravo", "charlie", "delta", "echo", "foxtrot")
    members = ", ".join(
        [f"'{{{{ site.properties.{name}[x] }}}}'" for name in reversed(names)] + [_UNPRINTABLE_INTEGER, "7"]
    )
    (tmp_workspace / "parameters" / "data.yaml").write_text(f"tier: base\nmixed: !!set {{{members}}}\n", encoding="utf-8")
    _write_arm_template(tmp_workspace / "templates" / "wave.json", [], tier="standard")
    manifest = _write_manifest(
        tmp_workspace, "library", parameters=["parameters/data.yaml"],
        steps=[{"name": "deploy", "template": "templates/wave.json"}],
    )
    reported = []
    for seed in ("0", "1", "2", "3"):
        completed = subprocess.run(
            [sys.executable, "-m", "siteops", "-w", str(tmp_workspace), "validate", str(manifest)],
            env={
                **os.environ, "PYTHONHASHSEED": seed, "SITEOPS_REDACT_OUTPUT": "0",
                "SITEOPS_CACHE_DIR": str(tmp_workspace.parent / "cache"),
                "SITEOPS_TEMP_DIR": str(tmp_workspace.parent / "runtime"),
            },
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        )
        found = re.search(r"site\.properties\.(\w+)\[x\] is not a valid property path", " ".join(completed.stderr.split()))
        reported.append((completed.returncode, found.group(1) if found else completed.stderr[-300:]))
    assert reported == [(1, "alpha")] * 4
