"""Tests for core orchestrator functionality.

Covers:
- Site loading and caching
- Site overlay merging (sites/, sites.local/)
- Site resolution from manifests
- Deployment name generation
"""

import contextlib
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from siteops.models import DeploymentStep, Manifest, ParallelConfig, Site
from siteops.orchestrator import Orchestrator, _TargetExecution
from siteops.planning import PlanIntent
from siteops.results import (
    OperationResult,
    OperationStatus,
    SiteResult,
    SiteStatus,
)


def _arm_template():
    return {
        "$schema": (
            "https://schema.management.azure.com/schemas/2019-04-01/"
            "deploymentTemplate.json#"
        ),
        "contentVersion": "1.0.0.0",
        "parameters": {},
        "resources": [],
    }


class TestOrchestratorSiteLoading:
    """Tests for site loading functionality."""

    def test_load_site_basic(self, complete_workspace):
        orchestrator = Orchestrator(complete_workspace)
        site = orchestrator.load_site("test-site")

        assert site.name == "test-site"
        assert site.location == "eastus"
        assert site.labels["environment"] == "dev"

    def test_load_site_caching(self, complete_workspace):
        orchestrator = Orchestrator(complete_workspace)

        with patch.object(orchestrator, "_load_site_data", wraps=orchestrator._load_site_data) as load:
            site1 = orchestrator.load_site("test-site")
            site2 = orchestrator.load_site("test-site")

        # Read once, and each call gets a copy of its own.
        assert load.call_count == 1
        assert site1 == site2 and site1 is not site2

    @staticmethod
    def _write_plant(workspace):
        (workspace / "sites" / "plant.yaml").write_text(
            "apiVersion: siteops/v1\nkind: Site\nname: plant\n"
            'subscription: "00000000-0000-0000-0000-000000000000"\n'
            "resourceGroup: rg-plant\nlocation: eastus\nlabels:\n  environment: dev\n"
            "parameters:\n  widget:\n    mode: standard\n"
            "properties:\n  resourceSets:\n    devices: [one]\n",
            encoding="utf-8",
        )

    @staticmethod
    def _change(site):
        """Write to an attribute, a top level mapping, a nested mapping and a nested list of a Site."""
        site.location = "westus"
        site.labels["environment"] = "prod"
        site.parameters["widget"]["mode"] = "changed"
        site.properties["resourceSets"]["devices"].append("extra")

    def test_a_caller_that_changes_a_loaded_site_changes_no_later_load(self, tmp_workspace):
        self._write_plant(tmp_workspace)
        expected = Orchestrator(tmp_workspace).load_site("plant")
        orchestrator = Orchestrator(tmp_workspace)
        manifest = Manifest(name="test", description="", sites=["plant"], steps=[])
        # Each first call misses its cache and each second call hits it.
        for _ in range(2):
            self._change(orchestrator.load_site("plant"))
            sites = orchestrator.load_all_sites()
            self._change(sites[0])
            sites.clear()
            self._change(orchestrator.resolve_sites(manifest)[0])
            self._change(orchestrator.filter_sites({"name": ["plant"]})[0])
        assert orchestrator.load_site("plant") == expected
        assert orchestrator.load_all_sites() == [expected]
        assert orchestrator.resolve_sites(manifest) == [expected]
        assert orchestrator.filter_sites({"environment": ["dev"]}) == [expected]

    def test_load_site_not_found(self, tmp_workspace):
        orchestrator = Orchestrator(tmp_workspace)

        with pytest.raises(FileNotFoundError, match="not found"):
            orchestrator.load_site("nonexistent")

    def test_load_all_sites(self, multi_site_workspace):
        orchestrator = Orchestrator(multi_site_workspace)
        sites = orchestrator.load_all_sites()

        assert len(sites) == 3
        site_names = {s.name for s in sites}
        assert site_names == {"dev-eastus", "dev-westus", "prod-eastus"}

    def test_load_site_with_yml_extension(self, tmp_workspace):
        """Sites with .yml extension should load correctly."""
        (tmp_workspace / "sites" / "yml-site.yml").write_text(
            """
apiVersion: siteops/v1
kind: Site
name: yml-site
subscription: "00000000-0000-0000-0000-000000000000"
resourceGroup: rg-yml
location: eastus
"""
        )

        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("yml-site")

        assert site.name == "yml-site"
        assert site.location == "eastus"


