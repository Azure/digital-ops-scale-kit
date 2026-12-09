"""Consumer trust enrollment is independent of a project pin or workspace package."""

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from siteops import _private_nodes, cli
from siteops.cache_filesystem import CacheError
from siteops.command_context import require_trust_inputs
from siteops.project import ProjectError
from siteops.source_profiles import (
    OFFICIAL_SOURCE,
    SourceProfileError,
    enroll_source,
    is_official_release,
    list_sources,
    read_source,
    remove_source,
)
from tests.windows_security import owner_and_access, private_to
from tests.workspace_acquisition_helpers import make_source, release_evidence

ROOT = Path(__file__).resolve().parents[1]
TRUSTED_ROOT_MEDIA_TYPE = "application/vnd.dev.sigstore.trustedroot+json;version=0.1"


def _sigstore_root(log: str, media_type: str = TRUSTED_ROOT_MEDIA_TYPE) -> bytes:
    """One line shaped like `gh attestation trusted-root` output, with no real signing material."""
    return (json.dumps({"mediaType": media_type, "tlogs": [{"baseUrl": log}]}) + "\n").encode("utf-8")


ROOT_ONE = _sigstore_root("https://one.example")
ROOT_TWO = _sigstore_root("https://two.example")
INDEPENDENT_ROOT = _sigstore_root("https://independent.example")
REPLACEMENT_ROOT = _sigstore_root("https://replacement.example")
UNPARSED_TRUSTED_ROOT = "The trusted-root snapshot must be JSON Lines of Sigstore trusted roots."
UNPARSED_ROOTS = {
    "html": b"<!DOCTYPE html><html><body>Sign in to continue</body></html>\n",
    "array": b"[" + ROOT_ONE.strip() + b"]\n",
    "media-type": _sigstore_root("https://one.example", "application/vnd.dev.sigstore.bundle.v0.3+json"),
    "one-bad-line": ROOT_ONE + b"{}\n" + ROOT_TWO,
}


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    import siteops.source_profiles as profiles

    storage = tmp_path / "private" / "sources"
    monkeypatch.setattr(profiles, "source_root", lambda: storage)
    root = INDEPENDENT_ROOT
    root_file = tmp_path / "independent-root.jsonl"
    root_file.write_bytes(root)
    policy = {
        "apiVersion": "siteops/v1alpha1", "kind": "ArtifactVerificationPolicy",
        "id": "approved-release", "version": 1,
        "validUntil": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        "trustedRootSha256": hashlib.sha256(root).hexdigest(),
        "provider": {
            "kind": "github-attestation/v1",
            "repository": "example/content", "sourceRef": "refs/heads/main",
            "signerWorkflow": ".github/workflows/_workspace-distribution.yaml",
            "builderWorkflow": ".github/workflows/release.yaml",
            "runnerEnvironment": "self-hosted",
        },
    }
    policy_file = tmp_path / "independent-policy.json"
    policy_file.write_text(json.dumps(policy), encoding="utf-8")
    return storage, policy_file, root_file, policy


def test_trust_guidance_names_the_enrolled_source_for_the_selected_publisher(inputs, tmp_path):
    _, policy_file, root_file, _ = inputs
    cache = tmp_path / "different-cache"
    with pytest.raises(ProjectError) as missing:
        require_trust_inputs(cache, None, None, source_reference="github:example/content")
    assert missing.value.code == "project.trust-required"
    assert "Run `siteops source enroll NAME --source github:example/content`, then put " \
           "--approved-source NAME before the command." in missing.value.private_message
    enroll_source("factory", "github:example/content", policy_file, root_file)
    with pytest.raises(ProjectError) as pinned:
        require_trust_inputs(cache, None, None, source_reference="github:example/content")
    assert str(pinned.value) == (
        "Verified content requires an approved source or independent --trust-policy and --trusted-root."
    )
    assert pinned.value.private_message == (
        "Verified content from github:example/content requires an approved source. Approved source "
        "'factory' is enrolled for github:example/content: put --approved-source factory before the command."
    )
    with pytest.raises(ProjectError) as direct:
        require_trust_inputs(
            cache, None, None, source_reference="github:example/content", direct=True, release="v1",
        )
    assert direct.value.private_message.endswith("use --source factory@v1.")


def test_enrollment_requires_explicit_files_and_never_changes_existing_source(inputs, tmp_path):
    storage, policy_file, root_file, _ = inputs
    enrolled = enroll_source("approved", "github:example/content", policy_file, root_file)
    assert enrolled.reference == "github:example/content"
    assert list_sources() == ("approved",)
    assert read_source("approved") == enrolled
    assert enrolled.policy.read_bytes() == policy_file.read_bytes()
    assert enrolled.trusted_root.read_bytes() == root_file.read_bytes()
    assert enroll_source("approved", "github:example/content", policy_file, root_file) == enrolled
    assert read_source("approved") == enrolled
    cache = tmp_path / "different-cache"
    assert require_trust_inputs(
        cache, None, None, approved_source="approved", source_reference="github:example/content",
    ) == (enrolled.policy, enrolled.trusted_root)
    with pytest.raises(ProjectError, match="does not match"):
        require_trust_inputs(
            cache, None, None, approved_source="approved", source_reference="github:other/content",
        )
    with pytest.raises(ProjectError, match="Choose"):
        require_trust_inputs(
            cache, policy_file, root_file, approved_source="approved",
            source_reference="github:example/content",
        )
    remove_source("approved")
    assert list_sources() == ()
    assert not (storage / "approved").exists()


