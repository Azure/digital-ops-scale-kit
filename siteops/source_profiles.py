# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Keep approved source trust outside projects and acquired packages."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from siteops.artifacts import ArtifactError, load_artifact_json, open_regular_file
from siteops.cache_filesystem import (
    check_cache_ancestors,
    check_private_node,
    make_private_directory,
)
from siteops.cache_layout import write_new
from siteops.github_attestation import (
    GitHubArtifactPolicy,
    check_trusted_root,
    fetch_trusted_root,
    load_github_policy,
)
from siteops.github_source import GitHubReference
from siteops.runtime import RuntimePaths, create_private_directory

if TYPE_CHECKING:
    from siteops.artifact_verification import ArtifactVerification
    from siteops.workspace_source import ResolvedWorkspaceSource

# The official Scale Kit publisher, used when enrollment names no other source.
OFFICIAL_SOURCE = "github:Azure/digital-ops-scale-kit"
_STANDARD_VALIDITY = timedelta(days=30)
_RELEASE_REF = "refs/heads/main"
_RELEASE_SIGNER = ".github/workflows/_workspace-distribution.yaml"
_RELEASE_BUILDER = ".github/workflows/release.yaml"
_RELEASE_RUNNER = "self-hosted"

_NAME = re.compile(r"[a-z][a-z0-9-]{0,39}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_PROFILE = "source.json"
_POLICY = "policy.json"
_ROOT = "trusted-root.jsonl"
_MAX_PROFILE = 16 * 1024
_MAX_POLICY = 256 * 1024
_MAX_ROOT = 2 * 1024 * 1024
logger = logging.getLogger(__name__)


class SourceProfileError(ArtifactError):
    def __init__(
        self, message: str, *, code: str = "source.profile-invalid", private_message: str | None = None,
    ):
        super().__init__(message, code=code)
        self.private_message = private_message


def _not_enrolled(name: str, *, removal: bool = False) -> SourceProfileError:
    if removal:
        return SourceProfileError(
            "The approved source is not enrolled. Run `siteops source list` to see enrolled names.",
            code="source.profile-missing",
            private_message=(
                f"Approved source '{name}' is not enrolled. "
                "Run `siteops source list` to see enrolled names."
            ),
        )
    return SourceProfileError(
        "The approved source is not enrolled. Run `siteops source enroll NAME`.",
        code="source.profile-missing",
        private_message=(
            f"Approved source '{name}' is not enrolled. Run `siteops source enroll {name}`. "
            "Add --source github:OWNER/REPO to enroll a publisher other than the official one."
        ),
    )


@dataclass(frozen=True)
class ApprovedSource:
    name: str
    provider: str
    reference: str
    policy_sha256: str
    root_sha256: str
    directory: Path

    @property
    def policy(self) -> Path:
        return self.directory / _POLICY

    @property
    def trusted_root(self) -> Path:
        return self.directory / _ROOT

    def document(self) -> dict:
        return {
            "apiVersion": "siteops.source/v1", "kind": "ApprovedSource",
            "name": self.name, "provider": self.provider, "reference": self.reference,
            "policySha256": self.policy_sha256, "trustedRootSha256": self.root_sha256,
        }


def source_root() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise SourceProfileError("The Windows user configuration location is unavailable.")
        path = Path(base)
    else:
        configured = os.environ.get("XDG_CONFIG_HOME")
        path = Path(configured) if configured else Path.home() / ".config"
    if not path.is_absolute():
        raise SourceProfileError("Choose an absolute user configuration location.")
    return path / "siteops" / "sources"


def _name(value: str) -> str:
    if not isinstance(value, str) or _NAME.fullmatch(value) is None:
        raise SourceProfileError("Source names must be lowercase letters, digits or hyphens.")
    return value


def _bytes(path: Path, limit: int) -> bytes:
    try:
        with open_regular_file(path) as stream:
            data = stream.read(limit + 1)
    except OSError:
        raise SourceProfileError("A source trust file could not be read.") from None
    if not data or len(data) > limit:
        raise SourceProfileError("A source trust file is empty or exceeds its byte limit.")
    return data


def _private_directory(path: Path) -> None:
    if path.exists() or path.is_symlink():
        check_private_node(path, directory=True)
        return
    if not path.parent.is_dir():
        _private_directory(path.parent)
    check_cache_ancestors(path)
    make_private_directory(path)


def _profile(name: str, value: dict, directory: Path) -> ApprovedSource:
    if (
        not isinstance(value, dict)
        or value.keys() != {
            "apiVersion", "kind", "name", "provider", "reference",
            "policySha256", "trustedRootSha256",
        }
        or value["apiVersion"] != "siteops.source/v1"
        or value["kind"] != "ApprovedSource" or value["name"] != name
        or value["provider"] != "github-release/v1"
        or not all(isinstance(value[field], str) and _DIGEST.fullmatch(value[field])
                   for field in ("policySha256", "trustedRootSha256"))
    ):
        raise SourceProfileError("The approved source record is invalid.")
    reference = GitHubReference.parse(value["reference"])
    if reference.ref is not None or value["reference"] != f"github:{reference.owner}/{reference.repository}":
        raise SourceProfileError("An approved source must identify one repository, not a release.")
    return ApprovedSource(
        name, value["provider"], value["reference"],
        value["policySha256"], value["trustedRootSha256"], directory,
    )


def read_source(name: str, *, require_valid: bool = True) -> ApprovedSource:
    name = _name(name)
    directory = source_root() / name
    if not directory.is_dir():
        raise _not_enrolled(name)
    check_cache_ancestors(directory)
    check_private_node(directory, directory=True)
    record = load_artifact_json(_bytes(directory / _PROFILE, _MAX_PROFILE),
                                limit=_MAX_PROFILE, label="Approved source")
    result = _profile(name, record, directory)
    policy_bytes = _bytes(result.policy, _MAX_POLICY)
    root_bytes = _bytes(result.trusted_root, _MAX_ROOT)
    if (
        hashlib.sha256(policy_bytes).hexdigest() != result.policy_sha256
        or hashlib.sha256(root_bytes).hexdigest() != result.root_sha256
    ):
        raise SourceProfileError("The approved source trust files changed.")
    policy = load_github_policy(result.policy)
    reference = GitHubReference.parse(result.reference)
    if (
        policy.repository.casefold() != f"{reference.owner}/{reference.repository}".casefold()
        or policy.trusted_root_sha256 != result.root_sha256
    ):
        raise SourceProfileError("The approved source policy does not match its enrollment.")
    if require_valid and policy.valid_until <= datetime.now(timezone.utc):
        renewal = (
            "Inspect it with `siteops source show {0}`. Renew a standard enrollment with "
            "`siteops source enroll {0}`. For a custom policy, remove the name and enroll it "
            "again with reviewed trust files."
        )
        raise SourceProfileError(
            "The approved source policy has expired. " + renewal.format("NAME"),
            code="source.profile-expired",
            private_message="The approved source policy has expired. " + renewal.format(name),
        )
    return result


def _checked_inputs(
    name: str, source: str, policy_file: Path, root_file: Path,
) -> tuple[str, str, GitHubArtifactPolicy, bytes, bytes]:
    name = _name(name)
    reference = GitHubReference.parse(source)
    if reference.ref is not None:
        raise SourceProfileError("Enroll the source repository, not a release.")
    policy = load_github_policy(policy_file)
    policy_bytes = _bytes(policy_file, _MAX_POLICY)
    root_bytes = _bytes(root_file, _MAX_ROOT)
    if (
        policy.repository.casefold() != f"{reference.owner}/{reference.repository}".casefold()
        or policy.trusted_root_sha256 != hashlib.sha256(root_bytes).hexdigest()
        or policy.valid_until <= datetime.now(timezone.utc)
    ):
        raise SourceProfileError("The source, policy and trusted root do not agree.")
    check_trusted_root(root_bytes)
    return name, f"github:{reference.owner}/{reference.repository}", policy, policy_bytes, root_bytes


def _discard(directory: Path) -> None:
    """Remove a record directory holding only the files an enrollment writes."""
    failed = False
    for path in (directory / _PROFILE, directory / _ROOT, directory / _POLICY):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            failed = True
    try:
        directory.rmdir()
    except FileNotFoundError:
        pass
    except OSError:
        failed = True
    if failed:
        logger.warning("Approved source enrollment cleanup could not be completed.")


def _write_record(directory: Path, name: str, reference: str, policy_bytes: bytes, root_bytes: bytes) -> None:
    try:
        make_private_directory(directory)
    except FileExistsError:
        raise SourceProfileError("The approved source already exists. Inspect it before changing trust.") from None
    result = ApprovedSource(
        name, "github-release/v1", reference,
        hashlib.sha256(policy_bytes).hexdigest(), hashlib.sha256(root_bytes).hexdigest(), directory,
    )
    try:
        write_new(result.policy, policy_bytes)
        write_new(result.trusted_root, root_bytes)
        write_new(directory / _PROFILE, (json.dumps(result.document(), sort_keys=True) + "\n").encode("utf-8"))
    except (OSError, ArtifactError):
        _discard(directory)
        raise SourceProfileError("The approved source could not be recorded.") from None


def enroll_source(name: str, source: str, policy_file: Path, root_file: Path) -> ApprovedSource:
    name, reference, policy, policy_bytes, root_bytes = _checked_inputs(name, source, policy_file, root_file)
    root_sha = hashlib.sha256(root_bytes).hexdigest()
    root = source_root()
    directory = root / name
    if directory.exists() or directory.is_symlink():
        existing = read_source(name)
        previous = load_github_policy(existing.policy)
        # Repeat bootstrap extends the proposed expiry. Retain the existing approval
        # without accepting changed trust or silently ignoring a shorter validity.
        if (
            existing.reference.casefold() != reference.casefold()
            or existing.root_sha256 != root_sha
            or policy.valid_until < previous.valid_until
            or (previous.policy_id, previous.version, previous.repository, previous.source_ref,
                previous.signer_workflow, previous.builder_workflow, previous.runner_environment)
            != (policy.policy_id, policy.version, policy.repository, policy.source_ref,
                policy.signer_workflow, policy.builder_workflow, policy.runner_environment)
        ):
            raise SourceProfileError(
                "The existing source approval differs. Remove it before enrolling changed trust."
            )
        return existing
    _private_directory(root.parent)
    _private_directory(root)
    check_cache_ancestors(directory)
    _write_record(directory, name, reference, policy_bytes, root_bytes)
    try:
        return read_source(name)
    except (OSError, ArtifactError):
        _discard(directory)
        raise SourceProfileError("The approved source could not be recorded.") from None


def _replace_source(name: str, source: str, policy_file: Path, root_file: Path) -> ApprovedSource:
    """Swap in a renewed approval. The previous record stays usable until the new one is complete."""
    name, reference, _, policy_bytes, root_bytes = _checked_inputs(name, source, policy_file, root_file)
    root = source_root()
    current = root / name
    check_cache_ancestors(current)
    check_private_node(current, directory=True)
    holding = root.parent / f".renew-{name}-{uuid.uuid4().hex}"
    make_private_directory(holding)
    try:
        check_private_node(holding, directory=True)
        fresh, previous = holding / "new", holding / "previous"
        _write_record(fresh, name, reference, policy_bytes, root_bytes)
        os.rename(current, previous)
        try:
            os.rename(fresh, current)
        except OSError:
            os.rename(previous, current)
            raise SourceProfileError("The approved source could not be renewed. The previous enrollment remains in effect.") from None
        try:
            renewed = read_source(name)
        except (OSError, ArtifactError):
            _discard(current)
            os.rename(previous, current)
            raise SourceProfileError("The approved source could not be renewed. The previous enrollment remains in effect.") from None
        _discard(previous)
        return renewed
    except OSError:
        raise SourceProfileError(
            "The approved source could not be renewed. Inspect it with `siteops source show NAME`.",
            private_message=f"The approved source could not be renewed. Inspect it with `siteops source show {name}`.",
        ) from None
    finally:
        if (holding / "new").exists():
            _discard(holding / "new")
        try:
            holding.rmdir()
        except OSError:
            logger.warning("Approved source renewal left a private holding directory for inspection.")


def standard_release_policy(repository: str, trusted_root_sha256: str) -> bytes:
    """Accept only releases built from the publisher's main branch by its release workflows."""
    document = {
        "apiVersion": "siteops/v1alpha1",
        "kind": "ArtifactVerificationPolicy",
        "id": "approved-source",
        "version": 1,
        "validUntil": (datetime.now(timezone.utc) + _STANDARD_VALIDITY).isoformat(),
        "trustedRootSha256": trusted_root_sha256,
        "provider": {
            "kind": "github-attestation/v1",
            "repository": repository,
            "sourceRef": _RELEASE_REF,
            "signerWorkflow": _RELEASE_SIGNER,
            "builderWorkflow": _RELEASE_BUILDER,
            "runnerEnvironment": _RELEASE_RUNNER,
        },
    }
    return (json.dumps(document, sort_keys=True) + "\n").encode("utf-8")


def is_official_release(source: ResolvedWorkspaceSource, verification: ArtifactVerification) -> bool:
    """Return whether verified evidence shows that the official release workflows built a package.

    The source must be the official publisher. Every certificate the verifier
    accepted must name its repository, release signer and builder on main, the
    runner environment of its release policy, and the selected revision. A
    custom policy that admits other workflows or runners of the same
    repository does not qualify.
    """
    if (
        source.source.provider != "github-release/v1"
        or source.source.reference.casefold() != OFFICIAL_SOURCE.casefold()
    ):
        return False
    repository = "https://github.com/" + OFFICIAL_SOURCE.removeprefix("github:")
    # The host and repository identity ignore case. Refs, workflow paths, the
    # runner environment and the revision must match exactly.
    in_repository = {
        "sourceRepositoryURI": "",
        "subjectAlternativeName": f"/{_RELEASE_SIGNER}@{_RELEASE_REF}",
        "buildConfigURI": f"/{_RELEASE_BUILDER}@{_RELEASE_REF}",
    }
    exact = {
        "sourceRepositoryRef": _RELEASE_REF,
        "sourceRepositoryDigest": source.source.revision,
        "runnerEnvironment": _RELEASE_RUNNER,
    }

    def released(certificate: object) -> bool:
        return isinstance(certificate, dict) and all(
            isinstance(certificate.get(key), str)
            and certificate[key][:len(repository)].casefold() == repository.casefold()
            and certificate[key][len(repository):] == path
            for key, path in in_repository.items()
        ) and all(certificate.get(key) == value for key, value in exact.items())

    try:
        matches = json.loads(verification.evidence_json)["matches"]
    except (KeyError, TypeError, ValueError):
        return False
    return isinstance(matches, list) and bool(matches) and all(
        isinstance(match, dict) and released(match.get("certificate")) for match in matches
    )


def _identity(policy: GitHubArtifactPolicy) -> tuple:
    return (policy.policy_id, policy.version, policy.repository.casefold(), policy.source_ref,
            policy.signer_workflow, policy.builder_workflow, policy.runner_environment)


def existing_source(name: str) -> ApprovedSource | None:
    """Read an enrolled approval without requiring current validity, or None when absent.

    Enrollment renews an existing name with this record's publisher. New names
    use the official one.
    """
    directory = source_root() / _name(name)
    if directory.exists() or directory.is_symlink():
        return read_source(name, require_valid=False)
    return None


def enroll_standard_source(name: str, source: str = OFFICIAL_SOURCE) -> ApprovedSource:
    """Enroll, or renew, a publisher's standard release policy with the current trusted root.

    Renewal replaces an approval only when its publisher identity is unchanged.
    """
    name = _name(name)
    reference = GitHubReference.parse(source)
    if reference.ref is not None:
        raise SourceProfileError("Enroll the source repository, not a release.")
    repository = f"{reference.owner}/{reference.repository}"
    root_bytes = fetch_trusted_root()
    staging = create_private_directory(RuntimePaths.resolve().temp_root, prefix="siteops-enroll-")
    try:
        policy_file, root_file = staging / _POLICY, staging / _ROOT
        write_new(policy_file, standard_release_policy(repository, hashlib.sha256(root_bytes).hexdigest()))
        write_new(root_file, root_bytes)
        directory = source_root() / name
        if directory.exists() or directory.is_symlink():
            existing = read_source(name, require_valid=False)
            if (
                existing.reference.casefold() != f"github:{repository}".casefold()
                or _identity(load_github_policy(existing.policy)) != _identity(load_github_policy(policy_file))
            ):
                raise SourceProfileError(
                    "The existing source approval differs. Remove it before enrolling changed trust."
                )
            return _replace_source(name, source, policy_file, root_file)
        return enroll_source(name, source, policy_file, root_file)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def list_sources() -> tuple[str, ...]:
    root = source_root()
    if not root.exists():
        return ()
    check_private_node(root, directory=True)
    names = []
    for directory in root.iterdir():
        names.append(read_source(directory.name, require_valid=False).name)
    return tuple(sorted(names))


def sources_for(reference: str) -> tuple[str, ...]:
    """Name the readable approvals enrolled for one publisher repository."""
    root = source_root()
    if not root.is_dir():
        return ()
    names = []
    for directory in sorted(root.iterdir()):
        try:
            source = read_source(directory.name, require_valid=False)
        except (ArtifactError, OSError):
            continue
        if source.reference.casefold() == reference.casefold():
            names.append(source.name)
    return tuple(names)


def remove_source(name: str) -> None:
    directory = source_root() / _name(name)
    if not directory.is_dir():
        raise _not_enrolled(name, removal=True)
    check_cache_ancestors(directory)
    check_private_node(directory, directory=True)
    if {path.name for path in directory.iterdir()} != {_PROFILE, _POLICY, _ROOT}:
        raise SourceProfileError("The source directory contains other files. Inspect it before removal.")
    for path in (directory / _PROFILE, directory / _POLICY, directory / _ROOT):
        check_private_node(path, directory=False)
    for path in (directory / _PROFILE, directory / _POLICY, directory / _ROOT):
        path.unlink()
    directory.rmdir()