class TestSiteOverlayMerging:
    """Tests for the two-tier site overlay system."""

    def test_sites_local_overrides_base(self, tmp_workspace):
        """Local overrides should take precedence over base."""
        base_site = {
            "name": "overlay-test",
            "subscription": "base-sub",
            "resourceGroup": "base-rg",
            "location": "eastus",
        }
        (tmp_workspace / "sites" / "overlay-test.yaml").write_text(yaml.dump(base_site))

        (tmp_workspace / "sites.local").mkdir()
        local_override = {
            "subscription": "local-sub",
            "resourceGroup": "local-rg",
        }
        (tmp_workspace / "sites.local" / "overlay-test.yaml").write_text(yaml.dump(local_override))

        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("overlay-test")

        # Local values should override base
        assert site.subscription == "local-sub"
        assert site.resource_group == "local-rg"
        # Base values should be preserved
        assert site.location == "eastus"

    def test_deep_merge_labels(self, tmp_workspace):
        """Labels should be deep merged across overlay layers."""
        base_site = {
            "name": "merge-test",
            "subscription": "sub",
            "location": "eastus",
            "labels": {"env": "base", "team": "platform"},
        }
        (tmp_workspace / "sites" / "merge-test.yaml").write_text(yaml.dump(base_site))

        (tmp_workspace / "sites.local").mkdir()
        local_override = {"labels": {"env": "local", "added": "new"}}
        (tmp_workspace / "sites.local" / "merge-test.yaml").write_text(yaml.dump(local_override))

        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("merge-test")

        # Labels should be deep merged
        assert site.labels["env"] == "local"  # Overridden
        assert site.labels["team"] == "platform"  # Preserved
        assert site.labels["added"] == "new"  # Added

    def test_deep_merge_properties(self, tmp_workspace):
        """Properties should be deep merged across overlay layers."""
        base_site = {
            "name": "props-merge-test",
            "subscription": "sub",
            "location": "eastus",
            "properties": {
                "mqtt": {"broker": "mqtt://base:1883", "qos": 1},
                "endpoints": [{"name": "base-endpoint", "host": "10.0.0.1"}],
                "baseOnly": "preserved",
            },
        }
        (tmp_workspace / "sites" / "props-merge-test.yaml").write_text(yaml.dump(base_site))

        (tmp_workspace / "sites.local").mkdir()
        local_override = {
            "properties": {
                "mqtt": {"broker": "mqtt://local:1883", "clientId": "local-client"},
                "localOnly": "added",
            },
        }
        (tmp_workspace / "sites.local" / "props-merge-test.yaml").write_text(yaml.dump(local_override))

        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("props-merge-test")

        # Properties should be deep merged
        assert site.properties["mqtt"]["broker"] == "mqtt://local:1883"  # Overridden
        assert site.properties["mqtt"]["qos"] == 1  # Preserved from base
        assert site.properties["mqtt"]["clientId"] == "local-client"  # Added
        assert site.properties["baseOnly"] == "preserved"  # Base only preserved
        assert site.properties["localOnly"] == "added"  # Local only added

    def test_subscription_level_site_overlay(self, tmp_workspace):
        """Overlay on subscription-level site preserves subscription-level status."""
        base_site = {
            "name": "sub-level-test",
            "subscription": "base-sub",
            # No resourceGroup - subscription-level site
            "location": "eastus",
            "labels": {"team": "infra"},
        }
        (tmp_workspace / "sites" / "sub-level-test.yaml").write_text(yaml.dump(base_site))

        (tmp_workspace / "sites.local").mkdir()
        local_override = {
            "subscription": "local-sub",
            "labels": {"environment": "dev"},
        }
        (tmp_workspace / "sites.local" / "sub-level-test.yaml").write_text(yaml.dump(local_override))

        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("sub-level-test")

        # Site should remain subscription-level
        assert site.is_subscription_level is True
        assert site.resource_group == ""
        # Overlay values should be applied
        assert site.subscription == "local-sub"
        assert site.labels["environment"] == "dev"
        assert site.labels["team"] == "infra"  # Preserved from base

    def test_overlay_adds_resource_group(self, tmp_workspace):
        """Overlay can convert subscription-level to RG-level by adding resourceGroup."""
        base_site = {
            "name": "upgrade-test",
            "subscription": "sub",
            # No resourceGroup - subscription-level site
            "location": "eastus",
        }
        (tmp_workspace / "sites" / "upgrade-test.yaml").write_text(yaml.dump(base_site))

        (tmp_workspace / "sites.local").mkdir()
        local_override = {"resourceGroup": "rg-from-overlay"}
        (tmp_workspace / "sites.local" / "upgrade-test.yaml").write_text(yaml.dump(local_override))

        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("upgrade-test")

        # Site should now be RG-level
        assert site.is_subscription_level is False
        assert site.resource_group == "rg-from-overlay"

    def test_properties_deep_merge_preserves_sibling_keys(self, tmp_workspace):
        """Overlay overriding one nested key should preserve sibling keys from base."""
        base_site = {
            "name": "sibling-test",
            "subscription": "sub",
            "location": "eastus",
            "properties": {
                "deployOptions": {"enableSecretSync": True, "includeSolution": False},
            },
        }
        (tmp_workspace / "sites" / "sibling-test.yaml").write_text(yaml.dump(base_site))

        (tmp_workspace / "sites.local").mkdir()
        local_override = {
            "properties": {"deployOptions": {"enableSecretSync": False}},
        }
        (tmp_workspace / "sites.local" / "sibling-test.yaml").write_text(yaml.dump(local_override))

        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("sibling-test")

        assert site.properties["deployOptions"]["enableSecretSync"] is False  # Overridden
        assert site.properties["deployOptions"]["includeSolution"] is False  # Preserved from base

    def test_properties_deep_merge_overlay_adds_new_nested_key(self, tmp_workspace):
        """Overlay adding a new nested key should merge with existing base keys."""
        base_site = {
            "name": "add-key-test",
            "subscription": "sub",
            "location": "eastus",
            "properties": {
                "deployOptions": {"includeSolution": True},
            },
        }
        (tmp_workspace / "sites" / "add-key-test.yaml").write_text(yaml.dump(base_site))

        (tmp_workspace / "sites.local").mkdir()
        local_override = {
            "properties": {"deployOptions": {"enableSecretSync": True}},
        }
        (tmp_workspace / "sites.local" / "add-key-test.yaml").write_text(yaml.dump(local_override))

        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("add-key-test")

        assert site.properties["deployOptions"]["includeSolution"] is True  # Preserved from base
        assert site.properties["deployOptions"]["enableSecretSync"] is True  # Added by overlay

    def test_parameters_deep_merge_preserves_sibling_keys(self, tmp_workspace):
        """Overlay overriding one nested parameter key should preserve siblings from base."""
        base_site = {
            "name": "params-merge-test",
            "subscription": "sub",
            "location": "eastus",
            "parameters": {
                "brokerConfig": {"memoryProfile": "Medium", "replicas": 3},
            },
        }
        (tmp_workspace / "sites" / "params-merge-test.yaml").write_text(yaml.dump(base_site))

        (tmp_workspace / "sites.local").mkdir()
        local_override = {
            "parameters": {"brokerConfig": {"memoryProfile": "Low"}},
        }
        (tmp_workspace / "sites.local" / "params-merge-test.yaml").write_text(yaml.dump(local_override))

        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("params-merge-test")

        assert site.parameters["brokerConfig"]["memoryProfile"] == "Low"  # Overridden
        assert site.parameters["brokerConfig"]["replicas"] == 3  # Preserved from base