@pytest.mark.parametrize("parent_mode", [0o755, 0o750])
def test_enrollment_preserves_safe_existing_configuration_ancestors(
    inputs, tmp_path, monkeypatch, parent_mode,
):
    import siteops.source_profiles as profiles

    _, policy_file, root_file, _ = inputs
    configuration = tmp_path / "configuration"
    configuration.mkdir(mode=parent_mode)
    if os.name != "nt":
        configuration.chmod(parent_mode)
    monkeypatch.setattr(
        profiles, "source_root", lambda: configuration / "siteops" / "sources",
    )
    check_private = profiles.check_private_node

    def check_new_private_node(path, *, directory):
        assert path != configuration, "An existing safe parent is not a private Site Ops node."
        check_private(path, directory=directory)

    monkeypatch.setattr(profiles, "check_private_node", check_new_private_node)
    enrolled = enroll_source("approved", "github:example/content", policy_file, root_file)
    assert read_source("approved") == enrolled
    assert configuration.is_dir()
    if os.name != "nt":
        assert configuration.stat().st_mode & 0o777 == parent_mode
    assert enrolled.directory.parent.stat().st_mode & 0o777 == 0o700 or os.name == "nt"


@pytest.mark.skipif(os.name == "nt", reason="POSIX parent mode is checked on Linux.")
def test_enrollment_rejects_writable_existing_configuration_parent(inputs, tmp_path, monkeypatch):
    import siteops.source_profiles as profiles

    _, policy_file, root_file, _ = inputs
    configuration = tmp_path / "configuration"
    configuration.mkdir()
    configuration.chmod(0o777)
    monkeypatch.setattr(
        profiles, "source_root", lambda: configuration / "siteops" / "sources",
    )
    with pytest.raises(CacheError, match="prevent changes by other users"):
        enroll_source("approved", "github:example/content", policy_file, root_file)
    assert not (configuration / "siteops").exists()


@pytest.mark.parametrize("change", ["trusted-root", "policy-id", "policy-version"])
def test_reenrollment_refuses_changed_stable_trust(
    inputs, change,
):
    _, policy_file, root_file, policy = inputs
    existing = enroll_source("approved", "github:example/content", policy_file, root_file)
    original_policy = existing.policy.read_bytes()
    original_root = existing.trusted_root.read_bytes()
    if change == "trusted-root":
        root_file.write_bytes(REPLACEMENT_ROOT)
        policy["trustedRootSha256"] = hashlib.sha256(root_file.read_bytes()).hexdigest()
    elif change == "policy-id":
        policy["id"] = "replacement"
    else:
        policy["version"] = 2
    policy_file.write_text(json.dumps(policy), encoding="utf-8")

    with pytest.raises(SourceProfileError, match="differs.*Remove"):
        enroll_source("approved", "github:example/content", policy_file, root_file)
    assert existing.policy.read_bytes() == original_policy
    assert existing.trusted_root.read_bytes() == original_root
    assert read_source("approved") == existing


def test_reenrollment_keeps_existing_expiry_when_bootstrap_regenerates_policy(inputs):
    _, policy_file, root_file, policy = inputs
    existing = enroll_source("approved", "github:example/content", policy_file, root_file)
    original_policy = existing.policy.read_bytes()
    policy["validUntil"] = (datetime.now(timezone.utc) + timedelta(days=45)).isoformat()
    policy_file.write_text(json.dumps(policy), encoding="utf-8")
    assert enroll_source("approved", "github:example/content", policy_file, root_file) == existing
    assert existing.policy.read_bytes() == original_policy


def test_reenrollment_cannot_silently_keep_a_longer_expiry(inputs):
    _, policy_file, root_file, policy = inputs
    existing = enroll_source("approved", "github:example/content", policy_file, root_file)
    original_policy = existing.policy.read_bytes()
    policy["validUntil"] = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    policy_file.write_text(json.dumps(policy), encoding="utf-8")
    with pytest.raises(SourceProfileError, match="differs.*Remove"):
        enroll_source("approved", "github:example/content", policy_file, root_file)
    assert existing.policy.read_bytes() == original_policy