class TestResolveSites:
    """Tests for site resolution from manifests."""

    def test_explicit_sites_list(self, multi_site_workspace):
        orchestrator = Orchestrator(multi_site_workspace)
        manifest = Manifest(
            name="test",
            description="",
            sites=["dev-eastus", "dev-westus"],
            steps=[],
        )

        sites = orchestrator.resolve_sites(manifest)

        assert len(sites) == 2
        assert {s.name for s in sites} == {"dev-eastus", "dev-westus"}

    def test_repeated_site_name_resolves_once(self, multi_site_workspace):
        """A site named twice is deployed once.

        A repeated entry would otherwise deploy concurrently against one ARM
        deployment name, and the result map keyed by site name would keep
        only the last.
        """
        orchestrator = Orchestrator(multi_site_workspace)
        manifest = Manifest(
            name="test",
            description="",
            sites=["dev-eastus", "dev-westus", "dev-eastus"],
            steps=[],
        )

        sites = orchestrator.resolve_sites(manifest)

        assert len(sites) == 2, (
            f"Expected the duplicate to be dropped, got {[s.name for s in sites]}"
        )
        assert {s.name for s in sites} == {"dev-eastus", "dev-westus"}

    def test_site_selector(self, multi_site_workspace):
        orchestrator = Orchestrator(multi_site_workspace)
        manifest = Manifest(
            name="test",
            description="",
            sites=[],
            steps=[],
            site_selector="environment=dev",
        )

        sites = orchestrator.resolve_sites(manifest)

        assert len(sites) == 2
        assert all(s.labels["environment"] == "dev" for s in sites)

    def test_cli_selector_overrides(self, multi_site_workspace):
        orchestrator = Orchestrator(multi_site_workspace)
        manifest = Manifest(
            name="test",
            description="",
            sites=["dev-eastus"],  # Explicit list
            steps=[],
        )

        # CLI selector should override explicit list
        sites = orchestrator.resolve_sites(manifest, cli_selector="region=eastus")

        assert len(sites) == 2
        assert all(s.labels["region"] == "eastus" for s in sites)

    def test_no_targeting_anywhere_raises(self, multi_site_workspace):
        """Generic manifest (no `sites:`/`selector:`) with no CLI selector
        is a hard deploy-time error."""
        orchestrator = Orchestrator(multi_site_workspace)
        manifest = Manifest(name="generic", description="", sites=[], steps=[])

        import pytest
        with pytest.raises(ValueError, match="has no targeting"):
            orchestrator.resolve_sites(manifest)

    def test_generic_manifest_with_cli_selector_resolves(self, multi_site_workspace):
        """Generic manifest is targetable from the CLI."""
        orchestrator = Orchestrator(multi_site_workspace)
        manifest = Manifest(name="generic", description="", sites=[], steps=[])

        sites = orchestrator.resolve_sites(manifest, cli_selector="environment=dev")

        assert len(sites) == 2
        assert all(s.labels["environment"] == "dev" for s in sites)

    def test_cli_selector_name_or_combines_multiple_sites(self, multi_site_workspace):
        """`-l name=a,name=b` resolves both sites via load_site fast-path."""
        orchestrator = Orchestrator(multi_site_workspace)
        manifest = Manifest(name="generic", description="", sites=[], steps=[])

        sites = orchestrator.resolve_sites(
            manifest, cli_selector="name=dev-eastus,name=dev-westus"
        )

        assert {s.name for s in sites} == {"dev-eastus", "dev-westus"}

    def test_cli_selector_name_or_dedupes_repeated(self, multi_site_workspace):
        """Repeated name values dedup at parse time."""
        orchestrator = Orchestrator(multi_site_workspace)
        manifest = Manifest(name="generic", description="", sites=[], steps=[])

        sites = orchestrator.resolve_sites(
            manifest, cli_selector="name=dev-eastus,name=dev-eastus"
        )

        assert len(sites) == 1
        assert sites[0].name == "dev-eastus"

    def test_cli_selector_duplicate_non_name_key_raises(self, multi_site_workspace):
        """Repeating any non-name key in the same selector raises."""
        orchestrator = Orchestrator(multi_site_workspace)
        manifest = Manifest(name="generic", description="", sites=[], steps=[])

        import pytest
        with pytest.raises(ValueError, match="may only appear once"):
            orchestrator.resolve_sites(
                manifest, cli_selector="environment=dev,environment=prod"
            )


class TestExplainNoMatch:
    """`explain_no_match` produces operator-friendly diagnostics for
    CLI selectors that filter the workspace down to zero sites."""

    def test_label_typo_lists_actual_workspace_values(self, multi_site_workspace):
        orchestrator = Orchestrator(multi_site_workspace)
        msg = orchestrator.explain_no_match("environment=prdo")
        assert "matched no Sites" in msg
        assert "environment=prdo" in msg
        # Diagnostic should list the actual `environment` values present.
        assert "dev" in msg or "prod" in msg

    def test_unknown_label_says_so(self, multi_site_workspace):
        orchestrator = Orchestrator(multi_site_workspace)
        msg = orchestrator.explain_no_match("nonexistent=value")
        assert "nonexistent" in msg
        assert "no Site declares" in msg or "Workspace" in msg

    def test_name_typo_lists_workspace_site_names(self, multi_site_workspace):
        orchestrator = Orchestrator(multi_site_workspace)
        msg = orchestrator.explain_no_match("name=does-not-exist")
        assert "does-not-exist" in msg
        # At least one real site name should appear in the diagnostic.
        all_sites = orchestrator.load_all_sites()
        assert any(s.name in msg for s in all_sites)

    def test_none_selector_returns_generic_message(self, multi_site_workspace):
        orchestrator = Orchestrator(multi_site_workspace)
        msg = orchestrator.explain_no_match(None)
        assert "manifest" in msg.lower() or "matched" in msg.lower()

    def test_empty_workspace(self, tmp_workspace):
        orchestrator = Orchestrator(tmp_workspace)
        msg = orchestrator.explain_no_match("env=dev")
        assert "No Sites in workspace" in msg

    def test_invalid_selector_surfaces_parse_error(self, multi_site_workspace):
        orchestrator = Orchestrator(multi_site_workspace)
        msg = orchestrator.explain_no_match("env=dev,env=prod")
        assert "invalid" in msg.lower()
        assert "may only appear once" in msg

    def test_name_matches_but_other_key_filters_explains(self, multi_site_workspace):
        """When `name=X` matches a real site but another selector key
        filters it out, the diagnostic must say so rather than fall
        back to the generic 'matched no sites' line."""
        orchestrator = Orchestrator(multi_site_workspace)
        all_sites = orchestrator.load_all_sites()
        real_name = all_sites[0].name
        msg = orchestrator.explain_no_match(f"name={real_name},nonexistent=value")
        assert "matched no Sites" in msg
        assert real_name in msg
        # Tells the operator the name matched but another key filtered.
        assert "matched a workspace site but" in msg or "another selector key" in msg


class TestDeploymentNameGeneration:
    """Tests for deployment name truncation and hashing."""

    def test_short_name_no_truncation(self, complete_workspace):
        orchestrator = Orchestrator(complete_workspace)
        deployment_name = orchestrator._prepared_deployment_name(
            "short",
            "dev",
            "step",
            "20260102120000-0a1b2c3d",
        )

        assert len(deployment_name) <= 64
        assert deployment_name == "short-dev-step-20260102120000-0a1b2c3d"

    def test_long_name_gets_hash_suffix(self, complete_workspace):
        """Long deployment names cut the descriptive part and keep the whole run stamp."""
        orchestrator = Orchestrator(complete_workspace)
        deployment_name = orchestrator._prepared_deployment_name(
            "very-long-manifest-name",
            "very-long-site-name-that-exceeds-limits",
            "very-long-step-name",
            "20260102120000-0a1b2c3d",
        )

        assert len(deployment_name) == 64
        base_name = (
            "very-long-manifest-name-very-long-site-name-that-exceeds-limits-"
            "very-long-step-name"
        )
        expected_hash = hashlib.sha256(base_name.encode()).hexdigest()[:10]
        expected_base = f"{base_name[:29]}-{expected_hash}"
        assert deployment_name == f"{expected_base}-20260102120000-0a1b2c3d"


class TestDeployParallelConfig:
    """Tests for deployment with different parallel configurations."""

    def test_deploy_uses_manifest_parallel_config(self, complete_workspace):
        """Test that deploy uses the manifest's parallel config by default."""
        Orchestrator(complete_workspace)

        # Create manifest with parallel: 2
        manifest_path = complete_workspace / "manifests" / "parallel-test.yaml"
        manifest_path.write_text(
            """
apiVersion: siteops/v1
kind: Manifest
name: parallel-test
sites: [test-site]
parallel: 2
steps:
  - name: step1
    template: templates/test.bicep
"""
        )

        manifest = Manifest.from_file(manifest_path, workspace_root=manifest_path.parent)

        assert manifest.parallel.sites == 2
        assert manifest.parallel.max_workers == 2

    @pytest.mark.usefixtures("deterministic_local_tools")
    def test_deploy_parallel_override_takes_precedence(self, complete_workspace):
        """Test that parallel_override parameter takes precedence over manifest."""
        orchestrator = Orchestrator(complete_workspace)

        manifest = Manifest(
            name="test",
            description="",
            sites=["test-site"],
            steps=[DeploymentStep(name="step1", template="templates/test.json")],
            parallel=ParallelConfig(sites=1),  # Sequential in manifest
        )
        (complete_workspace / "templates" / "test.json").write_text(
            json.dumps(_arm_template()),
            encoding="utf-8",
        )

        def run_targets(plan, targets, *args, **kwargs):
            target = targets[0]
            operation = target.operations[0]
            site = SiteResult.from_operations(
                target=target.name,
                kind=target.kind,
                operations=(
                    OperationResult(
                        identity=operation.identity,
                        kind=operation.kind,
                        status=OperationStatus.SUCCEEDED,
                        elapsed=0.0,
                    ),
                ),
                elapsed=0.0,
            )
            return [site], {}, False

        with (
            patch.object(
                orchestrator,
                "_run_prepared_targets",
                side_effect=run_targets,
            ) as run_targets,
        ):
            orchestrator.deploy(
                complete_workspace / "manifests" / "test-manifest.yaml",
                parallel_override=3,
                manifest=manifest,
                sites=[orchestrator.load_site("test-site")],
            )

        assert run_targets.call_args.args[0].max_parallel_sites == 3

    @pytest.mark.usefixtures("deterministic_local_tools")
    def test_deploy_single_site_always_sequential(self, complete_workspace):
        """Test that single site deployment is always sequential regardless of config."""
        orchestrator = Orchestrator(complete_workspace)

        manifest = Manifest(
            name="test",
            description="",
            sites=["test-site"],
            steps=[DeploymentStep(name="step1", template="templates/test.json")],
            parallel=ParallelConfig(sites=0),  # Unlimited in manifest
        )
        (complete_workspace / "templates" / "test.json").write_text(
            json.dumps(_arm_template()),
            encoding="utf-8",
        )

        prepared = orchestrator.build_plan(
            complete_workspace / "manifests" / "test-manifest.yaml",
            intent=PlanIntent.EXECUTABLE,
            manifest=manifest,
            sites=[orchestrator.load_site("test-site")],
        )
        target = prepared.plan.targets[0]
        operation = target.operations[0]
        target_result = SiteResult.from_operations(
            target=target.name,
            kind=target.kind,
            operations=(
                OperationResult(
                    identity=operation.identity,
                    kind=operation.kind,
                    status=OperationStatus.SUCCEEDED,
                    elapsed=0.0,
                ),
            ),
            elapsed=0.0,
        )
        with (
            patch.object(
                orchestrator,
                "_execute_prepared_target",
                return_value=_TargetExecution(
                    site=target_result,
                    outputs={},
                ),
            ) as execute_target,
            patch(
                "siteops.orchestrator.ThreadPoolExecutor",
                wraps=ThreadPoolExecutor,
            ) as pool,
        ):
            orchestrator.deploy(
                complete_workspace / "manifests" / "test-manifest.yaml",
                plan_result=prepared,
            )

        execute_target.assert_called_once()
        pool.assert_called_once_with(max_workers=1)


class TestPlanParallelDisplay:
    """Tests for parallel config display in show_plan output."""

    def test_plain_describe_plan_output_is_deterministic(
        self,
        complete_workspace,
        capsys,
    ):
        orchestrator = Orchestrator(complete_workspace)
        manifest_path = (
            complete_workspace / "manifests" / "test-manifest.yaml"
        )

        orchestrator.show_plan(manifest_path)

        assert capsys.readouterr().out == (
            "\n"
            "  Deployment plan: test-manifest\n"
            "  ------------------------------\n"
            "\n"
            "  Test manifest\n"
            "\n"
            "  Plan shape only. Run `siteops plan` without --describe to compile\n"
            "  templates and check local tools.\n"
            "\n"
            "  Sites (1):\n"
            "    test-site (eastus)\n"
            "      Subscription: 00000000-0000-0000-0000-000000000000\n"
            "      Resource group: rg-test\n"
            "\n"
            "  Steps (1):\n"
            "    + 1. deploy-storage (resourceGroup)\n"
            "         templates/test.bicep\n"
            "\n"
            "  Operations: 1 total, 1 to run\n"
            "\n"
        )

    def _two_site_plan(self, workspace, parallel):
        (workspace / "sites" / "second-site.yaml").write_text(
            "apiVersion: siteops/v1\nkind: Site\nname: second-site\n"
            "subscription: 00000000-0000-0000-0000-000000000000\n"
            "resourceGroup: rg-second\nlocation: westus\n",
            encoding="utf-8",
        )
        manifest_path = workspace / "manifests" / "parallel-plan.yaml"
        manifest_path.write_text(
            "apiVersion: siteops/v1\nkind: Manifest\nname: parallel-plan\n"
            f"sites: [test-site, second-site]\nparallel: {parallel}\n"
            "steps:\n  - name: step1\n    template: templates/test.bicep\n",
            encoding="utf-8",
        )
        return manifest_path

    @pytest.mark.parametrize(
        ("parallel", "expected"),
        [
            (3, "Execution: up to 3 Sites at once"),
            (1, "Execution: one Site at a time"),
            (0, "Execution: all Sites at once"),
        ],
    )
    def test_fleet_plan_shows_parallel_config(
        self, complete_workspace, capsys, parallel, expected,
    ):
        orchestrator = Orchestrator(complete_workspace)

        orchestrator.show_plan(self._two_site_plan(complete_workspace, parallel))

        output = capsys.readouterr().out
        assert expected in output
        assert "Operations: 2 total, 2 to run" in output

    def test_single_site_plan_hides_parallel_config(self, complete_workspace, capsys):
        orchestrator = Orchestrator(complete_workspace)
        manifest_path = complete_workspace / "manifests" / "parallel-plan.yaml"
        manifest_path.write_text(
            """
apiVersion: siteops/v1
kind: Manifest
name: one-site-plan
sites: [test-site]
parallel: 3
steps:
  - name: step1
    template: templates/test.bicep
"""
        )

        orchestrator.show_plan(manifest_path)

        output = capsys.readouterr().out
        assert "Parallel" not in output
        assert "Execution:" not in output
        assert "Sequential" not in output