@pytest.mark.parametrize("fault", ["wrong-source", "wrong-root", "expired", "named-release"])
def test_untrusted_enrollment_fails_before_a_profile_is_created(inputs, fault):
    storage, policy_file, root_file, policy = inputs
    source = "github:example/content"
    if fault == "wrong-source":
        source = "github:other/content"
    elif fault == "wrong-root":
        root_file.write_bytes(b"changed root")
    elif fault == "expired":
        policy["validUntil"] = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        policy_file.write_text(json.dumps(policy), encoding="utf-8")
    else:
        source += "@v1"
    with pytest.raises(SourceProfileError):
        enroll_source("approved", source, policy_file, root_file)
    assert not storage.exists()


def test_expired_enrollment_can_be_inspected_and_removed(inputs):
    _, policy_file, root_file, policy = inputs
    enroll_source("approved", "github:example/content", policy_file, root_file)
    policy["validUntil"] = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    updated = json.dumps(policy).encode("utf-8")
    selected = read_source("approved")
    selected.policy.write_bytes(updated)
    record = selected.document()
    record["policySha256"] = hashlib.sha256(updated).hexdigest()
    (selected.directory / "source.json").write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(SourceProfileError, match="expired") as error:
        read_source("approved")
    assert error.value.code == "source.profile-expired"
    assert error.value.private_message == (
        "The approved source policy has expired. Inspect it with `siteops source show approved`. "
        "Renew a standard enrollment with `siteops source enroll approved`. For a custom policy, "
        "remove the name and enroll it again with reviewed trust files."
    )
    assert str(error.value) == error.value.private_message.replace("approved`", "NAME`")
    assert selected.policy.read_bytes() == updated
    assert read_source("approved", require_valid=False).name == "approved"
    assert list_sources() == ("approved",)
    remove_source("approved")


def test_an_approval_ends_exactly_at_its_valid_until(inputs, monkeypatch):
    import siteops.source_profiles as profiles

    storage, policy_file, root_file, policy = inputs
    valid_until = datetime.fromisoformat(policy["validUntil"])
    clock = [valid_until]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(profiles, "datetime", Clock)
    with pytest.raises(SourceProfileError, match="do not agree"):
        enroll_source("approved", "github:example/content", policy_file, root_file)
    assert not storage.exists()
    clock[0] = valid_until - timedelta(microseconds=1)
    enrolled = enroll_source("approved", "github:example/content", policy_file, root_file)
    assert read_source("approved") == enrolled
    clock[0] = valid_until
    with pytest.raises(SourceProfileError) as expired:
        read_source("approved")
    assert expired.value.code == "source.profile-expired"
    assert read_source("approved", require_valid=False) == enrolled


def test_unexpected_files_block_removal_without_deleting_operator_data(inputs):
    _, policy_file, root_file, _ = inputs
    selected = enroll_source("approved", "github:example/content", policy_file, root_file)
    extra = selected.directory / "operator.txt"
    extra.write_text("keep", encoding="utf-8")
    with pytest.raises(SourceProfileError, match="other files"):
        remove_source("approved")
    assert extra.read_text(encoding="utf-8") == "keep"
    assert selected.policy.exists()


def test_corrupted_profile_can_be_removed_without_touching_unexpected_files(inputs):
    _, policy_file, root_file, _ = inputs
    selected = enroll_source("approved", "github:example/content", policy_file, root_file)
    selected.policy.write_bytes(b"corrupt policy")
    with pytest.raises(SourceProfileError):
        read_source("approved")
    remove_source("approved")
    assert not selected.directory.exists()


def test_interrupted_enrollment_cleans_only_files_created_by_that_attempt(inputs, monkeypatch):
    import siteops.source_profiles as profiles

    storage, policy_file, root_file, _ = inputs
    original = profiles.write_new
    calls = 0

    def fail_after_first_file(path, data):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("controlled write failure")
        original(path, data)

    monkeypatch.setattr(profiles, "write_new", fail_after_first_file)
    with pytest.raises(SourceProfileError, match="could not be recorded"):
        enroll_source("approved", "github:example/content", policy_file, root_file)
    assert not (storage / "approved").exists()
    assert policy_file.exists() and root_file.exists()


def test_enrolling_a_different_publisher_policy_cannot_replace_an_existing_source(inputs):
    _, policy_file, root_file, policy = inputs
    selected = enroll_source("approved", "github:example/content", policy_file, root_file)
    previous = selected.policy.read_bytes()
    policy["provider"]["sourceRef"] = "refs/heads/other"
    policy_file.write_text(json.dumps(policy), encoding="utf-8")
    with pytest.raises(SourceProfileError, match="differs"):
        enroll_source("approved", "github:example/content", policy_file, root_file)
    assert selected.policy.read_bytes() == previous