class TestStepSiteCompatibility:
    """Tests for _check_step_site_compatibility method."""

    def test_kubectl_step_always_compatible(self, tmp_workspace):
        """Kubectl steps should run on any site type."""
        from siteops.models import ArcCluster, KubectlStep

        orchestrator = Orchestrator(tmp_workspace)

        kubectl_step = KubectlStep(
            name="apply-config",
            operation="apply",
            arc=ArcCluster(name="cluster", resource_group="rg"),
            files=["config.yaml"],
        )

        # Test with RG-level site
        rg_site = Site(
            name="rg-site",
            subscription="sub",
            resource_group="rg",
            location="eastus",
        )
        assert orchestrator._check_step_site_compatibility(kubectl_step, rg_site) is None

        # Test with subscription-level site
        sub_site = Site(
            name="sub-site",
            subscription="sub",
            resource_group="",
            location="eastus",
        )
        assert orchestrator._check_step_site_compatibility(kubectl_step, sub_site) is None

    def test_subscription_step_with_rg_site_skipped(self, tmp_workspace):
        """Subscription-scoped step should be skipped for RG-level site."""
        from siteops.models import DeploymentStep

        orchestrator = Orchestrator(tmp_workspace)

        sub_step = DeploymentStep(
            name="sub-step",
            template="test.bicep",
            scope="subscription",
        )
        rg_site = Site(
            name="rg-site",
            subscription="sub",
            resource_group="rg",
            location="eastus",
        )

        reason = orchestrator._check_step_site_compatibility(sub_step, rg_site)
        assert reason is not None
        assert "Runs at subscription scope" in reason

    def test_rg_step_with_subscription_site_skipped(self, tmp_workspace):
        """ResourceGroup-scoped step should be skipped for subscription-level site."""
        from siteops.models import DeploymentStep

        orchestrator = Orchestrator(tmp_workspace)

        rg_step = DeploymentStep(
            name="rg-step",
            template="test.bicep",
            scope="resourceGroup",
        )
        sub_site = Site(
            name="sub-site",
            subscription="sub",
            resource_group="",
            location="eastus",
        )

        reason = orchestrator._check_step_site_compatibility(rg_step, sub_site)
        assert reason is not None
        assert "Runs in a resource group" in reason

    def test_matching_scope_returns_none(self, tmp_workspace):
        """Matching scope/site level should return None (compatible)."""
        from siteops.models import DeploymentStep

        orchestrator = Orchestrator(tmp_workspace)

        # RG step with RG site
        rg_step = DeploymentStep(name="rg-step", template="test.bicep", scope="resourceGroup")
        rg_site = Site(name="rg-site", subscription="sub", resource_group="rg", location="eastus")
        assert orchestrator._check_step_site_compatibility(rg_step, rg_site) is None

        # Subscription step with subscription site
        sub_step = DeploymentStep(name="sub-step", template="test.bicep", scope="subscription")
        sub_site = Site(name="sub-site", subscription="sub", resource_group="", location="eastus")
        assert orchestrator._check_step_site_compatibility(sub_step, sub_site) is None


class TestLoadParameters:
    """Tests for parameter file loading."""

    def test_load_parameters_missing_file(self, tmp_workspace):
        """Test that missing parameter file returns empty dict with warning."""
        orchestrator = Orchestrator(tmp_workspace)
        missing_path = tmp_workspace / "parameters" / "nonexistent.yaml"

        result = orchestrator.load_parameters(missing_path)

        assert result == {}

    def test_load_parameters_json_file(self, tmp_workspace):
        """Test loading parameters from a JSON file."""
        import json

        params_data = {"location": "eastus", "sku": "Standard_LRS"}
        json_path = tmp_workspace / "parameters" / "params.json"
        json_path.write_text(json.dumps(params_data))

        orchestrator = Orchestrator(tmp_workspace)
        result = orchestrator.load_parameters(json_path)

        assert result == {"location": "eastus", "sku": "Standard_LRS"}


class TestLoadAllSites:
    """Tests for loading all sites with error handling."""

    def test_load_all_sites_skips_bad_site(self, tmp_workspace):
        """Test that a malformed site file is skipped without crashing."""
        # Create one good site
        (tmp_workspace / "sites" / "good-site.yaml").write_text(
            """
apiVersion: siteops/v1
kind: Site
name: good-site
subscription: "00000000-0000-0000-0000-000000000000"
resourceGroup: rg-test
location: eastus
"""
        )

        # Create one bad site (missing required fields)
        (tmp_workspace / "sites" / "bad-site.yaml").write_text(
            """
apiVersion: siteops/v1
kind: Site
name: bad-site
"""
        )

        orchestrator = Orchestrator(tmp_workspace)
        sites = orchestrator.load_all_sites()

        # Only the good site should be loaded
        assert len(sites) == 1
        assert sites[0].name == "good-site"

    def test_load_all_sites_records_bad_site_without_final_output(self, tmp_workspace, capsys):
        """The command boundary renders failures retained by Site discovery."""
        (tmp_workspace / "sites" / "good-site.yaml").write_text(
            "apiVersion: siteops/v1\nkind: Site\nname: good-site\n"
            'subscription: "00000000-0000-0000-0000-000000000000"\n'
            "resourceGroup: rg-test\nlocation: eastus\n"
        )
        (tmp_workspace / "sites" / "bad-site.yaml").write_text(
            "apiVersion: siteops/v1\nkind: Site\nname: bad-site\n"
        )

        orchestrator = Orchestrator(tmp_workspace)
        sites = orchestrator.load_all_sites()

        assert len(sites) == 1
        err = capsys.readouterr().err
        assert err == ""
        assert orchestrator.skipped_sites[0].name == "bad-site"
        assert orchestrator.skipped_sites[0].diagnostic.code == "content.required-field-missing"

    def test_a_caller_cannot_clear_the_sites_that_failed_to_load(self, complete_workspace):
        """Validation and planning refuse the incomplete target set, whatever a caller does to the record."""
        (complete_workspace / "sites" / "bad-site.yaml").write_text(
            "apiVersion: siteops/v1\nkind: Site\nname: bad-site\n"
        )
        manifest = complete_workspace / "manifests" / "test-manifest.yaml"
        orchestrator = Orchestrator(complete_workspace)
        orchestrator.load_all_sites()
        for change in (lambda: orchestrator.skipped_sites.clear(), lambda: setattr(orchestrator, "skipped_sites", [])):
            with contextlib.suppress(AttributeError):
                change()
        validation = orchestrator.validate(manifest, "environment=dev")
        assert "plan.target-set-incomplete" in [diagnostic.code for diagnostic in validation.diagnostics]
        plan = orchestrator.build_plan(manifest, "environment=dev")
        assert "plan.target-set-incomplete" in [diagnostic.code for diagnostic in plan.diagnostics]
        assert [failure.name for failure in orchestrator.skipped_sites] == ["bad-site"]

    def test_load_all_sites_no_warning_when_all_valid(self, tmp_workspace, capsys):
        """No stderr warning when all sites load successfully."""
        (tmp_workspace / "sites" / "site-a.yaml").write_text(
            "apiVersion: siteops/v1\nkind: Site\nname: site-a\n"
            'subscription: "00000000-0000-0000-0000-000000000000"\n'
            "resourceGroup: rg-test\nlocation: eastus\n"
        )

        orchestrator = Orchestrator(tmp_workspace)
        sites = orchestrator.load_all_sites()

        assert len(sites) == 1
        err = capsys.readouterr().err
        assert err == ""


class TestGetAllSiteNames:
    """Tests for site name discovery."""

    def test_get_all_site_names_no_sites_dir(self, tmp_path):
        """Test that missing sites directory returns empty list."""
        workspace = tmp_path / "empty-workspace"
        workspace.mkdir()

        orchestrator = Orchestrator(workspace)
        names = orchestrator._get_all_site_names()

        assert names == []


class TestSiteIdentityResolution:
    """Sites can be resolved by either filename or internal `name:`.

    Today most workspace sites use a `name:` that matches the filename.
    The bilingual lookup lets an operator declare a different `name:`
    (for renames or human-readable identifiers) and still have the site
    resolve from CLI selectors and `Orchestrator.load_site`.
    """

    def _write_site(self, workspace, filename, internal_name, **extra):
        body = {
            "apiVersion": "siteops/v1",
            "kind": "Site",
            "name": internal_name,
            "subscription": "00000000-0000-0000-0000-000000000000",
            "resourceGroup": "rg-test",
            "location": "eastus",
            **extra,
        }
        path = workspace / "sites" / filename
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(body, f)
        return path

    def test_load_by_filename_stem_when_name_matches(self, tmp_workspace):
        """The common case: name matches the filename. Filename fast path wins."""
        self._write_site(tmp_workspace, "munich-dev.yaml", "munich-dev")
        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("munich-dev")
        assert site.name == "munich-dev"

    def test_load_by_filename_stem_when_name_overridden(self, tmp_workspace):
        """Filename still resolves even when internal name differs."""
        self._write_site(tmp_workspace, "seattle.yaml", "contoso-edge")
        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("seattle")
        assert site.name == "contoso-edge"

    def test_load_by_internal_name_when_overridden(self, tmp_workspace):
        """Internal name resolves via the lazy index fallback."""
        self._write_site(tmp_workspace, "seattle.yaml", "contoso-edge")
        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("contoso-edge")
        assert site.name == "contoso-edge"

    def test_load_by_internal_name_caches_under_both_forms(self, tmp_workspace):
        """A subsequent load via the other form is a cache hit, not a re-resolve."""
        self._write_site(tmp_workspace, "seattle.yaml", "contoso-edge")
        orchestrator = Orchestrator(tmp_workspace)
        with patch.object(orchestrator, "_load_site_data", wraps=orchestrator._load_site_data) as load:
            site_by_internal = orchestrator.load_site("contoso-edge")
            site_by_stem = orchestrator.load_site("seattle")
        assert load.call_count == 1
        assert site_by_internal == site_by_stem

    def test_a_manifest_that_names_a_site_two_ways_resolves_it_once(self, tmp_workspace):
        self._write_site(tmp_workspace, "seattle.yaml", "contoso-edge")
        self._write_site(tmp_workspace, "munich.yaml", "munich")
        manifest = Manifest(name="test", description="", sites=["seattle", "munich", "contoso-edge"], steps=[])
        sites = Orchestrator(tmp_workspace).resolve_sites(manifest)
        assert [site.name for site in sites] == ["contoso-edge", "munich"]

    def test_unknown_identifier_raises_file_not_found(self, tmp_workspace):
        self._write_site(tmp_workspace, "seattle.yaml", "contoso-edge")
        orchestrator = Orchestrator(tmp_workspace)
        with pytest.raises(FileNotFoundError):
            orchestrator.load_site("nonexistent")

    def test_two_sites_same_internal_name_rejected(self, tmp_workspace):
        """A workspace cannot have two files claiming the same internal name."""
        self._write_site(tmp_workspace, "seattle.yaml", "contoso-edge")
        self._write_site(tmp_workspace, "tacoma.yaml", "contoso-edge")
        orchestrator = Orchestrator(tmp_workspace)
        # Filename fast path still works for either file directly. The
        # collision only surfaces when the index is built (on internal-
        # name lookup or any path that triggers the fallback).
        with pytest.raises(ValueError, match="Two Sites declare the same"):
            orchestrator.load_site("contoso-edge")

    def test_internal_name_shadowing_another_stem_rejected(self, tmp_workspace):
        """A site cannot set `name: X` if `X.yaml` is another file in the workspace."""
        # File `seattle.yaml` declares `name: tacoma`. Another file
        # `tacoma.yaml` exists. The identifier "tacoma" is now ambiguous:
        # filename lookup returns tacoma.yaml, internal-name lookup would
        # return seattle.yaml. Reject at index-build time.
        self._write_site(tmp_workspace, "seattle.yaml", "tacoma")
        self._write_site(tmp_workspace, "tacoma.yaml", "tacoma")
        orchestrator = Orchestrator(tmp_workspace)
        with pytest.raises(ValueError, match="collides with file"):
            orchestrator.load_site("does-not-matter")

    def test_index_skips_sites_where_name_matches_stem(self, tmp_workspace):
        """Common-case sites do not appear in the internal-name index."""
        self._write_site(tmp_workspace, "munich-dev.yaml", "munich-dev")
        self._write_site(tmp_workspace, "seattle.yaml", "contoso-edge")
        orchestrator = Orchestrator(tmp_workspace)
        # Force build via a fallback lookup.
        orchestrator.load_site("contoso-edge")
        # Only the overridden site should be indexed.
        assert set(orchestrator._internal_name_index.keys()) == {"contoso-edge"}

    def test_collision_caught_via_stem_fast_path(self, tmp_workspace):
        """Collision detection fires even when every lookup hits the
        filename fast path. Without eager index build, a workspace with
        two sites declaring the same internal `name:` would silently
        pass any command that only resolves by filename.
        """
        self._write_site(tmp_workspace, "site-a.yaml", "shared")
        self._write_site(tmp_workspace, "site-b.yaml", "shared")
        orchestrator = Orchestrator(tmp_workspace)
        # Both files have filenames that resolve via the fast path. The
        # collision is in their internal `name:` fields. The eager
        # index build (triggered by _find_trusted_site_file) must
        # surface the drift even though we never miss the filename path.
        with pytest.raises(ValueError, match="Two Sites declare the same"):
            orchestrator.load_site("site-a")

    def test_shadow_caught_via_stem_fast_path(self, tmp_workspace):
        """`name:` shadowing another file's filename is rejected at load
        time even when every operator lookup happens to hit the filename
        fast path."""
        self._write_site(tmp_workspace, "tacoma.yaml", "tacoma")
        self._write_site(tmp_workspace, "seattle.yaml", "tacoma")
        orchestrator = Orchestrator(tmp_workspace)
        with pytest.raises(ValueError, match="collides with file"):
            orchestrator.load_site("seattle")

    def test_site_template_not_indexed(self, tmp_workspace):
        """SiteTemplates are skipped when building the internal-name index."""
        body = {
            "apiVersion": "siteops/v1",
            "kind": "SiteTemplate",
            "name": "shared-prod",
            "labels": {"environment": "prod"},
        }
        with open(tmp_workspace / "sites" / "base.yaml", "w", encoding="utf-8") as f:
            yaml.dump(body, f)
        self._write_site(tmp_workspace, "seattle.yaml", "contoso-edge")
        orchestrator = Orchestrator(tmp_workspace)
        orchestrator.load_site("contoso-edge")
        assert "shared-prod" not in orchestrator._internal_name_index