def test_cli_help_keeps_approved_source_explicit():
    env = {**os.environ, "SITEOPS_REDACT_OUTPUT": "0"}
    result = subprocess.run(
        [sys.executable, "-m", "siteops", "--help"], cwd=ROOT, env=env,
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "--approved-source" in result.stdout
    assert "source" in result.stdout


def test_cli_enrolls_inspects_and_refuses_a_different_project_source(tmp_path):
    root = INDEPENDENT_ROOT
    policy = {
        "apiVersion": "siteops/v1alpha1", "kind": "ArtifactVerificationPolicy",
        "id": "approved-content", "version": 1,
        "validUntil": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        "trustedRootSha256": hashlib.sha256(root).hexdigest(),
        "provider": {
            "kind": "github-attestation/v1", "repository": "example/content",
            "sourceRef": "refs/heads/main",
            "signerWorkflow": ".github/workflows/_workspace-distribution.yaml",
            "builderWorkflow": ".github/workflows/release.yaml",
            "runnerEnvironment": "self-hosted",
        },
    }
    policy_file, root_file = tmp_path / "policy.json", tmp_path / "root.jsonl"
    policy_file.write_text(json.dumps(policy), encoding="utf-8")
    root_file.write_bytes(root)
    env = {
        **os.environ, "SITEOPS_REDACT_OUTPUT": "0",
        "SITEOPS_CACHE_DIR": str(tmp_path / "cache"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "LOCALAPPDATA": str(tmp_path / "config"),
    }

    def invoke(*arguments):
        return subprocess.run(
            [sys.executable, "-m", "siteops", *map(str, arguments)],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20,
        )

    enrolled = invoke(
        "--trust-policy", policy_file, "--trusted-root", root_file,
        "source", "enroll", "approved", "--source", "github:example/content",
    )
    assert enrolled.returncode == 0, enrolled.stderr
    shown = invoke("source", "show", "approved").stdout
    assert "github:example/content" in shown
    assert "Signing workflow: .github/workflows/_workspace-distribution.yaml" in shown
    assert "Runner: self-hosted" in shown and "Valid until:" in shown
    assert invoke("source", "list").stdout.strip() == "approved"
    mismatch = invoke(
        "--approved-source", "approved", "project", "pin", tmp_path / "factory",
        "--source", "github:other/content", "--release", "v1",
    )
    assert mismatch.returncode != 0
    assert "does not match" in mismatch.stderr
    assert not (tmp_path / "factory").exists()
    assert invoke("source", "remove", "approved").returncode == 0
    assert invoke("source", "list").stdout.strip() == "No approved sources. Run `siteops source enroll NAME` to add one."


def test_project_pin_uses_the_explicit_approved_source_without_network(
    inputs, tmp_path, monkeypatch, capsys,
):
    _, policy_file, root_file, _ = inputs
    enroll_source("approved", "github:example/content", policy_file, root_file)
    selected = make_source(
        tmp_path, provider="github-release/v1", reference="github:example/content",
    ).source
    import siteops.github_workspace_acquisition as acquisition

    fake = SimpleNamespace(acquire=lambda *_, **__: SimpleNamespace(resolved=selected))
    monkeypatch.setattr(acquisition, "GitHubWorkspaceAcquirer", lambda *_, **__: fake)
    monkeypatch.setenv("SITEOPS_CACHE_DIR", str(tmp_path / "other-cache"))
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
    project = tmp_path / "factory"
    monkeypatch.setattr(sys, "argv", [
        "siteops", "--approved-source", "approved", "project", "pin",
        str(project), "--release", "release-7",
    ])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 0, capsys.readouterr().err
    from siteops.project import read_pin

    assert read_pin(project).pin.selection == selected
    assert "Source: github:example/content" in capsys.readouterr().out


def test_source_enroll_does_not_copy_approval_from_the_package_cache(
    inputs, tmp_path, monkeypatch, capsys,
):
    storage, policy_file, root_file, _ = inputs
    cache = tmp_path / "package-cache"
    cache.mkdir()
    inside = cache / "policy.json"
    inside.write_bytes(policy_file.read_bytes())
    monkeypatch.setenv("SITEOPS_CACHE_DIR", str(cache))
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
    monkeypatch.setattr(sys, "argv", [
        "siteops", "--trust-policy", str(inside), "--trusted-root", str(root_file),
        "source", "enroll", "approved", "--source", "github:example/content",
    ])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 1
    assert "outside the content cache" in capsys.readouterr().err
    assert not storage.exists()


@pytest.mark.parametrize("redacted", [False, True])
def test_source_enroll_and_remove_have_private_safe_success(
    inputs, monkeypatch, capsys, redacted,
):
    storage, policy_file, root_file, _ = inputs
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1" if redacted else "0")
    monkeypatch.setattr(sys, "argv", [
        "siteops", "--trust-policy", str(policy_file), "--trusted-root", str(root_file),
        "source", "enroll", "private-name", "--source", "github:example/content",
    ])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    output = capsys.readouterr()
    assert stopped.value.code == 0, output.err
    assert read_source("private-name").reference == "github:example/content"
    if redacted:
        assert output.out.strip() == "Approved source enrolled."
        assert "private-name" not in output.out + output.err
        assert "example/content" not in output.out + output.err
    else:
        assert "private-name" in output.out and "github:example/content" in output.out

    monkeypatch.setattr(sys, "argv", ["siteops", "source", "remove", "private-name"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    output = capsys.readouterr()
    assert stopped.value.code == 0, output.err
    assert not (storage / "private-name").exists()
    assert "private-name" not in output.out if redacted else "private-name" in output.out


def test_redacted_source_inspection_and_invalid_enrollment_are_safe(
    inputs, monkeypatch, capsys,
):
    storage, policy_file, root_file, _ = inputs
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
    for command in (("list",), ("show", "private-name")):
        monkeypatch.setattr(sys, "argv", ["siteops", "source", *command])
        with pytest.raises(SystemExit) as stopped:
            cli.main()
        output = capsys.readouterr()
        assert stopped.value.code == 1
        assert "private-name" not in output.out + output.err

    monkeypatch.setattr(sys, "argv", [
        "siteops", "--trust-policy", str(policy_file), "--trusted-root", str(root_file),
        "source", "enroll", "private-name", "--source", "github:private-rejected/content",
    ])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    output = capsys.readouterr()
    assert stopped.value.code == 1
    assert "private-name" not in output.out + output.err
    assert "private-rejected" not in output.out + output.err
    assert not storage.exists()

def _standard_root(monkeypatch, *roots: bytes) -> None:
    import siteops.source_profiles as profiles

    supplied = iter(roots)
    monkeypatch.setattr(profiles, "fetch_trusted_root", lambda: next(supplied))


def test_standard_enrollment_approves_main_branch_releases_and_renews(inputs, monkeypatch):
    from siteops.source_profiles import OFFICIAL_SOURCE, enroll_standard_source

    _standard_root(monkeypatch, ROOT_ONE, ROOT_TWO)
    first = enroll_standard_source("core")
    assert first.reference == OFFICIAL_SOURCE == "github:Azure/digital-ops-scale-kit"
    policy = json.loads(first.policy.read_text(encoding="utf-8"))
    assert policy["provider"] == {
        "kind": "github-attestation/v1", "repository": "Azure/digital-ops-scale-kit",
        "sourceRef": "refs/heads/main",
        "signerWorkflow": ".github/workflows/_workspace-distribution.yaml",
        "builderWorkflow": ".github/workflows/release.yaml", "runnerEnvironment": "self-hosted",
    }
    remaining = datetime.fromisoformat(policy["validUntil"]) - datetime.now(timezone.utc)
    assert timedelta(days=29) < remaining <= timedelta(days=30)
    assert first.trusted_root.read_bytes() == ROOT_ONE

    renewed = enroll_standard_source("core")
    assert renewed.trusted_root.read_bytes() == ROOT_TWO
    assert renewed.root_sha256 != first.root_sha256
    assert list_sources() == ("core",)


REVISION = "a" * 40
OFFICIAL_URI = "https://github.com/Azure/digital-ops-scale-kit"


def changed_certificate(**fields):
    document = json.loads(release_evidence(REVISION))
    document["matches"][0]["certificate"].update(fields)
    return json.dumps(document).encode()


def without_certificate_field(name):
    document = json.loads(release_evidence(REVISION))
    del document["matches"][0]["certificate"][name]
    return json.dumps(document).encode()


CI_WORKFLOW = f"{OFFICIAL_URI}/.github/workflows/ci.yaml@refs/heads/main"
CI_SIGNER = changed_certificate(subjectAlternativeName=CI_WORKFLOW)
GITHUB = "github-release/v1"
SIGNER = ".github/workflows/_workspace-distribution.yaml"
OTHER_CASE_REPOSITORY = "https://GitHub.com/azure/Digital-Ops-Scale-Kit"


@pytest.mark.parametrize(("provider", "reference", "evidence", "official"), [
    (GITHUB, OFFICIAL_SOURCE, release_evidence(REVISION), True),
    (GITHUB, OFFICIAL_SOURCE, changed_certificate(sourceRepositoryURI="https://github.com/contoso/kit"), False),
    (GITHUB, OFFICIAL_SOURCE, changed_certificate(sourceRepositoryRef="refs/heads/feature"), False),
    (GITHUB, OFFICIAL_SOURCE, changed_certificate(sourceRepositoryDigest="b" * 40), False),
    (GITHUB, OFFICIAL_SOURCE, CI_SIGNER, False),
    (GITHUB, OFFICIAL_SOURCE, changed_certificate(buildConfigURI=CI_WORKFLOW), False),
    (GITHUB, OFFICIAL_SOURCE, json.dumps({"matches": [
        *json.loads(release_evidence(REVISION))["matches"], *json.loads(CI_SIGNER)["matches"],
    ]}).encode(), False),
    (GITHUB, OFFICIAL_SOURCE, b'{"matches": []}', False),
    (GITHUB, OFFICIAL_SOURCE, b"{}", False),
    (GITHUB, OFFICIAL_SOURCE, b"not evidence", False),
    (GITHUB, "github:contoso/content", release_evidence(REVISION, repository="contoso/content"), False),
    (GITHUB, "github:contoso/content", release_evidence(REVISION), False),
    ("example-registry/v1", OFFICIAL_SOURCE, release_evidence(REVISION), False),
    (GITHUB, "github:azure/DIGITAL-ops-scale-kit", changed_certificate(
        sourceRepositoryURI=OTHER_CASE_REPOSITORY,
        subjectAlternativeName=f"{OTHER_CASE_REPOSITORY.upper()}/{SIGNER}@refs/heads/main",
        buildConfigURI=f"{OTHER_CASE_REPOSITORY.lower()}/.github/workflows/release.yaml@refs/heads/main",
    ), True),
    (GITHUB, OFFICIAL_SOURCE, changed_certificate(sourceRepositoryRef="refs/heads/Main"), False),
    (GITHUB, OFFICIAL_SOURCE, changed_certificate(sourceRepositoryDigest="A" * 40), False),
    (GITHUB, OFFICIAL_SOURCE, changed_certificate(
        subjectAlternativeName=f"{OFFICIAL_URI}/.github/workflows/_Workspace-distribution.yaml@refs/heads/main",
    ), False),
    (GITHUB, OFFICIAL_SOURCE, changed_certificate(
        subjectAlternativeName=f"{OFFICIAL_URI}/{SIGNER}@refs/heads/MAIN",
    ), False),
    (GITHUB, OFFICIAL_SOURCE, changed_certificate(
        buildConfigURI=f"{OFFICIAL_URI}/.github/Workflows/release.yaml@refs/heads/main",
    ), False),
    (GITHUB, OFFICIAL_SOURCE, changed_certificate(runnerEnvironment="github-hosted"), False),
    (GITHUB, OFFICIAL_SOURCE, without_certificate_field("runnerEnvironment"), False),
], ids=[
    "official-release", "other-repository", "other-branch", "other-revision", "other-signer",
    "other-builder", "one-other-match", "no-matches", "no-evidence", "unreadable", "third-party",
    "third-party-claims-official", "other-provider", "repository-case", "ref-case", "revision-case",
    "signer-path-case", "signer-ref-case", "builder-path-case", "github-hosted-runner", "no-runner",
])
def test_only_the_official_release_workflows_identify_an_official_package(
    tmp_path, provider, reference, evidence, official,
):
    selected = make_source(tmp_path, provider=provider, reference=reference, revision=REVISION).source
    assert is_official_release(selected, SimpleNamespace(evidence_json=evidence)) is official


def test_source_enroll_renews_an_existing_name_with_its_enrolled_publisher(inputs, monkeypatch, capsys):
    _standard_root(monkeypatch, ROOT_ONE, ROOT_TWO, ROOT_TWO)
    for argv, expected in (
        (["siteops", "source", "enroll", "fork", "--source", "github:example/content"],
         "Approved source fork: github:example/content.\nValid until:"),
        (["siteops", "source", "enroll", "fork"],
         "Renewed approved source fork: github:example/content.\nTrusted root: updated.\n"),
        (["siteops", "source", "enroll", "fork"],
         "Renewed approved source fork: github:example/content.\nTrusted root: unchanged.\n"),
    ):
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as stopped:
            cli.main()
        output = capsys.readouterr()
        assert stopped.value.code == 0, output.err
        assert expected in output.out
    assert read_source("fork").trusted_root.read_bytes() == ROOT_TWO


@pytest.mark.parametrize("redacted", [False, True])
def test_reenrolling_a_custom_policy_says_the_existing_approval_is_kept(
    inputs, tmp_path, monkeypatch, capsys, redacted,
):
    _, policy_file, root_file, _ = inputs
    enroll_source("custom", "github:example/content", policy_file, root_file)
    newer = tmp_path / "newer-policy.json"
    document = json.loads(policy_file.read_text(encoding="utf-8"))
    document["validUntil"] = (datetime.now(timezone.utc) + timedelta(days=60)).isoformat()
    newer.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1" if redacted else "0")
    for supplied, note in ((policy_file, False), (newer, True)):
        monkeypatch.setattr(sys, "argv", [
            "siteops", "--trust-policy", str(supplied), "--trusted-root", str(root_file),
            "source", "enroll", "custom", "--source", "github:example/content",
        ])
        with pytest.raises(SystemExit) as stopped:
            cli.main()
        output = capsys.readouterr()
        assert stopped.value.code == 0, output.err
        if redacted:
            assert output.out.startswith("Approved source unchanged.\n")
            assert "custom" not in output.out
        else:
            assert "Approved source custom is already enrolled for github:example/content. " \
                   "The existing approval is unchanged." in output.out
        assert ("The supplied policy was not applied." in output.out) is note
    assert read_source("custom").policy.read_bytes() == policy_file.read_bytes()


def test_source_list_names_the_enroll_command_when_empty(inputs, monkeypatch, capsys):
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
    monkeypatch.setattr(sys, "argv", ["siteops", "source", "list"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 0
    assert capsys.readouterr().out == "No approved sources. Run `siteops source enroll NAME` to add one.\n"


@pytest.mark.parametrize("redacted", [False, True])
def test_missing_approved_source_names_the_source_and_the_fix(inputs, monkeypatch, capsys, redacted):
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1" if redacted else "0")
    for arguments, private in (
        (["plan", "aio-install", "--source", "official@v1", "--input", "cluster=x"],
         "Approved source 'official' is not enrolled. Run `siteops source enroll official`."),
        (["source", "remove", "official"],
         "Approved source 'official' is not enrolled. Run `siteops source list`"),
    ):
        monkeypatch.setattr(sys, "argv", ["siteops", *arguments])
        with pytest.raises(SystemExit) as stopped:
            cli.main()
        error = capsys.readouterr().err
        assert stopped.value.code == 1
        assert error.startswith("Error: ")
        assert (private in error) is not redacted
        assert ("official" in error) is not redacted


@pytest.mark.parametrize("failure", ["write", "swap"])
def test_failed_standard_renewal_keeps_the_previous_approval(inputs, monkeypatch, failure):
    import siteops.source_profiles as profiles
    from siteops.source_profiles import enroll_standard_source

    storage, _, _, _ = inputs
    _standard_root(monkeypatch, ROOT_ONE, ROOT_TWO)
    first = enroll_standard_source("core")
    before = (first.policy.read_bytes(), first.trusted_root.read_bytes())
    if failure == "write":
        original, calls = profiles.write_new, 0

        def fail_in_record(path, data):
            nonlocal calls
            calls += 1
            if calls == 4:
                raise OSError("controlled write failure")
            original(path, data)

        monkeypatch.setattr(profiles, "write_new", fail_in_record)
        restore = (profiles, "write_new", original)
    else:
        rename = os.rename

        def fail_swap(source, target):
            if Path(source).name == "new":
                raise OSError("controlled swap failure")
            rename(source, target)

        monkeypatch.setattr(profiles.os, "rename", fail_swap)
        restore = (profiles.os, "rename", rename)
    with pytest.raises(SourceProfileError, match="could not be"):
        enroll_standard_source("core")
    monkeypatch.setattr(*restore)
    kept = read_source("core")
    assert (kept.policy.read_bytes(), kept.trusted_root.read_bytes()) == before
    assert list_sources() == ("core",)
    assert not list(storage.parent.glob(".renew-*"))


def test_successful_standard_renewal_leaves_no_holding_directory(inputs, monkeypatch):
    from siteops.source_profiles import enroll_standard_source

    storage, _, _, _ = inputs
    _standard_root(monkeypatch, ROOT_ONE, ROOT_TWO)
    enroll_standard_source("core")
    assert read_source(enroll_standard_source("core").name).trusted_root.read_bytes() == ROOT_TWO
    assert sorted(path.name for path in storage.parent.iterdir()) == ["sources"]


@pytest.mark.skipif(os.name != "nt", reason="Windows access-control contract")
def test_windows_renewal_holding_directory_is_private_to_the_current_user(inputs, monkeypatch):
    import siteops.source_profiles as profiles
    from siteops.source_profiles import enroll_standard_source

    _standard_root(monkeypatch, ROOT_ONE, ROOT_TWO)
    enroll_standard_source("core")
    admitted = []
    check = profiles.check_private_node

    def record(path, *, directory):
        if path.name.startswith(".renew-"):
            admitted.append(owner_and_access(path))
        check(path, directory=directory)

    monkeypatch.setattr(profiles, "check_private_node", record)
    enroll_standard_source("core")
    assert admitted == [private_to(_private_nodes.current_sid(), directory=True)]


def test_standard_enrollment_never_replaces_different_trust(inputs, monkeypatch):
    from siteops.source_profiles import enroll_standard_source

    _, policy_file, root_file, _ = inputs
    enroll_source("approved", "github:example/content", policy_file, root_file)
    _standard_root(monkeypatch, ROOT_ONE, ROOT_ONE)
    for source in ("github:example/content", "github:other/content"):
        with pytest.raises(SourceProfileError, match="differs"):
            enroll_standard_source("approved", source)
    assert read_source("approved").policy.read_bytes() == policy_file.read_bytes()


def test_source_enroll_defaults_to_the_official_publisher_under_any_name(inputs, monkeypatch, capsys):
    storage, policy_file, _, _ = inputs
    _standard_root(monkeypatch, ROOT_ONE)
    monkeypatch.setattr(sys, "argv", ["siteops", "source", "enroll", "core"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    output = capsys.readouterr()
    assert stopped.value.code == 0, output.err
    assert "Approved source core: github:Azure/digital-ops-scale-kit." in output.out
    assert "Valid until:" in output.out
    assert (storage / "core").is_dir()

    monkeypatch.setattr(sys, "argv", [
        "siteops", "--trust-policy", str(policy_file), "source", "enroll", "other",
    ])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 1
    assert "Supply both --trust-policy and --trusted-root" in capsys.readouterr().err
    assert not (storage / "other").exists()


def _let_other_users_modify(path: Path) -> None:
    if os.name == "nt":
        subprocess.run(
            [str(Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"),
             str(path), "/grant", "*S-1-5-32-545:(M)"],
            check=True, capture_output=True, timeout=15,
        )
    else:
        path.chmod(0o757)


@pytest.mark.parametrize(
    "fault", ["exit", "empty", "oversized", "limits", "missing", "writable", *UNPARSED_ROOTS],
)
def test_failed_trusted_root_acquisition_changes_no_approval(inputs, tmp_path, monkeypatch, capsys, fault):
    """Standard enrollment records only a root the admitted GitHub CLI returned whole and parsed.

    The first enrollment, from output with one root per line as the GitHub CLI
    prints it, succeeds and leaves no staging. Each fault then refuses a renewal
    of that approval and a new name for the intended reason, changes no trust
    files and stages nothing.
    """
    import siteops.github_attestation as attestation
    from siteops.browse import BrowseError
    from siteops.github_source import UNTRUSTED_GH

    storage, _, _, _ = inputs
    tools = tmp_path / "tools"
    tools.mkdir()
    gh = tools / ("gh.exe" if os.name == "nt" else "gh")
    gh.write_bytes(b"fixture")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.setenv("PATHEXT", ".EXE")
    monkeypatch.setenv("SITEOPS_TEMP_DIR", str(tmp_path / "runtime"))
    replies = {
        "exit": (1, ROOT_TWO),
        "empty": (0, b" \n"),
        "oversized": (0, b"{" + b" " * attestation.MAX_EVIDENCE_BYTES + b"}"),
        "limits": BrowseError("github.timeout", "GitHub CLI read timed out."),
        **{shape: (0, root) for shape, root in UNPARSED_ROOTS.items()},
    }
    reason = {
        "limits": "The trusted-root snapshot could not be obtained within its limits.",
        "missing": "GitHub CLI 2.95 or newer is required for detached verification.",
        "writable": UNTRUSTED_GH,
        **dict.fromkeys(UNPARSED_ROOTS, UNPARSED_TRUSTED_ROOT),
    }.get(fault, "The GitHub trusted-root snapshot could not be obtained.")
    answers = iter([(0, ROOT_ONE + ROOT_TWO), *[replies.get(fault, (0, ROOT_TWO))] * 2])
    requests = []

    def run_gh(argv, *, timeout):
        requests.append(tuple(argv))
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer[0], answer[1], b""

    def enroll(name):
        monkeypatch.setattr(sys, "argv", ["siteops", "source", "enroll", name])
        with pytest.raises(SystemExit) as stopped:
            cli.main()
        return stopped.value.code, capsys.readouterr().err

    monkeypatch.setattr(attestation, "_run_gh", run_gh)
    assert enroll("core")[0] == 0
    kept = {path.name: path.read_bytes() for path in (storage / "core").iterdir()}
    runtime = tmp_path / "runtime"
    runtime.rmdir()
    if fault == "missing":
        gh.unlink()
    elif fault == "writable":
        _let_other_users_modify(gh)
    for name in ("core", "fresh"):
        code, error = enroll(name)
        assert code == 1 and reason in error
    assert {path.name: path.read_bytes() for path in (storage / "core").iterdir()} == kept
    assert [path.name for path in storage.iterdir()] == ["core"]
    assert not runtime.exists()
    assert set(requests) == {(str(gh.resolve()), "attestation", "trusted-root")}


@pytest.mark.parametrize("shape", sorted(UNPARSED_ROOTS))
def test_explicit_enrollment_records_only_sigstore_trusted_roots(inputs, tmp_path, monkeypatch, capsys, shape):
    """A policy that pins the hash of a root file does not make that file a trusted root.

    The GitHub CLI's output with one root per line enrolls. A file that is not
    JSON Lines of Sigstore trusted roots is refused for a new name and for the
    enrolled one, and changes no approval.
    """
    storage, _, _, policy = inputs

    def enroll(name: str, root: bytes) -> tuple[int, str]:
        root_file = tmp_path / f"{name}-root.jsonl"
        root_file.write_bytes(root)
        policy_file = tmp_path / f"{name}-policy.json"
        policy_file.write_text(
            json.dumps({**policy, "trustedRootSha256": hashlib.sha256(root).hexdigest()}),
            encoding="utf-8",
        )
        monkeypatch.setattr(sys, "argv", [
            "siteops", "--trust-policy", str(policy_file), "--trusted-root", str(root_file),
            "source", "enroll", name, "--source", "github:example/content",
        ])
        with pytest.raises(SystemExit) as stopped:
            cli.main()
        return stopped.value.code, capsys.readouterr().err

    assert enroll("approved", ROOT_ONE + ROOT_TWO) == (0, "")
    kept = {path.name: path.read_bytes() for path in (storage / "approved").iterdir()}
    for name in ("fresh", "approved"):
        assert enroll(name, UNPARSED_ROOTS[shape]) == (1, f"Error: {UNPARSED_TRUSTED_ROOT}\n")
    assert {path.name: path.read_bytes() for path in (storage / "approved").iterdir()} == kept
    assert [path.name for path in storage.iterdir()] == ["approved"]