class TestNestedSiteDiscovery:
    """Sites under nested subdirectories of `sites/` are discoverable.

    Discovery walks every subdirectory. Identity for a nested file is
    its relative path under the trusted dir (e.g.,
    `regions/eu/munich-dev`), AND its basename (e.g., `munich-dev`). The
    basename is unique by workspace invariant so the shorthand is always
    unambiguous.
    """

    def _write_site(self, root, rel, internal_name):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        body = {
            "apiVersion": "siteops/v1",
            "kind": "Site",
            "name": internal_name,
            "subscription": "00000000-0000-0000-0000-000000000000",
            "resourceGroup": "rg-test",
            "location": "eastus",
        }
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(body, f)
        return path

    def test_load_nested_site_by_basename(self, tmp_workspace):
        self._write_site(
            tmp_workspace, Path("sites/regions/eu/munich-dev.yaml"), "munich-dev"
        )
        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("munich-dev")
        assert site.name == "munich-dev"

    def test_load_nested_site_by_rel_path(self, tmp_workspace):
        self._write_site(
            tmp_workspace, Path("sites/regions/eu/munich-dev.yaml"), "munich-dev"
        )
        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("regions/eu/munich-dev")
        assert site.name == "munich-dev"

    def test_get_all_site_names_recurses(self, tmp_workspace):
        self._write_site(
            tmp_workspace, Path("sites/regions/eu/munich-dev.yaml"), "munich-dev"
        )
        self._write_site(
            tmp_workspace, Path("sites/regions/us/seattle-dev.yaml"), "seattle-dev"
        )
        self._write_site(tmp_workspace, Path("sites/flat-site.yaml"), "flat-site")
        orchestrator = Orchestrator(tmp_workspace)
        names = orchestrator._get_all_site_names()
        assert names == ["flat-site", "munich-dev", "seattle-dev"]

    def test_load_all_sites_returns_nested(self, tmp_workspace):
        self._write_site(
            tmp_workspace, Path("sites/regions/eu/munich-dev.yaml"), "munich-dev"
        )
        self._write_site(
            tmp_workspace, Path("sites/regions/us/seattle-dev.yaml"), "seattle-dev"
        )
        orchestrator = Orchestrator(tmp_workspace)
        sites = orchestrator.load_all_sites()
        assert {s.name for s in sites} == {"munich-dev", "seattle-dev"}

    def test_basename_collision_within_dir_rejected(self, tmp_workspace):
        """Two nested files in one trusted dir sharing a basename are
        rejected at load time."""
        self._write_site(
            tmp_workspace, Path("sites/regions/eu/munich.yaml"), "munich-eu"
        )
        self._write_site(
            tmp_workspace, Path("sites/regions/us/munich.yaml"), "munich-us"
        )
        orchestrator = Orchestrator(tmp_workspace)
        with pytest.raises(ValueError, match="share basename `munich`"):
            orchestrator.load_site("munich-eu")

    def test_nested_overlay_in_sites_local(self, tmp_workspace):
        """`sites.local/regions/eu/munich.yaml` overlays the trusted file."""
        self._write_site(
            tmp_workspace, Path("sites/regions/eu/munich.yaml"), "munich"
        )
        local_path = tmp_workspace / "sites.local" / "regions" / "eu" / "munich.yaml"
        local_path.parent.mkdir(parents=True, exist_ok=True)
        with open(local_path, "w", encoding="utf-8") as f:
            yaml.dump(
                {
                    "subscription": "11111111-1111-1111-1111-111111111111",
                    "resourceGroup": "rg-overlay",
                },
                f,
            )
        orchestrator = Orchestrator(tmp_workspace)
        site = orchestrator.load_site("munich")
        assert site.subscription == "11111111-1111-1111-1111-111111111111"
        assert site.resource_group == "rg-overlay"

    def test_internal_name_shadowing_rel_path_rejected(self, tmp_workspace):
        """A site with `name: regions/eu/munich` collides with the
        path-form identifier of the actual nested file."""
        self._write_site(
            tmp_workspace, Path("sites/regions/eu/munich.yaml"), "munich"
        )
        # Another flat site declares a `name:` that matches the nested
        # relative-path identifier. The internal-name index build must reject.
        flat = tmp_workspace / "sites" / "alias.yaml"
        with open(flat, "w", encoding="utf-8") as f:
            yaml.dump(
                {
                    "apiVersion": "siteops/v1",
                    "kind": "Site",
                    "name": "regions/eu/munich",
                    "subscription": "00000000-0000-0000-0000-000000000000",
                    "resourceGroup": "rg-test",
                    "location": "eastus",
                },
                f,
            )
        orchestrator = Orchestrator(tmp_workspace)
        with pytest.raises(ValueError, match="collides with the path-form"):
            orchestrator.load_site("munich")

    def test_cross_dir_basename_collision_with_different_rel_path_rejected(
        self, tmp_workspace, tmp_path
    ):
        """Two trusted dirs cannot have the same basename at different
        relative paths. That would let the basename refer to two distinct
        sites."""
        self._write_site(
            tmp_workspace, Path("sites/regions/eu/munich.yaml"), "munich-eu"
        )
        extras = tmp_path / "extras-dir"
        self._write_site(extras, Path("factories/munich.yaml"), "munich-factory")
        orchestrator = Orchestrator(tmp_workspace, extra_trusted_sites_dirs=[extras])
        with pytest.raises(ValueError, match="Cross-directory basename"):
            orchestrator.load_site("munich-eu")

    def test_cross_dir_basename_collision_same_rel_path_is_overlay(
        self, tmp_workspace, tmp_path
    ):
        """Same basename at the same relative path across trusted dirs
        is a legitimate overlay. The overlay restates the same name
        (matches the base) and merges other fields on top."""
        self._write_site(
            tmp_workspace, Path("sites/regions/eu/munich.yaml"), "munich"
        )
        # Overlay file has same name as base (allowed). Use a custom
        # write so we can supply a divergent label without touching name.
        extras = tmp_path / "extras-dir"
        overlay_path = extras / "regions" / "eu" / "munich.yaml"
        overlay_path.parent.mkdir(parents=True, exist_ok=True)
        with open(overlay_path, "w", encoding="utf-8") as f:
            yaml.dump(
                {
                    "apiVersion": "siteops/v1",
                    "kind": "Site",
                    "name": "munich",
                    "subscription": "11111111-1111-1111-1111-111111111111",
                    "labels": {"overlay": "yes"},
                },
                f,
            )
        orchestrator = Orchestrator(tmp_workspace, extra_trusted_sites_dirs=[extras])
        site = orchestrator.load_site("munich")
        # Identity comes from the base. Overlay fields apply on top.
        assert site.name == "munich"
        assert site.subscription == "11111111-1111-1111-1111-111111111111"
        assert site.labels.get("overlay") == "yes"

    def test_overlay_renaming_site_rejected(self, tmp_workspace, tmp_path):
        """Overlay that tries to CHANGE the site name (vs. restate it)
        is rejected at load time. Renaming a site via overlay would
        produce identity unfindable through any workspace index."""
        self._write_site(
            tmp_workspace, Path("sites/regions/eu/munich.yaml"), "munich"
        )
        extras = tmp_path / "extras-dir"
        self._write_site(extras, Path("regions/eu/munich.yaml"), "munich-overlay")
        orchestrator = Orchestrator(tmp_workspace, extra_trusted_sites_dirs=[extras])
        with pytest.raises(ValueError, match="cannot rename the Site"):
            orchestrator.load_site("munich")

    def test_path_form_lookup_normalizes_backslash(self, tmp_workspace):
        """`load_site` accepts Windows-style path separators."""
        self._write_site(
            tmp_workspace, Path("sites/regions/eu/munich.yaml"), "munich"
        )
        orchestrator = Orchestrator(tmp_workspace)
        # Both forms hit the same cached site.
        with patch.object(orchestrator, "_load_site_data", wraps=orchestrator._load_site_data) as load:
            site_forward = orchestrator.load_site("regions/eu/munich")
            site_backslash = orchestrator.load_site("regions\\eu\\munich")
        assert load.call_count == 1
        assert site_forward == site_backslash


class TestAllStepsSkipped:
    """Tests for deployments where all steps are skipped."""

    def test_all_conditional_steps_skipped_succeeds(self, tmp_workspace, sample_bicep_template):
        """Deployment should succeed with steps_completed=0 when all steps are skipped."""
        # Create site without the neverTrue property
        site_data = {
            "name": "test-site",
            "subscription": "00000000-0000-0000-0000-000000000000",
            "resourceGroup": "rg-test",
            "location": "eastus",
        }
        (tmp_workspace / "sites" / "test-site.yaml").write_text(yaml.dump(site_data))

        # Create manifest where every step has a condition that won't be met
        manifest_data = {
            "name": "all-skip-manifest",
            "sites": ["test-site"],
            "steps": [
                {
                    "name": "step1",
                    "template": "templates/test.bicep",
                    "when": "{{ site.properties.deployOptions.neverTrue }}",
                },
                {
                    "name": "step2",
                    "template": "templates/test.bicep",
                    "when": "{{ site.properties.deployOptions.neverTrue }}",
                },
            ],
        }
        manifest_path = tmp_workspace / "manifests" / "all-skip.yaml"
        with open(manifest_path, "w", encoding="utf-8") as f:
            yaml.dump(manifest_data, f)

        orchestrator = Orchestrator(tmp_workspace)

        with patch.object(orchestrator.executor, "deploy_resource_group") as mock_deploy:
            result = orchestrator.deploy(manifest_path)

            # Executor should never be called since all steps are skipped
            mock_deploy.assert_not_called()

        # Deployment should succeed
        site_result = result.sites[0]
        assert site_result.target == "test-site"
        assert site_result.status is SiteStatus.SKIPPED
        assert all(
            operation.status is OperationStatus.SKIPPED
            for operation in site_result.operations
        )
