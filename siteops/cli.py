# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Command-line interface for Azure Site Ops.

Commands:
    browse   - Discover and inspect manifests
    inputs   - Inspect typed inputs for a manifest
    sites    - Inspect Sites as plain text, YAML, or JSON
    validate - Validate manifest structure and references
    plan     - Prepare and preflight a deployment plan
    deploy   - Deploy a manifest to its Sites
    project  - Pin or show a project's published release
    source   - Enroll, inspect or remove approved sources
    index    - Build a public content index (for content authors)
    cache    - Inspect or remove cached content

Global options precede the command. `-v/--verbose` enables debug logging.
"""

import _thread
import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from types import FrameType
from typing import Any, Callable

import yaml

from siteops import __version__, process_supervision, terminal
from siteops.arm_resources import ArmResourceError, new_arm_reader
from siteops.artifacts import ArtifactError
from siteops.browse import (
    BrowseError,
    BrowseResult,
    BrowseSource,
    ContentReader,
    inspect_content,
    validate_browse_options,
)
from siteops.browse_output import render_browse_plain, serialize_browse_json
from siteops.command_context import (
    CommandContext,
    CommandOptionError,
    acquire_release,
    open_command_context,
    require_trust_inputs,
    resolve_source_request,
)
from siteops.composition import CompositionError, report_composition_error
from siteops.diagnostics import (
    EXECUTION_SETTING_INVALID,
    PARAMETER_PATH_RENAMED,
    SITE_PATH_RENAMED,
    SOURCE_UNAVAILABLE,
    ContentDiagnostic,
    ContentError,
    ValidationResult,
    WarningRecorder,
    diagnostic_from_error,
    is_source_code,
    recording_warnings,
    render_diagnostics,
    warning_code,
    warning_site,
)
from siteops.executor import ExecutionSettingError
from siteops.guided_inputs import (
    GuidedInputError,
    InputContract,
    ResourceInputError,
    load_contract,
    load_direct_site,
    write_yaml_exclusive,
)
from siteops.manifest_selection import (
    ManifestSelectionError,
    explicit_manifest_reference,
    is_explicit_manifest_path,
    nearest_manifest,
    select_manifest_path,
)
from siteops.models import (
    MultipleSubscriptionSitesError,
    NoTargetingError,
    ParameterSelectionError,
    SelectorParseError,
    Site,
    _merge_selector_strings,
    parse_selector,
)
from siteops.orchestrator import Orchestrator
from siteops.planning import (
    DiagnosticSeverity,
    PlanBuildResult,
    PlanDiagnostic,
    PlanIntent,
    PlanNotExecutableError,
    PlanProjection,
    PlanStatus,
    content_plan_diagnostic,
    render_plain_plan,
    serialize_plan_json,
)
from siteops.project import (
    PIN_NAME,
    ProjectError,
    WorkspacePin,
    pin_exists,
    project_root,
    read_pin,
    require_separate_cache,
    write_pin,
)
from siteops.reporting import (
    TextProgressReporter,
    _wrap,
    render_plain_run,
    render_plain_validation,
    serialize_run_json,
    serialize_validation_json,
)
from siteops.results import (
    ProgressEvent,
    ProgressEventKind,
    ProgressPhase,
    RunResult,
    preparation_failure_result,
)
from siteops.sanitize import (
    is_redaction_enabled,
    report_parameter_selection_error,
    report_site_load_error,
)
from siteops.source_profiles import is_official_release
from siteops.terminal import sanitize as _content_text
from siteops.user_agent import azure_cli_run
from siteops.workspace_package import MaterializedPackageBinding


def setup_logging(verbose: bool = False) -> None:
    """Configure logging based on verbosity level."""
    level = logging.DEBUG if verbose else logging.INFO
    root = logging.getLogger()
    configured = not root.handlers
    logging.basicConfig(
        level=level,
        format="%(message)s",
    )
    if configured:
        for handler in root.handlers:
            handler.addFilter(_StderrWarnings())
    if not verbose:
        logging.getLogger("siteops.executor").setLevel(logging.WARNING)


# Registered warnings whose identical text stderr prints once per command, however many Sites share it.
_ONCE_PER_COMMAND = frozenset({SITE_PATH_RENAMED, PARAMETER_PATH_RENAMED})
_HELD_WARNINGS: list["_PlanWarnings"] = []


class _StderrWarnings(logging.Filter):
    """Decide which registered warnings the stderr handler prints.

    While a plain plan collects the warnings to show them itself, stderr
    prints none. A renamed-setting warning that several Sites share prints
    once, while the JSON result still counts each Site.
    """

    def __init__(self) -> None:
        super().__init__()
        self._printed: set[str] = set()
        self._lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        code = warning_code(record)
        if code is None:
            return True
        if _HELD_WARNINGS:
            return False
        if code in _ONCE_PER_COMMAND:
            message = record.getMessage()
            with self._lock:
                if message in self._printed:
                    return False
                self._printed.add(message)
        return True


class _PlanWarnings(logging.Handler):
    """Registered warnings logged while a plain plan is prepared, for the plan to show."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.records: list[logging.LogRecord] = []
        self.shown = 0

    def emit(self, record: logging.LogRecord) -> None:
        if warning_code(record) is not None:
            self.records.append(record)

    def lines(self) -> tuple[tuple[str, int], ...]:
        """Return each distinct warning once, in the order first logged, with the number of Sites it names."""
        with self.lock:
            records = list(self.records)
        self.shown = len(records)
        sites: dict[str, set[str]] = {}
        for record in records:
            named = sites.setdefault(record.getMessage(), set())
            site = warning_site(record)
            if site is not None:
                named.add(site)
        return tuple((message, len(named)) for message, named in sites.items())


@contextmanager
def _plan_warnings(active: bool) -> Iterator[_PlanWarnings | None]:
    """Hold registered warnings back from stderr while a plain plan is prepared, so the plan shows them.

    Warnings that no plan showed print to stderr when the block exits.
    """
    if not active:
        yield None
        return
    collector = _PlanWarnings()
    logger = logging.getLogger("siteops")
    logger.addHandler(collector)
    _HELD_WARNINGS.append(collector)
    try:
        yield collector
    finally:
        _HELD_WARNINGS.remove(collector)
        logger.removeHandler(collector)
        unshown = collector.records[collector.shown:]
        for handler in logging.getLogger().handlers:
            if any(isinstance(item, _StderrWarnings) for item in handler.filters):
                for record in unshown:
                    handler.handle(record)


@dataclass
class _CommandOutput:
    """What the running command has recorded and written, for its JSON result."""

    warnings: WarningRecorder
    document_written: bool = False
    execution_started: bool = False


_COMMAND_OUTPUT: ContextVar[_CommandOutput | None] = ContextVar("siteops_command_output", default=None)
# Commands whose JSON output is a typed result document.
_RESULT_COMMANDS = frozenset({"validate", "plan", "deploy"})


@contextmanager
def _recording_command_output() -> Iterator[None]:
    """Record registered warnings and the progress of the running command's JSON result."""
    with recording_warnings() as recorder:
        token = _COMMAND_OUTPUT.set(_CommandOutput(recorder))
        try:
            yield
        finally:
            _COMMAND_OUTPUT.reset(token)


def _command_warnings() -> list[dict[str, Any]]:
    output = _COMMAND_OUTPUT.get()
    return output.warnings.documents() if output is not None else []


def _record_command_output(*, document_written: bool = False, execution_started: bool = False) -> None:
    output = _COMMAND_OUTPUT.get()
    if output is not None:
        output.document_written |= document_written
        output.execution_started |= execution_started


def resolve_manifest_path(manifest: str | Path, workspace: Path) -> Path:
    """Resolve an exact name, root filename, or trusted explicit local path."""
    if is_explicit_manifest_path(manifest):
        path = Path(str(manifest).replace("\\", "/"))
        return path if path.is_absolute() else workspace / path
    reader = ContentReader(workspace)
    entries = reader.inventory()
    selection = str(manifest)
    path = select_manifest_path(
        selection,
        ((entry.name, entry.path) for entry in entries if entry.guidance.role != "partial"),
        names_complete=reader.names_complete,
        filename_match=reader.filename_candidate(selection),
    )
    return reader.workspace / path


def _error_text(error: BaseException) -> str:
    """Return an error's private detail unless output is redacted."""
    private = getattr(error, "private_message", None)
    return private if private and not is_redaction_enabled() else str(error)


def _missing_manifest_path(manifest: str | Path, workspace: Path | None) -> ManifestSelectionError:
    """Suggest the closest current manifest for an explicit path that does not exist."""
    error = ManifestSelectionError(
        "lookup.missing", "Manifest not found. Run `siteops browse` to list manifests.",
    )
    selected = PurePosixPath(str(manifest).replace("\\", "/"))
    token = selected.parent.name if selected.stem == "manifest" else selected.stem
    if workspace is None or not token:
        return error
    try:
        reader = ContentReader(workspace)
        entries = [(entry.name, entry.path) for entry in reader.inventory() if entry.guidance.role != "partial"]
    except (BrowseError, ArtifactError, OSError):
        return error
    nearest = nearest_manifest(token, entries)
    if nearest is not None:
        error.private_message = (
            f"Manifest not found. Did you mean '{nearest[0]}' "
            f"({explicit_manifest_reference(nearest[1])})? Run `siteops browse` to list manifests."
        )
    return error


def _command_manifest(args: argparse.Namespace, *, report_errors: bool = True) -> Path | None:
    try:
        binding = getattr(args, "package_binding", None)
        if binding is not None:
            path = binding.require_manifest(binding.manifest_path)
            if not is_redaction_enabled():
                print(f"Manifest: {_content_text(binding.manifest_relative_path)}", file=sys.stderr)
            return path
        path = resolve_manifest_path(args.manifest, args.workspace)
        if not path.is_file():
            raise _missing_manifest_path(args.manifest, args.workspace)
    except (ManifestSelectionError, BrowseError) as error:
        if not report_errors:
            raise
        _write_manifest_error(error)
        return None
    if isinstance(args.manifest, str) and not is_explicit_manifest_path(args.manifest):
        if not is_redaction_enabled():
            print(f"Manifest: {_content_text(_workspace_relative(path, args.workspace))}", file=sys.stderr)
    return path


def _write_manifest_error(error: Exception) -> None:
    print(f"Error: {_multiline_text(_error_text(error))}", file=sys.stderr)
    if isinstance(error, ManifestSelectionError) and error.paths and not is_redaction_enabled():
        print("Explicit paths:", file=sys.stderr)
        for choice in error.paths:
            print(f"  {_content_text(explicit_manifest_reference(choice))}", file=sys.stderr)


def _add_output_options(parser: argparse.ArgumentParser, output_help: str, *, plan: bool = False) -> None:
    parser.add_argument("--output", choices=("plain", "json"), default="plain", help=output_help)
    parser.add_argument(
        "--projection", choices=("local-private", "publishable"), default=None,
        help=(
            f"JSON {'plan ' if plan else ''}projection, valid with --output json. Defaults to "
            "publishable when output redaction is enabled, otherwise local-private."
        ),
    )


def _workspace_relative(path: Path, workspace: Path | None) -> str:
    """Name a resolved manifest by its workspace path rather than an absolute one."""
    try:
        return path.resolve().relative_to(Path(workspace).resolve()).as_posix()
    except (TypeError, ValueError, OSError):
        return path.name


def _progress(args: argparse.Namespace) -> TextProgressReporter:
    reporter = getattr(args, "_progress_reporter", None)
    if reporter is None:
        reporter = TextProgressReporter(sys.stderr, redacted=is_redaction_enabled())
        args._progress_reporter = reporter
    return reporter


_HEARTBEAT_FIRST_SECONDS = 10.0
_HEARTBEAT_INTERVAL_SECONDS = 30.0


@contextmanager
def _preparation_heartbeat(args: argparse.Namespace) -> Iterator[None]:
    """Report elapsed preparation time while executable planning is silent.

    The first line follows a short delay and later lines are at most one per
    interval. The worker is joined before the block exits, including on
    interruption.
    """
    reporter = _progress(args)
    stop = threading.Event()
    started = time.monotonic()

    def beat() -> None:
        delay = _HEARTBEAT_FIRST_SECONDS
        while not stop.wait(delay):
            reporter.message(
                "Still preparing: compiling templates and checking local tools, "
                f"{time.monotonic() - started:.0f}s elapsed."
            )
            delay = _HEARTBEAT_INTERVAL_SECONDS

    worker = threading.Thread(target=beat, name="siteops-preparation-heartbeat")
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()


def _multiline_text(text: str) -> str:
    """Escape control characters in multiline text while keeping its line breaks."""
    return "\n".join(terminal.sanitize_lines(text))


def _context_options(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "workspace": args.workspace,
        "project": getattr(args, "project", None),
        "command": args.command,
        "policy": getattr(args, "trust_policy", None),
        "trusted_root": getattr(args, "trusted_root", None),
        "approved_source": getattr(args, "approved_source", None),
        "offline": getattr(args, "offline", False),
        "discover": _auto_discover_workspace,
        "source": getattr(args, "content_source", None),
        "progress": _progress(args),
    }


def _official_manifest(
    context: CommandContext, binding: MaterializedPackageBinding | None, *, workspace_option: bool,
) -> str | None:
    """Return the Manifest name to report when an official release supplies the Manifest.

    Only a Manifest bound by its exact name counts. Any `-w`, an explicit
    path or a match by file name reports `other`.
    """
    if (
        workspace_option or binding is None or binding.manifest_name is None
        or context.package is None or context.source is None
        or not is_official_release(context.source, context.package.verification)
    ):
        return None
    return binding.manifest_name


def cmd_project(args: argparse.Namespace) -> int:
    """Inspect or explicitly change a project's complete workspace selection."""
    if is_redaction_enabled():
        print("Error: Project source details are private. Use SITEOPS_REDACT_OUTPUT=0 for an authorized "
              "destination.", file=sys.stderr)
        return 1
    try:
        if args.project is not None or args.workspace is not None:
            raise ProjectError("Project commands take their target directory as a positional argument.")
        if args.project_command == "show":
            if args.trust_policy is not None or args.trusted_root is not None or args.approved_source is not None:
                raise ProjectError("Project show reads a selection without applying trust options.")
            root = project_root(args.directory)
            if not pin_exists(root):
                raise ProjectError(
                    "Workspace pin not found. Create one with "
                    "`siteops --approved-source NAME project pin DIRECTORY --release RELEASE`.",
                    code="project.pin-missing",
                )
            pin = read_pin(root).pin
        else:
            from siteops.workspace_cache import WorkspaceCache, default_cache_root

            request = resolve_source_request(
                args.source, release=args.release, approved_source=args.approved_source,
            )
            if request.release is None:
                raise ProjectError("Project pin requires an explicit published release with --release.")
            cache_root = default_cache_root()
            policy, trusted_root = require_trust_inputs(
                cache_root, args.trust_policy, args.trusted_root,
                approved_source=request.approved_source, source_reference=request.reference,
            )
            require_separate_cache(Path(args.directory).absolute(), cache_root)
            root = project_root(args.directory, create=True)
            require_separate_cache(root, cache_root)
            previous = read_pin(root) if pin_exists(root) else None
            cache = WorkspaceCache(cache_root)
            selected = acquire_release(
                request, cache, policy, trusted_root, workspace=args.release_workspace,
                progress=_progress(args),
            )
            pin = WorkspacePin(selected)
            write_pin(root, pin, expected_previous=previous.sha256 if previous else None)
        if args.output == "json":
            print(pin.serialized().decode("ascii"), end="")
        else:
            selection = pin.selection
            print(f"Project: {_content_text(str(root))}")
            print(f"Pin: {PIN_NAME}")
            print(f"Source: {_content_text(selection.source.reference)} @ {_content_text(selection.source.release)}")
            print(f"Workspace: {_content_text(selection.entry.workspace)}")
            print(f"Package: {_content_text(selection.entry.kit_id)} {_content_text(selection.entry.kit_version)}")
            print(f"Revision: {_content_text(selection.source.revision)}")
            print(f"Package SHA-256: {selection.entry.package.sha256}")
            print("The pin records selection. Each use verifies the package against current source approval.")
        return 0
    except (ArtifactError, BrowseError) as error:
        print(f"Error: {_multiline_text(_error_text(error))}", file=sys.stderr)
        for choice in getattr(error, "choices", ()):
            print(f"Workspace choice: {_content_text(choice)}", file=sys.stderr)
        return 1


def cmd_source(args: argparse.Namespace) -> int:
    """Manage approved sources independently of projects."""
    from siteops.artifacts import hash_file
    from siteops.github_attestation import load_github_policy
    from siteops.source_profiles import (
        OFFICIAL_SOURCE,
        enroll_source,
        enroll_standard_source,
        existing_source,
        list_sources,
        read_source,
        remove_source,
    )

    redacted = is_redaction_enabled()
    if redacted and args.source_command in {"show", "list"}:
        print("Error: Source approval details are private. Use SITEOPS_REDACT_OUTPUT=0 for an authorized "
              "destination.", file=sys.stderr)
        return 1
    try:
        if args.project is not None or args.workspace is not None or args.approved_source is not None:
            raise ProjectError("Source enrollment is user configuration, not a project or workspace selection.")
        if args.source_command == "enroll":
            if (args.trust_policy is None) != (args.trusted_root is None):
                raise ProjectError(
                    "Supply both --trust-policy and --trusted-root, or neither for the "
                    "publisher's standard release policy."
                )
            previous = existing_source(args.name)
            source = args.source or (previous.reference if previous is not None else OFFICIAL_SOURCE)
            if args.trust_policy is None:
                print(
                    "Reading the current GitHub trusted root with the GitHub CLI...",
                    file=sys.stderr, flush=True,
                )
                result = enroll_standard_source(args.name, source)
            else:
                from siteops.workspace_cache import default_cache_root

                policy_file, root_file = require_trust_inputs(
                    default_cache_root(), args.trust_policy, args.trusted_root,
                )
                result = enroll_source(args.name, source, policy_file, root_file)
            valid_until = load_github_policy(result.policy).valid_until.isoformat()
            if previous is None:
                lines = (
                    ["Approved source enrolled."] if redacted else [
                        f"Approved source {_content_text(result.name)}: {_content_text(result.reference)}.",
                        f"Valid until: {valid_until}.",
                    ]
                )
            elif args.trust_policy is None:
                root = "unchanged" if result.root_sha256 == previous.root_sha256 else "updated"
                lines = (
                    [f"Approved source renewed. Trusted root {root}."] if redacted else [
                        f"Renewed approved source {_content_text(result.name)}: "
                        f"{_content_text(result.reference)}.",
                        f"Trusted root: {root}.",
                        f"Valid until: {valid_until}.",
                    ]
                )
            else:
                lines = (
                    ["Approved source unchanged."] if redacted else [
                        f"Approved source {_content_text(result.name)} is already enrolled for "
                        f"{_content_text(result.reference)}. The existing approval is unchanged.",
                        f"Valid until: {valid_until}.",
                    ]
                )
                if hash_file(policy_file, limit=8 * 1024 * 1024)[1] != previous.policy_sha256:
                    name = "NAME" if redacted else _content_text(result.name)
                    lines.append(
                        "The supplied policy was not applied. To replace the approval, run "
                        f"`siteops source remove {name}`, then enroll again."
                    )
            for line in lines:
                print(line)
            return 0
        if args.trust_policy is not None or args.trusted_root is not None:
            raise ProjectError("Trust file options apply to source enroll, not inspection or removal.")
        if args.source_command == "list":
            names = list_sources()
            if not names:
                print("No approved sources. Run `siteops source enroll NAME` to add one.")
            for name in names:
                print(_content_text(name))
        elif args.source_command == "show":
            result = read_source(args.name, require_valid=False)
            policy = load_github_policy(result.policy)
            print(f"Approved source: {_content_text(result.name)}.")
            print(f"Publisher: {_content_text(result.reference)}.")
            print(f"Policy SHA-256: {result.policy_sha256}.")
            print(f"Trusted root SHA-256: {result.root_sha256}.")
            print(f"Signing workflow: {_content_text(policy.signer_workflow)} @ "
                  f"{_content_text(policy.source_ref)}.")
            print(f"Builder: {_content_text(policy.builder_workflow)}. "
                  f"Runner: {policy.runner_environment}.")
            print(f"Valid until: {policy.valid_until.isoformat()}.")
            print("Package use checks current policy validity and artifact provenance.")
        else:
            remove_source(args.name)
            print("Approved source removed." if redacted else
                  f"Removed approved source {_content_text(args.name)}.")
        return 0
    except (ArtifactError, BrowseError) as error:
        print("Error: Approved source operation failed. Check private source configuration."
              if redacted else f"Error: {_multiline_text(_error_text(error))}", file=sys.stderr)
        return 1
    except OSError:
        print("Error: The approved source files could not be accessed.", file=sys.stderr)
        return 1


def cmd_cache(args: argparse.Namespace) -> int:
    """Inspect private cached storage or remove one explicitly selected entry."""
    from siteops.cache_management import CacheManagement

    if is_redaction_enabled():
        print("Error: Cache details are private. Use SITEOPS_REDACT_OUTPUT=0 for an authorized "
              "destination.", file=sys.stderr)
        return 1
    try:
        if any((
            args.project is not None, args.workspace is not None,
            args.trust_policy is not None, args.trusted_root is not None,
            getattr(args, "approved_source", None) is not None,
            args.extra_sites_dirs,
        )):
            raise ProjectError("Cache commands use SITEOPS_CACHE_DIR or the platform default, not project or trust options.")
        cache = CacheManagement()
        if args.cache_command == "list":
            listing = cache.list(kind=args.kind, identity=args.id, limit=args.limit)
            if args.output == "json":
                print(json.dumps(listing.document(), ensure_ascii=True, sort_keys=True, indent=2))
            else:
                print(f"Cache: {_content_text(str(listing.root))}")
                print("Storage inventory. Site Ops verifies integrity and publisher trust when it uses a package.")
                if not listing.initialized:
                    print("The cache has not been initialized.")
                for entry in listing.entries:
                    size = str(entry.stored_bytes) if entry.stored_bytes is not None else "unknown"
                    print(f"{entry.kind} {entry.identity}")
                    print(f"  Storage: {entry.state}. Bytes: {size}.")
                    if entry.issue is not None:
                        print(f"  Issue: {entry.issue}")
                print(f"{len(listing.entries)} shown, {listing.matched} matching entries.")
                if listing.matched > len(listing.entries):
                    print("Use --kind, --id or --limit to inspect the remaining entries.")
            return 1 if any(entry.state == "unavailable" for entry in listing.entries) else 0
        removed = cache.remove(args.kind, args.id)
        if args.output == "json":
            print(json.dumps({
                "apiVersion": "siteops/v1alpha1", "kind": "CacheRemoval",
                "entry": removed.document(),
            }, ensure_ascii=True, sort_keys=True, indent=2))
        else:
            print(f"Removed cached {removed.kind} {removed.identity}. Bytes: {removed.stored_bytes}.")
            print("Removal changes only the cache. To restore the entry, repeat a command that uses it "
                  "without --offline-content.")
        return 0
    except ArtifactError as error:
        print(f"Error: {_multiline_text(str(error))}", file=sys.stderr)
        return 1


def _failed_browse_source(args: argparse.Namespace, error: ArtifactError) -> tuple[BrowseSource, str] | None:
    """Describe a pinned package selection when inspection stops before its content opens."""
    from siteops.github_attestation import VerificationError

    current = Path.cwd()
    try:
        selected = args.project if args.project is not None else (
            current if pin_exists(current) else None
        )
        if selected is None or args.workspace is not None:
            return None
        root = project_root(selected)
        if not pin_exists(root):
            return None
        selection = read_pin(root).pin.selection
    except (ArtifactError, OSError, ValueError):
        return None
    return BrowseSource(
        "package", selection.source.reference, revision=selection.source.revision,
        provider=selection.source.provider, project=str(root),
        verification="failed" if isinstance(error, VerificationError) else "not-performed",
    ), selection.entry.workspace


def cmd_browse(args: argparse.Namespace) -> int:
    """Inspect content before any Site configuration or Orchestrator is loaded."""
    if is_redaction_enabled():
        print(
            "Error: Content inspection output is private. Use SITEOPS_REDACT_OUTPUT=0 "
            "only for an authorized private destination.",
            file=sys.stderr,
        )
        return 1
    try:
        validate_browse_options(args.name, args.search, tuple(args.tag), args.category, args.limit)
        if args.source:
            if (args.project is not None or args.trust_policy is not None
                    or args.trusted_root is not None or args.approved_source is not None):
                raise ProjectError("Browse either a published index with --source or project content, not both.")
            from siteops.github_catalog import inspect_github

            request = resolve_source_request(args.source, release=args.ref, for_inspection=True)
            result = inspect_github(
                request.reference, args.name, ref=request.release, workspace=args.workspace,
                search=args.search, tags=tuple(args.tag), category=args.category,
                include_partials=args.include_partials, limit=args.limit,
                refresh=args.refresh, offline=args.offline,
            )
        else:
            if args.ref or args.refresh:
                raise ValueError("--ref and --refresh apply only to --source.")
            with open_command_context(**_context_options(args)) as context:
                result = inspect_content(
                    context.workspace, args.name, search=args.search, tags=tuple(args.tag),
                    category=args.category, include_partials=args.include_partials, limit=args.limit,
                )
                if context.project is not None:
                    selected = context.pin.selection if context.pin else None
                    result = replace(result, source=BrowseSource(
                        "package" if selected else "local",
                        selected.source.reference if selected else str(context.workspace),
                        revision=selected.source.revision if selected else None,
                        provider=selected.source.provider if selected else None,
                        project=str(context.project),
                        verification="verified" if selected else "not-performed",
                    ))
                    if selected:
                        result = replace(result, workspace=selected.entry.workspace)
                rendered = serialize_browse_json(result) if args.output == "json" else render_browse_plain(result)
            print(rendered, end="\n" if args.output == "json" else "")
            return 1 if result.diagnostics else 0
    except BrowseError as error:
        result = BrowseResult(str(args.workspace or ""), diagnostics=(error.diagnostic,))
    except ArtifactError as error:
        from siteops.browse import BrowseDiagnostic

        selected = None if args.source else _failed_browse_source(args, error)
        result = BrowseResult(
            selected[1] if selected else "",
            diagnostics=(BrowseDiagnostic(error.code, _error_text(error)),),
            source=selected[0] if selected else None,
        )
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    if args.output == "json":
        print(serialize_browse_json(result))
    else:
        print(render_browse_plain(result), end="")
    return 1 if result.diagnostics else 0


def cmd_index(args: argparse.Namespace) -> int:
    """Build public descriptions without publishing private inspection output."""
    from siteops.content_index import build_content_index, write_content_index

    try:
        if not args.public:
            raise BrowseError("index.approval", "Add --public to publish the authored descriptions in the index.")
        if (args.project is not None or args.trust_policy is not None
                or args.trusted_root is not None or args.approved_source is not None):
            raise BrowseError("index.project", "Index generation uses local workspace input, not project or trust options.")
        if args.workspace is None and pin_exists(Path.cwd()):
            raise BrowseError("index.project", "Select a local workspace with -w before generating an index from a project.")
        workspace = args.workspace or _auto_discover_workspace(Path.cwd()) or Path.cwd()
        digests = None
        if args.for_source == "github":
            from siteops.github_catalog import github_input_digests

            digests = github_input_digests
        bundle = build_content_index(workspace, approve_public=True, additional_digests=digests)
        write_content_index(workspace, bundle, check=args.check)
    except BrowseError as error:
        print(f"Error: {error.diagnostic.summary}", file=sys.stderr)
        return 1
    action = "Current" if args.check else "Generated"
    print(f"{action} index: {bundle.published} published manifests, "
          f"{bundle.unclassified} unclassified candidates omitted.")
    print("Commit both generated files next to the workspace. "
          "Publish only siteops-index.json, not siteops-index.inputs.json, to a gallery.")
    return 0


def _output_settings(
    args: argparse.Namespace,
) -> tuple[bool, PlanProjection]:
    output_format = getattr(args, "output", "plain")
    requested_projection = getattr(args, "projection", None)
    json_output = output_format == "json"
    if requested_projection is not None and not json_output:
        raise ValueError("--projection requires --output json.")
    projection = (
        PlanProjection(requested_projection)
        if requested_projection is not None
        else (
            PlanProjection.PUBLISHABLE
            if is_redaction_enabled()
            else PlanProjection.LOCAL_PRIVATE
        )
    )
    if (
        json_output
        and projection is PlanProjection.LOCAL_PRIVATE
        and is_redaction_enabled()
    ):
        raise ValueError(
            "local-private output is unavailable while output "
            "redaction is enabled. Use --projection publishable."
        )
    return json_output, projection


def _validation_failure_result(
    errors: list[str],
    *,
    intent: PlanIntent,
    code: str = "validation.failed",
    summary: str = "Manifest validation failed.",
    public_summary: str | None = None,
) -> PlanBuildResult:
    return PlanBuildResult(
        status=PlanStatus.INVALID,
        executable=False,
        plan=None,
        diagnostics=tuple(
            PlanDiagnostic(
                code=code,
                severity=DiagnosticSeverity.ERROR,
                summary=summary,
                detail=error,
                public_summary=public_summary,
            )
            for error in errors
        ),
        intent=intent,
    )


def _write_plain_validation_errors(errors: list[str]) -> None:
    print(
        f"\nError: Validation failed with {len(errors)} error(s):\n",
        file=sys.stderr,
    )
    for error in errors:
        first, *rest = terminal.sanitize_lines(error)
        print(f"  {terminal.BULLET} {first}", file=sys.stderr)
        for line in rest:
            print(f"    {line}", file=sys.stderr)
    print(file=sys.stderr)


def _write_plan_result(
    result: PlanBuildResult,
    *,
    json_output: bool,
    projection: PlanProjection,
    warnings: _PlanWarnings | None = None,
) -> None:
    if json_output:
        print(
            serialize_plan_json(
                result,
                projection,
                engine_version=__version__,
                warnings=_command_warnings(),
            )
        )
        _record_command_output(document_written=True)
        return
    redacted = is_redaction_enabled()
    if not redacted:
        shown = warnings.lines() if warnings is not None else ()
        print(render_plain_plan(result, redacted=False, warnings=shown), end="")
        return
    print(render_plain_plan(replace(result, diagnostics=()), redacted=redacted), end="")
    if result.diagnostics:
        if redacted:
            document = json.loads(serialize_plan_json(result, PlanProjection.PUBLISHABLE, engine_version=__version__))
            print("\n".join(render_diagnostics(document["diagnostics"])), file=sys.stderr)


class ExplicitSiteConflict(GuidedInputError):
    """An explicit Site conflicts with another target-selection form."""


class ResourceReadError(GuidedInputError):
    """A resource admission failure with a stable public code and no private values."""

    def __init__(self, code: str, message: str):
        self.code = f"inputs.resource.{code}"
        super().__init__(f"{self.code}: {message}")


def _guided_error_detail(error: Exception) -> str:
    if is_redaction_enabled() and isinstance(error, GuidedInputError) and (
        error.diagnostic.code.startswith("content.") and error.diagnostic.code != "content.other"
    ):
        return report_site_load_error(error)
    return _error_text(error) if isinstance(error, GuidedInputError) else report_site_load_error(error)


def _is_cancelled_read(error: Exception) -> bool:
    return isinstance(error, ResourceReadError) and error.code == "inputs.resource.cancelled"


def _explicit_site_failure(
    args: argparse.Namespace,
    error: Exception,
    *,
    intent: PlanIntent,
) -> PlanBuildResult:
    if isinstance(error, (ResourceReadError, ResourceInputError)):
        code = error.code
        summary = str(error)
    elif isinstance(error, ExplicitSiteConflict):
        code = "plan.targeting.conflict"
        summary = str(error)
    elif getattr(args, "site_file", None):
        code = "site.invalid"
        summary = (
            str(error) if isinstance(error, GuidedInputError)
            else "The supplied Site file is invalid. Check its structure and required fields."
        )
    else:
        code = "inputs.invalid"
        summary = (
            f"{error} Run `siteops inputs` for required values."
            if isinstance(error, GuidedInputError)
            else "Typed Site inputs are unavailable or invalid. Inspect this "
            "manifest with `siteops inputs` and correct the answers."
        )
    result = _validation_failure_result(
        [_guided_error_detail(error)],
        intent=intent,
        code=code,
        summary=summary,
        public_summary=summary if isinstance(error, GuidedInputError) else None,
    )
    issue = diagnostic_from_error(error, subject="site" if getattr(args, "site_file", None) else "inputs")
    if issue.code == "content.other" and isinstance(error, (ResourceReadError, ResourceInputError, ExplicitSiteConflict)):
        return result
    return replace(result, diagnostics=(*result.diagnostics, content_plan_diagnostic(issue)))


def _manifest_failure(error: Exception, intent: PlanIntent) -> PlanBuildResult:
    if isinstance(error, ManifestSelectionError):
        issue = ContentDiagnostic(error.code, getattr(error, "private_message", None) or str(error), "manifest")
    elif isinstance(error, BrowseError):
        issue = ContentDiagnostic(_browse_code(error), str(error), "manifest")
    else:
        issue = diagnostic_from_error(error, subject="manifest")
    return PlanBuildResult(
        status=PlanStatus.INVALID, executable=False, plan=None, intent=intent,
        diagnostics=(content_plan_diagnostic(issue),),
    )


def _no_targeting_plan(intent: PlanIntent) -> PlanBuildResult:
    return PlanBuildResult(
        status=PlanStatus.INVALID,
        executable=False,
        plan=None,
        diagnostics=(
            PlanDiagnostic(
                code="plan.targeting.required",
                severity=DiagnosticSeverity.ERROR,
                summary=(
                    "Add `sites:` or `selector:` to the manifest, or "
                    "pass `-l <key>=<value>`."
                ),
                detail=(
                    "The manifest has no `sites:` or `selector:`. Pass "
                    "`-l <key>=<value>` to build a plan."
                ),
            ),
        ),
        intent=intent,
    )


# Content inspection failures in the local workspace are content problems. A
# content source, release or index failure is a source problem.
_BROWSE_CONTENT_CODES = frozenset({
    "file.invalid", "file.limit", "file.link", "file.missing", "file.unreadable", "manifest.invalid",
    "path.alias", "path.invalid", "path.outside", "path.protected", "path.unreadable", "read.limit",
    "scan.depth", "scan.limit", "workspace.missing",
})
_BROWSE_SOURCE_FAMILIES = frozenset({"github", "source", "index"})


def _browse_code(error: BrowseError) -> str | None:
    """Return the registered code for a content inspection failure, or None."""
    code = error.diagnostic.code
    if code.partition(".")[0] in _BROWSE_SOURCE_FAMILIES:
        return SOURCE_UNAVAILABLE
    return "content.other" if code in _BROWSE_CONTENT_CODES else None


def _diagnosed(error: BaseException, *, reading_content: bool = False) -> bool:
    """Whether an expected error has a registered diagnostic that describes it.

    A JSON command writes its result document only for such an error. A usage
    refusal, and any error without one, goes to stderr alone, as an unexpected
    error does. `reading_content` admits the file, encoding and syntax errors
    of a command reading its own Manifest, Site file or answers.
    """
    if isinstance(error, CommandOptionError):
        return False
    if isinstance(error, BrowseError):
        return _browse_code(error) is not None
    if isinstance(error, ArtifactError):
        return is_source_code(error.code)
    if isinstance(error, (
        ManifestSelectionError, ContentError, NoTargetingError, MultipleSubscriptionSitesError,
        ExecutionSettingError,
    )):
        return True
    return reading_content and isinstance(error, (OSError, yaml.YAMLError, UnicodeError, json.JSONDecodeError))


def _failure_plan(error: Exception, intent: PlanIntent) -> PlanBuildResult:
    """Describe an expected error that stopped preparation as an invalid plan."""
    for kind, code, summary, subject in (
        (CompositionError, "composition.invalid", "Resource composition failed.", "composition"),
        (ParameterSelectionError, "parameter-selection.invalid", "Parameter file selection failed.", "parameters"),
    ):
        if isinstance(error, kind):
            result = _validation_failure_result([str(error)], intent=intent, code=code, summary=summary)
            cause = content_plan_diagnostic(diagnostic_from_error(error, subject=subject))
            return replace(result, diagnostics=(*result.diagnostics, cause))
    if isinstance(error, MultipleSubscriptionSitesError):
        return _validation_failure_result([str(error)], intent=intent)
    if isinstance(error, NoTargetingError):
        return _no_targeting_plan(intent)
    if isinstance(error, (ExecutionSettingError, ArtifactError)):
        code = EXECUTION_SETTING_INVALID if isinstance(error, ExecutionSettingError) else error.code
        return PlanBuildResult(
            status=PlanStatus.INVALID, executable=False, plan=None, intent=intent,
            diagnostics=(PlanDiagnostic(
                code=code, severity=DiagnosticSeverity.ERROR, summary=str(error), detail=_error_text(error),
            ),),
        )
    return _manifest_failure(error, intent)


def _write_failure_document(args: argparse.Namespace, error: Exception) -> None:
    """Write the result document of a JSON command that an expected error stopped.

    Writes nothing for other commands or plain output, for a usage refusal or
    an error without a registered diagnostic, after the command wrote its
    document, or once deployment started, because only the run result reports
    what execution did.
    """
    output = _COMMAND_OUTPUT.get()
    if (
        args.command not in _RESULT_COMMANDS
        or getattr(args, "output", "plain") != "json"
        or not _diagnosed(error)
        or (output is not None and (output.document_written or output.execution_started))
    ):
        return
    _, projection = _output_settings(args)
    if args.command == "validate":
        if isinstance(error, ManifestSelectionError):
            issue = ContentDiagnostic(error.code, _error_text(error), "manifest")
        elif isinstance(error, BrowseError):
            issue = ContentDiagnostic(_browse_code(error), _error_text(error), "manifest")
        elif isinstance(error, ArtifactError):
            issue = ContentDiagnostic(error.code, _error_text(error), "workspace")
        else:
            issue = diagnostic_from_error(error, subject="manifest")
        _write_validation_result(ValidationResult((issue,), "incomplete"), json_output=True, projection=projection)
        return
    intent = PlanIntent.DESCRIBE if getattr(args, "describe", False) else PlanIntent.EXECUTABLE
    failed = _failure_plan(error, intent)
    if args.command == "plan":
        _write_plan_result(failed, json_output=True, projection=projection)
    else:
        _write_run_result(preparation_failure_result(failed), json_output=True, projection=projection)


def _names_explicit_site(args: argparse.Namespace) -> bool:
    """Whether the command names its Site with a Site file or typed answers."""
    return bool(
        getattr(args, "site_file", None) or getattr(args, "input_file", None) or getattr(args, "input_values", None)
    )


def _explicit_site(
    args: argparse.Namespace, manifest_path: Path, orchestrator: Orchestrator,
) -> Site | None:
    site_file = getattr(args, "site_file", None)
    input_file = getattr(args, "input_file", None)
    inline = getattr(args, "input_values", None)
    read_resources = getattr(args, "read_resources", False)
    if read_resources and (site_file or getattr(args, "selector", None)):
        raise ExplicitSiteConflict(
            "--read-resources requires typed answers, not --site-file or -l/--selector."
        )
    if not (site_file or input_file or inline):
        if read_resources:
            raise ResourceReadError(
                "nothing-to-read", "Supply a declared resource ID with --input or --input-file."
            )
        return None
    requirement = _site_requirement(args)
    if site_file:
        if input_file or inline:
            raise ExplicitSiteConflict(
                "--site-file cannot be combined with --input-file or --input."
            )
        _require_operator_file_path(site_file, args)
        site = load_direct_site(site_file)
        _require_site_match(requirement, site.name, *_requirement_labels(orchestrator, requirement, site))
        return site
    if input_file is not None:
        _require_operator_file_path(input_file, args)
    contract = load_contract(
        manifest_path,
        binding=getattr(args, "package_binding", None),
    )
    if contract is None:
        raise GuidedInputError(
            "This manifest has no typed input contract. Use --site-file with "
            "a complete Site, or configure Sites in your project."
        )
    site, _ = _resolve_typed_site(
        contract, args, manifest_path=manifest_path, orchestrator=orchestrator,
        requirement=requirement,
    )
    _require_site_match(requirement, site.name, *_requirement_labels(orchestrator, requirement, site))
    return site


def _site_requirement(args: argparse.Namespace) -> dict[str, list[str]]:
    """Parse `-l` as the labels an explicit Site must carry."""
    try:
        return parse_selector(getattr(args, "selector", None))
    except SelectorParseError as error:
        conflict = ExplicitSiteConflict("Invalid Site selector.")
        conflict.private_message = str(error)
        raise conflict from None


def _requirement_labels(
    orchestrator: Orchestrator,
    requirement: dict[str, list[str]],
    site: Site,
    pending: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], frozenset[str]]:
    """Return an explicit Site's labels, and the label keys a read still supplies, as `-l` reads them.

    `-l` reads labels as a selector does, so a label that the selected content
    renamed is read under its new name too, and is pending under both names
    while a resource read supplies it.
    """
    if not set(requirement) - {"name"}:
        return site.labels, pending
    renamed = {
        item.path.removeprefix("labels."): item.replacement.removeprefix("labels.")
        for item in orchestrator.content_interface().renamed if item.path.startswith("labels.")
    }
    return orchestrator.selection_labels(site), pending | {renamed[key] for key in pending if key in renamed}


def _require_site_match(
    requirement: dict[str, list[str]],
    name: str | None,
    labels: dict[str, Any],
    pending: frozenset[str] = frozenset(),
) -> None:
    """Reject an explicit Site unless its name and labels satisfy every `-l` term.

    A None name and the label keys in `pending` are not known yet, so they are
    checked once the Site is complete.
    """
    unmet = []
    for key, values in requirement.items():
        if key == "name":
            if name is not None and name not in values:
                unmet.append((key, values))
        elif key not in pending and labels.get(key) not in values:
            unmet.append((key, values))
    if not unmet:
        return
    error = ExplicitSiteConflict(
        "The Site does not match the -l label requirement. "
        "Check its name and labels against each -l term."
    )
    terms = ",".join(f"{key}={value}" for key, values in unmet for value in values)
    reasons = [
        f"its {key} label is {labels[key]}" if key in labels else f"it has no {key} label"
        for key, _ in unmet if key != "name"
    ]
    subject = "The Site" if name is None else f"Site '{name}'"
    detail = f" ({', '.join(reasons)})" if reasons else ""
    error.private_message = f"{subject} does not match -l {terms}{detail}."
    raise error


def _prepared_sites_line(args: argparse.Namespace, count: int, *, explicit: bool) -> str:
    """Summarize prepared Sites when deployment proceeds without showing the plan."""
    if explicit:
        source = "a Site file" if getattr(args, "site_file", None) else "typed inputs"
        return f"Prepared 1 Site from {source} for deployment."
    return f"Prepared {count} Site{'' if count == 1 else 's'} for deployment."


def _site_for_file(site: Site) -> dict[str, Any]:
    document: dict[str, Any] = {
        "apiVersion": "siteops/v1",
        "kind": "Site",
        "name": site.name,
    }
    if site.required_features:
        document["requiredFeatures"] = list(site.required_features)
    document["subscription"] = site.subscription
    if site.resource_group:
        document["resourceGroup"] = site.resource_group
    document["location"] = site.location
    if site.labels:
        document["labels"] = site.labels
    if site.parameters:
        document["parameters"] = site.parameters
    if site.properties:
        document["properties"] = site.properties
    return document


def _require_operator_file_path(path: Path, args: argparse.Namespace) -> None:
    from siteops.workspace_cache import default_cache_root

    destination = path.resolve()
    if destination.is_relative_to(default_cache_root().resolve()):
        raise GuidedInputError("Keep operator Site and answer files outside the Site Ops content cache.")
    binding = getattr(args, "package_binding", None)
    if binding is not None and destination.is_relative_to(binding.package_root.resolve()):
        raise GuidedInputError("Do not write operator files into a verified workspace package.")


def _resolve_typed_site(
    contract: InputContract,
    args: argparse.Namespace,
    *,
    manifest_path: Path,
    orchestrator: Orchestrator,
    requirement: dict[str, list[str]] | None = None,
) -> tuple[Site, dict[str, Any] | None]:
    renamed = {item.path: item.replacement for item in orchestrator.content_interface().renamed}
    manifest = getattr(args, "manifest", None)
    bound = contract.bind(values_file=args.input_file, inline=args.input_values, renamed=renamed,
                          manifest=manifest if isinstance(manifest, str) else None)
    if not bound.resources:
        if getattr(args, "read_resources", False):
            raise ResourceReadError("nothing-to-read", "No active resource ID input was supplied.")
        return orchestrator.declare_needed_features(contract.build_site(bound)), None
    if getattr(args, "command", None) not in {"plan", "deploy"} and not getattr(args, "read_resources", False):
        if getattr(args, "command", None) == "validate":
            raise ResourceReadError(
                "read-required",
                "Validation does not read Azure resources. Use "
                "`siteops plan MANIFEST --describe` "
                "with the same answers.",
            )
        raise ResourceReadError(
            "read-required", "Use inputs --read-resources to preview or save a Site from resource IDs."
        )
    if requirement:
        name, labels, pending = contract.known_identity(bound)
        known = Site(name or "", "", "", "", labels=labels)
        _require_site_match(requirement, name, *_requirement_labels(orchestrator, requirement, known, pending))
    orchestrator.load_manifest(manifest_path)
    try:
        reader = new_arm_reader()
    except ArmResourceError as error:
        if error.code == "CANCELLED":
            raise ResourceReadError("cancelled", "The resource read was cancelled.") from None
        raise ResourceReadError(
            "provider-unavailable", f"The selected resource reader is unavailable ({error.code})."
        ) from None
    observations = {}
    resource_fields = contract.resource_fields(bound)
    for index, field in enumerate(resource_fields, start=1):
        resource = contract.resource_request(field, bound, observations)
        name = field.name
        print(
            f"Reading declared resource {index}/{len(resource_fields)}."
            if is_redaction_enabled() else
            f"Reading declared resource {_content_text(name)} "
            f"{index}/{len(resource_fields)} using {_content_text(reader.identity.name)}.",
            file=sys.stderr,
        )
        try:
            references = contract.reference_fields(field, bound)
            observations[name] = (
                reader.read(resource.ref, facts=resource.required_facts, references=references)
                if references else reader.read(resource.ref, facts=resource.required_facts)
            )
        except ArmResourceError as error:
            # The error text is fixed per code and carries the remedy.
            raise ResourceReadError(
                error.code.lower().replace("_", "-"), f"Input '{name}' read failed. {error}"
            ) from None
        contract.validate_resource_observation(resource, bound, observations[name])
        if (
            getattr(args, "command", None) == "deploy"
            and not getattr(args, "yes", False) and not is_redaction_enabled()
        ):
            print(
                f"Resource {_content_text(name)}: {_content_text(observations[name].resource_id)}",
                file=sys.stderr,
            )
    site = orchestrator.declare_needed_features(contract.build_site(bound, observations))
    return site, {
        "provider": {"name": reader.identity.name, "version": reader.identity.version},
        "resourceCount": len(observations),
    }


def cmd_inputs(args: argparse.Namespace, orchestrator: Orchestrator) -> int:
    """Inspect an authored input contract or emit a completed ordinary Site."""
    manifest_path = _command_manifest(args)
    if manifest_path is None:
        return 1
    try:
        manifest_name = _content_text(orchestrator.manifest_name(manifest_path))
        orchestrator.content_interface()
        contract = load_contract(
            manifest_path,
            binding=getattr(args, "package_binding", None),
        )
        if contract is None:
            raise GuidedInputError(
                "This manifest has no typed input contract. Use a complete "
                "Site file or inspect the manifest's authored guidance."
            )
        if args.example and (
            args.save_site or args.input_file or args.input_values or args.read_resources
        ):
            raise GuidedInputError(
                "--example cannot be combined with answers, --save-site or --read-resources."
            )
        if args.example:
            _require_operator_file_path(args.example, args)
        resolved_site: Site | None = None
        resource_summary: dict[str, Any] | None = None
        if args.input_file or args.input_values or args.save_site or args.read_resources:
            if args.input_file is not None:
                _require_operator_file_path(args.input_file, args)
            if args.read_resources and not (args.input_file or args.input_values):
                raise ResourceReadError(
                    "nothing-to-read", "Supply a declared resource ID before requesting a read."
                )
            resolved_site, resource_summary = _resolve_typed_site(
                contract, args, manifest_path=manifest_path, orchestrator=orchestrator,
            )
            errors = orchestrator.validate(
                manifest_path,
                sites=[resolved_site],
            )
            if errors.diagnostics:
                raise ValueError("Site validation failed: " + "; ".join(errors.local_messages()))
            # The preview and the saved file show the Site that plan and
            # deploy use, with each renamed setting under its new name and
            # every feature that the written names need.
            resolved_site = orchestrator.site_to_save(resolved_site)
        description = contract.describe()
        preview: str | None = None
        if resolved_site is not None:
            description["resolution"] = {
                "status": "ready",
                "site": None if is_redaction_enabled() else _site_document(resolved_site),
            }
            if resource_summary is not None:
                description["resolution"]["resourceReads"] = resource_summary
            if args.output == "plain" and not is_redaction_enabled():
                document = yaml.safe_dump(
                    description["resolution"]["site"],
                    sort_keys=False,
                    allow_unicode=True,
                ).rstrip()
                preview = "\n".join(_content_text(line) for line in document.splitlines())
        if args.output == "json":
            rendered_json = json.dumps(description, ensure_ascii=False, indent=2, allow_nan=False)
        if args.example:
            write_yaml_exclusive(args.example, contract.example())
            destination = (
                "a private file"
                if is_redaction_enabled()
                else _content_text(str(args.example))
            )
            print(f"Incomplete answer file written: {destination}", file=sys.stderr)
        if args.save_site:
            if resolved_site is None:
                raise GuidedInputError("Complete typed answers are required to save a Site.")
            _require_operator_file_path(args.save_site, args)
            orchestrator.ensure_new_site_identity(resolved_site.name, args.save_site)
            write_yaml_exclusive(args.save_site, _site_for_file(resolved_site))
            destination = (
                "a private file"
                if is_redaction_enabled()
                else _content_text(str(args.save_site))
            )
            print(f"Site written: {destination}", file=sys.stderr)
        if args.output == "json":
            print(rendered_json)
        else:
            if resolved_site is not None:
                if preview is not None:
                    print(f"Effective Site for {manifest_name} (private preview):\n{preview}")
                else:
                    print(f"One Site resolved for {manifest_name}. Private Site values are withheld.")
                if not args.save_site:
                    print("Preview only. Add --save-site FILE to keep this Site.")
            else:
                print(f"Inputs for {manifest_name}:")
                required = [
                    field["name"] for field in description["inputs"]
                    if field["status"] == "required"
                ]
                example_values = contract.example()["values"]
                for resource in description["inputs"]:
                    derived = contract.resource_route_fields(resource["name"])
                    if not derived.intersection(required) or resource["name"] not in example_values:
                        continue
                    supplied = [
                        name for name in required if name not in derived and name != resource["name"]
                    ] + [resource["name"]]
                    for line in _wrap(
                        f"Resource route: supply {_content_text(', '.join(supplied))}. "
                        f"Site Ops reads {_content_text(resource['name'])} to derive the other "
                        "required inputs. Preview or save the Site with inputs --read-resources. "
                        "The plan and deploy commands read the ID themselves.",
                    ):
                        print(line)
                for field in description["inputs"]:
                    status = field["status"]
                    if field.get("derivableFrom"):
                        status += " or derived from " + ", ".join(field["derivableFrom"])
                    if field.get("defaultFromResource"):
                        status = (
                            "defaults to the " + field["defaultFromResource"]
                            + " name in lowercase, or supplied"
                        )
                    for line in _wrap(
                        f"{_content_text(field['name'])} "
                        f"({_content_text(field['type'])}, {_content_text(status)})"
                        f": {_content_text(field['description'])}",
                        hanging="    ",
                    ):
                        print(line)
                    if "when" in field:
                        condition = field["when"]
                        for line in _wrap(
                            "Active when "
                            + _content_text(condition["input"])
                            + "="
                            + _content_text(json.dumps(condition["equals"])),
                            indent="    ",
                        ):
                            print(line)
                    if field["type"] == "stringMap":
                        name = _content_text(field["name"])
                        for line in _wrap(
                            f"Site field: {_content_text(field['sitePath'])}. Keys and values "
                            "are text, and an omitted or empty map sets nothing. Never include secrets.",
                            indent="    ",
                        ):
                            print(line)
                        print(f'    In an answer file:\n      {name}:\n        "<KEY>": "<VALUE>"')
                        print(f'    Inline, once for each key: --input "{name}=<KEY>=<VALUE>"')
                    if "resource" in field:
                        if field.get("fromResource"):
                            link = field["fromResource"]
                            for line in _wrap(
                                f"Read from {link['input']} through {link['field']}. No separate answer needed.",
                                indent="    ",
                            ):
                                print(line)
                        for line in _wrap(
                            "ARM type: "
                            + _content_text(field["resource"]["type"])
                            + ". Read during plan or deploy, or with inputs --read-resources.",
                            indent="    ",
                        ):
                            print(line)
                        if field.get("derive"):
                            for line in _wrap(
                                "Derives: " + _content_text(", ".join(field["derive"].values())),
                                indent="    ",
                            ):
                                print(line)
                        for requirement in field.get("requires", []):
                            condition = requirement.get("when")
                            condition_text = (
                                f" when {condition['input']}="
                                f"{json.dumps(condition['equals'])}"
                                if condition is not None else ""
                            )
                            for line in _wrap(
                                "Prerequisite"
                                + _content_text(condition_text)
                                + ": "
                                + _content_text(requirement["description"]),
                                indent="    ",
                            ):
                                print(line)
                    if "default" in field:
                        value = field["default"]
                        shown = json.dumps(value) if isinstance(value, bool) else str(value)
                        for line in _wrap(f"Default: {_content_text(shown)}", indent="    "):
                            print(line)
                if not args.example:
                    print("Use --example FILE to write an incomplete answer file.")
            print("Review prerequisites and effects with `siteops browse`.")
    except (OSError, ValueError, yaml.YAMLError) as error:
        print(f"Error: {_multiline_text(_guided_error_detail(error))}", file=sys.stderr)
        return 130 if _is_cancelled_read(error) else 1
    return 0


def cmd_plan(args: argparse.Namespace, orchestrator: Orchestrator) -> int:
    """Validate and prepare a deployment plan without executing it."""
    intent = (
        PlanIntent.DESCRIBE
        if getattr(args, "describe", False)
        else PlanIntent.EXECUTABLE
    )
    try:
        json_output, projection = _output_settings(args)
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    try:
        manifest_path = _command_manifest(args, report_errors=False)
    except (ManifestSelectionError, BrowseError) as error:
        if not json_output:
            _write_manifest_error(error)
            return 1
        if not _diagnosed(error):
            raise
        result = _manifest_failure(error, intent)
        _write_plan_result(result, json_output=json_output, projection=projection)
        return 1

    with _plan_warnings(not json_output and not is_redaction_enabled()) as warnings:
        return _plan_manifest(
            args, orchestrator, manifest_path,
            intent=intent, json_output=json_output, projection=projection, warnings=warnings,
        )


def _plan_manifest(
    args: argparse.Namespace,
    orchestrator: Orchestrator,
    manifest_path: Path,
    *,
    intent: PlanIntent,
    json_output: bool,
    projection: PlanProjection,
    warnings: _PlanWarnings | None,
) -> int:
    """Prepare and write the plan for a selected Manifest, with the warnings preparation logged."""
    selector = getattr(args, "selector", None)
    if _names_explicit_site(args):
        # Read first, so an invalid interface is refused as validation refuses it, not as an input failure.
        try:
            orchestrator.content_interface()
        except (ContentError, ArtifactError) as error:
            if json_output and not _diagnosed(error):
                raise
            _write_plan_result(_failure_plan(error, intent), json_output=json_output, projection=projection,
                               warnings=warnings)
            return 1
    try:
        explicit_site = _explicit_site(args, manifest_path, orchestrator)
    except (OSError, ValueError, yaml.YAMLError) as error:
        if json_output and not _diagnosed(error, reading_content=True):
            raise
        result = _explicit_site_failure(args, error, intent=intent)
        _write_plan_result(result, json_output=json_output, projection=projection, warnings=warnings)
        return 130 if _is_cancelled_read(error) else 1
    try:
        site_options = {"sites": [explicit_site]} if explicit_site is not None else {}
        if intent is PlanIntent.EXECUTABLE:
            _progress(args)(ProgressEvent(
                kind=ProgressEventKind.PHASE_STARTED, phase=ProgressPhase.PREPARATION,
            ))
        with _preparation_heartbeat(args) if intent is PlanIntent.EXECUTABLE else nullcontext():
            result = orchestrator.build_plan(
                manifest_path,
                selector,
                intent=intent,
                parallel_override=getattr(args, "parallel", None),
                **site_options,
            )
    except (CompositionError, ParameterSelectionError) as error:
        detail = (
            report_composition_error(error)
            if isinstance(error, CompositionError)
            else report_parameter_selection_error(error)
        )
        print(f"\nError: {_multiline_text(detail)}\n", file=sys.stderr)
        if not json_output:
            return 1
        result = _failure_plan(error, intent)
    except NoTargetingError:
        result = _no_targeting_plan(intent)
    except MultipleSubscriptionSitesError as error:
        result = _validation_failure_result(
            [str(error)],
            intent=intent,
        )

    _write_plan_result(
        result,
        json_output=json_output,
        projection=projection,
        warnings=warnings,
    )
    return 0 if result.status is PlanStatus.PLANNED else 1


_STOP_GUIDANCE = (
    "Stopping after the operations already in progress finish. A call already "
    "running waits for its own timeout, and work already accepted by Azure is "
    "not cancelled."
)


def _install_stop_handler(
    stop_requested: threading.Event,
) -> Callable[[], None]:
    """Ask a running deployment to stop when the terminal sends SIGINT.

    The handler records the request and says what will happen. It does not
    raise, because a raised `KeyboardInterrupt` would unwind through workers
    that are still using scratch files and would abandon outcomes already
    observed. A repeated interrupt repeats the same bounded expectation
    rather than forcing an unsafe exit.

    `signal.signal` only works on the main thread, so an embedded caller on
    another thread keeps its own signal disposition and passes an explicit
    `stop_requested` event instead. Returns the callable that restores the
    previous disposition.

    The guidance is written straight to stderr rather than through the
    progress reporter, because taking that reporter's lock inside a signal
    handler could deadlock the thread the signal interrupted.
    """
    if threading.current_thread() is not threading.main_thread():
        return lambda: None

    def request_stop(signum: int, frame: FrameType | None) -> None:
        stop_requested.set()
        print(_STOP_GUIDANCE, file=sys.stderr, flush=True)

    try:
        previous = signal.signal(signal.SIGINT, request_stop)
    except (OSError, ValueError):  # pragma: no cover - host restriction
        return lambda: None

    def restore() -> None:
        signal.signal(signal.SIGINT, previous)

    return restore


# A cancelled GitHub Actions step gets 2.5 seconds after SIGTERM, and
# scripts/fleet_process.py waits 5 seconds, before they kill the process.
_TERMINATION_WAIT_SECONDS = 1.5


def _silence_output() -> None:
    """Point standard output and standard error at the null device, for every thread.

    The termination handler calls it first: the calls it then ends fail on
    their Site threads, which would report it while the launchers exit.
    """
    try:
        null = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return
    try:
        for descriptor in (1, 2):
            try:
                os.dup2(null, descriptor)
            except OSError:
                pass
    finally:
        # Started with descriptor 1 or 2 closed, the null device took its number.
        if null not in (1, 2):
            os.close(null)


def _end_after_termination(signum: int) -> None:
    """Stop every Azure CLI tree, then exit with 128 plus the signal number.

    `_terminate` has already silenced the output.
    """
    try:
        process_supervision.stop_every_tree(_TERMINATION_WAIT_SECONDS)
    finally:
        os._exit(128 + signum)


class _TerminationWorker:
    """Ends Site Ops for a termination that interrupted a start, on a thread started in advance.

    The handler then never starts a thread, which could fail and leave the
    interrupted start's launcher running.
    """

    def __init__(self) -> None:
        self._signum: int | None = None
        # A low-level lock, which a handler can release without taking any other lock.
        self._wake = _thread.allocate_lock()
        self._wake.acquire()
        threading.Thread(target=self._run, name="siteops-termination", daemon=True).start()

    def _run(self) -> None:
        self._wake.acquire()
        if self._signum is not None:
            _end_after_termination(self._signum)

    def end(self, signum: int) -> None:
        self._signum = signum
        self.close()

    def close(self) -> None:
        try:
            self._wake.release()
        except RuntimeError:
            pass


_TERMINATION_WORKER: _TerminationWorker | None = None
# Taken by the first termination, never released: Site Ops exits while it holds it.
_TERMINATING = _thread.allocate_lock()


def _install_termination_handler() -> Callable[[], None]:
    """End every Azure CLI process tree when Site Ops is asked to terminate.

    Each Azure CLI call runs in its own process tree, so a SIGTERM or SIGHUP
    sent to Site Ops' process group does not reach it. The handler ends every
    tree, including those of calls on Site threads, then exits at once with
    status 128 plus the signal number, the status a shell reported when the
    signal ended Site Ops. It ignores Ctrl+C before anything else, so a
    Ctrl+C after that changes nothing, and once the first termination signal
    has begun the exit, a second one changes nothing either. Once the handler
    runs, standard output and standard error go to the null device, so no
    thread writes anything from then on, including a Site thread whose call
    the handler ended. Until Python runs it on the main thread, other threads
    write as usual. Writing the interrupted run result would wait for calls
    in progress, which a supervisor's grace does not allow. A thread started
    here ends Site Ops when the signal interrupts the start of a call. SIGINT
    keeps `_install_stop_handler` until a termination begins. A SIGTERM or
    SIGHUP that Site Ops inherits as ignored stays ignored, and one with a
    handler installed outside Python keeps that handler, so that signal does
    not end the trees.

    Like that handler it applies only on the main thread, so an embedded
    caller keeps its own disposition and can call
    `process_supervision.stop_every_tree` itself. Returns the callable that
    restores the previous dispositions. Raises `RuntimeError`, with nothing
    installed, when that thread cannot start: without it, a termination
    during the start of a call could exit and leave that call running. A
    signal whose handler raises while the handlers go in, such as a Ctrl+C
    that `signal.signal` runs first, propagates once the handlers set so far
    are back and the thread is released. Restoring puts every handler back
    and releases the thread before such an error propagates. A released
    thread ends on its own, so it can outlive the call by a moment.
    """
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    global _TERMINATION_WORKER, _TERMINATING
    previous = {}

    def restore() -> None:
        global _TERMINATION_WORKER, _TERMINATING
        interrupted = None
        try:
            for signum, disposition in previous.items():
                while True:
                    try:
                        signal.signal(signum, disposition)
                    except (OSError, TypeError, ValueError):
                        pass
                    except BaseException as error:
                        # A signal that arrived, such as a Ctrl+C, ran first and raised before the
                        # change, so the change is made again and the error raised once all are back.
                        interrupted = interrupted or error
                        continue
                    break
        finally:
            _TERMINATION_WORKER = None
            _TERMINATING = _thread.allocate_lock()
            worker.close()
        if interrupted is not None:
            raise interrupted

    worker = _TerminationWorker()
    try:
        _TERMINATION_WORKER = worker
        _TERMINATING = _thread.allocate_lock()
        for name in ("SIGTERM", "SIGHUP"):
            signum = getattr(signal, name, None)
            if signum is None:
                continue
            current = signal.getsignal(signum)
            # A signal the caller ignores stays ignored, as `nohup` relies on for SIGHUP. A handler
            # installed outside Python reads as None and stays too, since Python could not put it back.
            if current is signal.SIG_IGN or current is None:
                continue
            try:
                previous[signum] = signal.signal(signum, _terminate)
            except (OSError, ValueError):  # pragma: no cover - host restriction
                pass
    except BaseException:
        # Such as a Ctrl+C that `signal.signal` ran first: what was set goes back and the worker ends.
        restore()
        raise

    return restore


def _ignore_interrupts() -> Any:
    """Ignore SIGINT from now on, and return the handler to restore, or None.

    `signal.signal` first runs a SIGINT that arrived but has not run yet,
    under the handler it replaces, so Python's own handler can raise
    `KeyboardInterrupt` here, with SIGINT unchanged. One that arrives as the
    change takes effect does not run, and CPython reports it on standard
    error as an ignored `OSError`. None means SIGINT keeps its handler, off
    the main thread or when the system refuses, or that the replaced handler
    was installed outside Python.
    """
    try:
        return signal.signal(signal.SIGINT, signal.SIG_IGN)
    except (OSError, ValueError):
        return None


def _terminate(signum: int, frame: FrameType | None) -> None:
    # First, before the latch: from here Ctrl+C changes nothing, and one that
    # Python runs here under its own handler raises with nothing taken, so a
    # later termination signal still ends Site Ops.
    interrupts = _ignore_interrupts()
    # A later SIGTERM or SIGHUP returns at once, so it neither extends the wait,
    # changes the exit status nor runs a second exit beside the first. It can
    # arrive on a main thread that a first one holds after an interrupted start.
    if not _TERMINATING.acquire(blocking=False):
        return
    dispatched = False
    try:
        # Before Site Ops starts stopping, after which other threads report the calls it ends.
        _silence_output()
        worker = _TERMINATION_WORKER
        if worker is not None and process_supervision.stop_after_start_on_this_thread():
            # The signal interrupted this thread while it started a call. The worker
            # ends Site Ops once that start finishes, so its tree ends with the rest,
            # and this thread then waits for the exit, so it cannot write a result first.
            worker.end(signum)
            dispatched = True
            return
        dispatched = True
        _end_after_termination(signum)
    finally:
        if not dispatched:
            # Something ended this handler before it began the exit, so a later
            # termination signal still can, and Ctrl+C acts as it did before.
            _TERMINATING.release()
            if interrupts is not None:
                try:
                    signal.signal(signal.SIGINT, interrupts)
                except (OSError, ValueError):
                    pass


def _require_interactive_deployment(args: argparse.Namespace) -> None:
    if getattr(args, "yes", False):
        return
    if (
        getattr(args, "output", "plain") == "json"
        or is_redaction_enabled()
        or any(os.environ.get(name) for name in ("CI", "GITHUB_ACTIONS", "TF_BUILD"))
        or not sys.stdin.isatty() or not sys.stderr.isatty()
    ):
        raise ValueError(
            "Noninteractive deployment requires --yes. Use `plan` to inspect without deploying."
        )


def cmd_deploy(args: argparse.Namespace, orchestrator: Orchestrator) -> int:
    """Prepare once, obtain deployment consent and execute that reviewed plan."""
    try:
        json_output, projection = _output_settings(args)
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    try:
        manifest_path = _command_manifest(args, report_errors=False)
    except (ManifestSelectionError, BrowseError) as error:
        if not json_output:
            _write_manifest_error(error)
            return 1
        if not _diagnosed(error):
            raise
        result = preparation_failure_result(_manifest_failure(error, PlanIntent.EXECUTABLE))
        _write_run_result(result, json_output=json_output, projection=projection)
        return result.exit_code

    if _names_explicit_site(args):
        # Read first, so an invalid interface is refused as validation refuses it, not as an input failure.
        try:
            orchestrator.content_interface()
        except (ContentError, ArtifactError) as error:
            if json_output and not _diagnosed(error):
                raise
            result = preparation_failure_result(_failure_plan(error, PlanIntent.EXECUTABLE))
            _write_run_result(result, json_output=json_output, projection=projection)
            return result.exit_code
    try:
        explicit_site = _explicit_site(args, manifest_path, orchestrator)
    except (OSError, ValueError, yaml.YAMLError) as error:
        if json_output and not _diagnosed(error, reading_content=True):
            raise
        if _is_cancelled_read(error):
            failed = _explicit_site_failure(args, error, intent=PlanIntent.EXECUTABLE)
            result = RunResult.from_sites(
                (), elapsed=0.0, interrupted=True,
                diagnostics=preparation_failure_result(failed).diagnostics,
            )
            _write_run_result(result, json_output=json_output, projection=projection)
            return result.exit_code
        if json_output:
            failed = _explicit_site_failure(args, error, intent=PlanIntent.EXECUTABLE)
            result = preparation_failure_result(failed)
            _write_run_result(result, json_output=True, projection=projection)
            return result.exit_code
        print(f"Error: {_multiline_text(_guided_error_detail(error))}", file=sys.stderr)
        return 1

    # Preparation: everything that can refuse the deployment before anything
    # is submitted. Its expected errors produce an invalid result.
    confirming = not getattr(args, "yes", False)
    try:
        _progress(args)(ProgressEvent(
            kind=ProgressEventKind.PHASE_STARTED, phase=ProgressPhase.PREPARATION,
        ))
        site_options = {"sites": [explicit_site]} if explicit_site is not None else {}
        with _plan_warnings(confirming and not is_redaction_enabled()) as warnings:
            with _preparation_heartbeat(args):
                prepared = orchestrator.build_plan(
                    manifest_path,
                    selector=getattr(args, "selector", None),
                    parallel_override=getattr(args, "parallel", None),
                    intent=PlanIntent.EXECUTABLE,
                    **site_options,
                )
            if not prepared.executable:
                raise PlanNotExecutableError(prepared)
            orchestrator.check_execution(prepared)
            confirming = confirming and bool(prepared.plan.targets)
            if confirming:
                _require_interactive_deployment(args)
                rendered = render_plain_plan(
                    prepared, redacted=False, width=terminal.line_width(sys.stderr),
                    warnings=warnings.lines() if warnings is not None else (),
                )
        if confirming:
            print("\n".join(_content_text(line) for line in rendered.split("\n")), file=sys.stderr, end="")
            print("Deploy this plan? [y/N] ", file=sys.stderr, end="", flush=True)
            if sys.stdin.readline().strip().casefold() not in {"y", "yes"}:
                print("Deployment cancelled. No operations were submitted.", file=sys.stderr)
                return 130
        else:
            print(
                _prepared_sites_line(args, len(prepared.plan.targets), explicit=explicit_site is not None),
                file=sys.stderr,
            )
        revalidate = getattr(args, "revalidate_content", None)
        if revalidate is not None:
            revalidate()
    except KeyboardInterrupt:
        print("Deployment cancelled. No operations were submitted.", file=sys.stderr)
        return 130
    except (
        CompositionError, ParameterSelectionError, MultipleSubscriptionSitesError, ExecutionSettingError,
    ) as e:
        if isinstance(e, MultipleSubscriptionSitesError):
            detail = (
                "Only one Site without a resource group is allowed per subscription."
                if is_redaction_enabled()
                else str(e)
            )
        elif isinstance(e, CompositionError):
            detail = report_composition_error(e)
        elif isinstance(e, ParameterSelectionError):
            detail = report_parameter_selection_error(e)
        else:
            detail = str(e)
        print(f"\nError: {_multiline_text(detail)}\n", file=sys.stderr)
        if not json_output:
            return 1
        result = preparation_failure_result(_failure_plan(e, PlanIntent.EXECUTABLE))
        _write_run_result(result, json_output=True, projection=projection)
        return result.exit_code
    except PlanNotExecutableError as e:
        if json_output:
            result = preparation_failure_result(e.result)
            _write_run_result(result, json_output=True, projection=projection)
            return result.exit_code
        print(
            f"\nError: "
            f"{_multiline_text(e.message(redacted=is_redaction_enabled()))}\n",
            file=sys.stderr,
        )
        return 1
    except ArtifactError as error:
        if json_output and not _diagnosed(error):
            raise
        result = preparation_failure_result(_failure_plan(error, PlanIntent.EXECUTABLE))
        _write_run_result(result, json_output=json_output, projection=projection)
        return result.exit_code

    # Execution: from here only the run result reports what happened. An error
    # that escapes it writes no result, because work may have been submitted.
    stop_requested = threading.Event()
    restore_signal_handler = _install_stop_handler(stop_requested)
    _record_command_output(execution_started=True)
    try:
        result = orchestrator.execute_plan(
            prepared,
            progress=_progress(args),
            stop_requested=stop_requested,
        )
    except KeyboardInterrupt:
        print("Execution was interrupted. Inspect the Sites before retrying.", file=sys.stderr)
        return 130
    finally:
        restore_signal_handler()

    _write_run_result(result, json_output=json_output, projection=projection)
    return result.exit_code


def _write_run_result(
    result: RunResult,
    *,
    json_output: bool,
    projection: PlanProjection,
) -> None:
    if json_output:
        print(
            serialize_run_json(result, projection, engine_version=__version__, warnings=_command_warnings()),
            end="",
        )
        _record_command_output(document_written=True)
    else:
        print(
            render_plain_run(result, redacted=is_redaction_enabled()),
            end="",
        )


def _write_validation_result(
    result: ValidationResult,
    *,
    json_output: bool,
    projection: PlanProjection,
) -> None:
    if json_output:
        print(serialize_validation_json(
            result, projection, engine_version=__version__, warnings=_command_warnings(),
        ), end="")
        _record_command_output(document_written=True)
    else:
        print(render_plain_validation(result, redacted=is_redaction_enabled()),
              file=sys.stderr if result.exit_code else sys.stdout, end="")


def _note_superseded_verbose(
    args: argparse.Namespace, requested: bool, command: str, flag: str, output: str
) -> None:
    """Say where the output moved when `-v` is used to ask for it.

    `-v` used to select this output and now controls log verbosity only, so the
    obvious retry after the old spelling fails is `-v`, which succeeds and
    prints nothing. Written to stderr so a pipeline capturing stdout is
    unaffected, and printed on the way in so it is visible before the run's own
    output.
    """
    if getattr(args, "verbose", False) and not requested:
        print(
            f"Note: `-v` sets log verbosity. To print {output}, "
            f"run `siteops {command} ... {flag}`.",
            file=sys.stderr,
        )


def cmd_validate(args: argparse.Namespace, orchestrator: Orchestrator) -> int:
    """Validate manifest structure and static references without resource reads."""
    selector = getattr(args, "selector", None)

    try:
        json_output, projection = _output_settings(args)
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    manifest_path = None
    manifest = None
    try:
        manifest_path = _command_manifest(args, report_errors=False)
        manifest = orchestrator.load_manifest(manifest_path)
        explicit_site = _explicit_site(args, manifest_path, orchestrator)
    except (ManifestSelectionError, BrowseError) as error:
        if not json_output:
            _write_manifest_error(error)
            return 1
        if not _diagnosed(error):
            raise
        code = error.code if isinstance(error, ManifestSelectionError) else _browse_code(error)
        result = ValidationResult((ContentDiagnostic(code, str(error), "manifest"),), "incomplete")
    except (ValueError, OSError, yaml.YAMLError) as error:
        if json_output and not _diagnosed(error, reading_content=True):
            raise
        issue = diagnostic_from_error(
            error, subject="site" if getattr(args, "site_file", None) else "manifest", source=manifest_path,
        )
        if isinstance(error, ArtifactError):
            issue = ContentDiagnostic(error.code, _error_text(error), "workspace")
        elif isinstance(error, (ResourceReadError, ResourceInputError)):
            issue = replace(issue, code=error.code)
        elif isinstance(error, ExplicitSiteConflict):
            issue = replace(issue, code="plan.targeting.conflict")
        result = ValidationResult(
            (issue,),
            "incomplete", manifest_name=manifest.name if manifest is not None else None,
            source_path=manifest_path,
        )
    else:
        site_options = {"sites": [explicit_site]} if explicit_site is not None else {}
        result = orchestrator.validate(manifest_path, selector=selector, manifest=manifest, **site_options)
    _write_validation_result(result, json_output=json_output, projection=projection)
    if not json_output and not result.exit_code and result.target_resolution == "not-requested":
        print(
            "  Note: library manifest (no `sites:` or `selector:`). "
            "Pass `-l <key>=<value>` at deploy time, or run "
            "`siteops validate <manifest> -l ...` to exercise resolution.\n"
        )
    return result.exit_code


def _origin_suffix(prov: dict[str, str] | None, key: str) -> str:
    """Format the `# <origin>` suffix for a leaf line.

    Returns an empty string when `prov` is None or the key is not in
    the map, such as a scalar within a list element. The leaf renders as
    today.
    """
    if prov is None:
        return ""
    origin = prov.get(key)
    if origin is None:
        return ""
    return f"  # {_content_text(origin)}"


# Substrings (case-insensitive) that mark a config key as carrying a secret.
# Values under a matching key are redacted in `siteops sites` output so a
# secret supplied via sites.local / SITE_OVERRIDES (e.g. an SP password) does
# not print to the terminal. Display-only: deploy still uses the real value.
_SENSITIVE_KEY_SUBSTRINGS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "credential",
    "apikey",
    "accountkey",
    "accesskey",
    "privatekey",
    "connectionstring",
    "sastoken",
)
_REDACTED = "***"


def _is_sensitive_key(key: str) -> bool:
    """True if a config key name indicates its value is a secret."""
    lowered = key.lower()
    return any(token in lowered for token in _SENSITIVE_KEY_SUBSTRINGS)


def _redact_sensitive(value: Any, key: Any = None) -> Any:
    """Return a copy of `value` with secret-keyed entries replaced by `***`.

    Display-only redaction for all `siteops sites` output formats.
    A value is redacted when its own key matches `_is_sensitive_key`, except
    booleans: a sensitive-looking key with a bool value is a toggle, not a
    secret (e.g. `enableSecretSync: false`), so it is left as-is. The whole
    subtree under a sensitive key is replaced so a nested credential object is
    fully masked. The real value is never mutated.

    Args:
        value: The value to redact (dict, list, or scalar).
        key: The key this value sits under, or None at the root / in a list.

    Returns:
        A redacted deep copy.
    """
    if isinstance(key, str) and _is_sensitive_key(key) and not isinstance(value, bool):
        return _REDACTED
    if isinstance(value, dict):
        return {k: _redact_sensitive(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_sensitive(item) for item in value]
    return value


def _yaml_value(value: Any) -> str:
    """Show a value on one line as YAML writes it inline, such as `false` or `[a, b]`."""
    if isinstance(value, str) and value == _REDACTED:
        return value
    try:
        text = yaml.safe_dump(
            value, default_flow_style=True, allow_unicode=True,
            width=2**31 - 1, sort_keys=False,
        ).removesuffix("\n").removesuffix("\n...")
    except yaml.YAMLError:
        text = str(value)
    if "\n" in text:
        text = json.dumps(value, ensure_ascii=False, default=str)
    return _content_text(text)


def _print_value(
    value: Any,
    indent: int = 6,
    prov: dict[str, str] | None = None,
    key_prefix: str = "",
) -> None:
    """Recursively print a value with proper indentation.

    Scalars and simple lists use inline YAML spelling. When `prov` is
    provided, every leaf line is appended with a `# <origin>` comment showing
    the source file the value came from.

    Args:
        value: The value to print (can be dict, list, or scalar)
        indent: Number of spaces for indentation
        prov: Optional provenance map (dotted key to origin label).
        key_prefix: Dotted-key prefix accumulated through recursion.
    """
    prefix = " " * indent
    if isinstance(value, dict):
        for k, v in value.items():
            sub_key = f"{key_prefix}.{k}" if key_prefix else k
            label = _content_text(str(k))
            if isinstance(v, dict) and v:
                print(f"{prefix}{label}:")
                _print_value(v, indent + 2, prov=prov, key_prefix=sub_key)
            elif isinstance(v, list) and v and not all(
                isinstance(item, (str, int, float, bool, type(None))) for item in v
            ):
                print(f"{prefix}{label}:{_origin_suffix(prov, sub_key)}")
                for i, item in enumerate(v):
                    if isinstance(item, dict):
                        print(f"{prefix}  [{i}]:")
                        _print_value(item, indent + 4, prov=prov, key_prefix=f"{sub_key}.{i}")
                    else:
                        print(f"{prefix}  - {_yaml_value(item)}")
            else:
                print(f"{prefix}{label}: {_yaml_value(v)}{_origin_suffix(prov, sub_key)}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            if isinstance(item, dict):
                print(f"{prefix}[{i}]:")
                _print_value(item, indent + 2)
            else:
                print(f"{prefix}- {_yaml_value(item)}")
    else:
        print(f"{prefix}{_yaml_value(value)}")


def _site_document(site: Site) -> dict[str, Any]:
    """Build the private inspection document without exporting hidden model fields."""
    resolved: dict[str, Any] = {
        "apiVersion": "siteops/v1",
        "kind": "Site",
        "name": site.name,
    }
    if site.required_features:
        resolved["requiredFeatures"] = list(site.required_features)
    resolved["subscription"] = site.subscription
    if site.resource_group:
        resolved["resourceGroup"] = site.resource_group
    resolved["location"] = site.location
    if site.labels:
        resolved["labels"] = site.labels
    if site.parameters:
        resolved["parameters"] = _redact_sensitive(site.parameters)
    if site.properties:
        resolved["properties"] = _redact_sensitive(site.properties)
    return resolved


def _require_json_mapping_keys(value: Any) -> None:
    """Reject YAML keys that JSON would silently coerce to different identities."""
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("JSON object keys must be strings.")
        for item in value.values():
            _require_json_mapping_keys(item)
    elif isinstance(value, list):
        for item in value:
            _require_json_mapping_keys(item)


def _site_rows(sites: list[Site]) -> list[str]:
    """One aligned line per Site: name, location, resource group and labels."""
    rows = [("Name", "Location", "Resource group", "Labels")]
    for site in sites:
        rows.append((
            _content_text(site.name),
            _content_text(site.location),
            _content_text(site.resource_group) if site.resource_group else "(subscription)",
            _content_text(", ".join(
                f"{key}={value}" for key, value in sorted(site.labels.items())
            )),
        ))
    widths = [max(len(row[column]) for row in rows) for column in range(3)]
    return [
        "  " + "  ".join(
            (*(row[column].ljust(widths[column]) for column in range(3)), row[3])
        ).rstrip()
        for row in rows
    ]


def cmd_sites(args: argparse.Namespace, orchestrator: Orchestrator) -> int:
    """List available sites in the workspace.

    A bare `siteops sites` lists every site. Pass a positional `name`
    (filename without extension, or the internal `name:` field) to
    scope to one site, equivalent to `-l name=<NAME>`. Every format uses the
    same inheritance and overlay resolution. Plain output lists several
    Sites one per line and shows one selected Site, or every Site with
    `--show-sources`, in full. YAML emits one Site document per match,
    while JSON emits one array regardless of the match count.
    These are private inspection views with sensitive-key masking, not
    publication projections or lossless exports.
    """
    output_format = getattr(args, "output", "plain")
    show_sources = getattr(args, "show_sources", False)
    if show_sources and output_format != "plain":
        print("Error: --show-sources requires --output plain.", file=sys.stderr)
        return 1

    # Positional `name` is sugar for `-l name=<NAME>`. Combining the two
    # forms is rejected so a confusing override path cannot exist.
    name_arg = getattr(args, "name", None)
    selector_str = getattr(args, "selector", None)
    if name_arg and selector_str:
        print(
            "Error: pass either the positional `name` or `-l name=<value>`, not both.",
            file=sys.stderr,
        )
        return 1
    if name_arg:
        selector_str = f"name={name_arg}"

    # Filter by selector if provided
    if selector_str:
        try:
            selector = parse_selector(selector_str)
        except ValueError as e:
            detail = "Invalid Site selector." if is_redaction_enabled() else str(e)
            print(f"\nError: {_multiline_text(detail)}\n", file=sys.stderr)
            return 1
        # Use filter_sites for parity with deploy: trusted-file fast
        # path resolves path-form names like `regions/eu/munich-dev`.
        # Labels match as the Site files write them, since `sites`
        # inspects Site files without opening content.
        try:
            sites = orchestrator.filter_sites(selector, as_written=True)
        except (ValueError, FileNotFoundError) as e:
            # `sites` is the command an operator reaches for to find out why a
            # site was rejected, so it has to report that rather than raise
            # through as a traceback.
            print(f"\nError: {_multiline_text(report_site_load_error(e))}\n", file=sys.stderr)
            return 1
    else:
        try:
            sites = orchestrator.load_all_sites()
        except (ValueError, FileNotFoundError) as e:
            print(f"\nError: {_multiline_text(report_site_load_error(e))}\n", file=sys.stderr)
            return 1

    if orchestrator.skipped_sites:
        if is_redaction_enabled():
            print("\n".join(render_diagnostics(
                failure.diagnostic.document() for failure in orchestrator.skipped_sites
            )), file=sys.stderr)
        else:
            print(f"\n{terminal.WARNING} Skipped {len(orchestrator.skipped_sites)} Site(s) due to errors:",
                  file=sys.stderr)
            for failure in orchestrator.skipped_sites:
                first, *rest = terminal.sanitize_lines(failure.diagnostic.private_detail)
                print(f"  {terminal.BULLET} {_content_text(failure.name)}: {first}", file=sys.stderr)
                for line in rest:
                    print(f"    {line}", file=sys.stderr)

    if not sites:
        if orchestrator.skipped_sites:
            # Reported before the two cases below, since both of those describe
            # a workspace that has nothing to offer. Here it has site files and
            # every one of them was rejected, which is a different problem with
            # a different fix.
            names = (
                "<site identities omitted>"
                if is_redaction_enabled()
                else ", ".join(_content_text(name) for name, _ in orchestrator.skipped_sites)
            )
            print(
                f"\nError: No Site could be loaded. "
                f"{len(orchestrator.skipped_sites)} Site file(s) were rejected "
                f"({names}). Fix those files rather than adding a new Site.\n",
                file=sys.stderr,
            )
            return 1
        if selector_str:
            # Operator explicitly asked for a target set (positional
            # `name` or `-l`) and got nothing. Exit non-zero so wrapper
            # scripts and `&&`-chained commands surface the failure
            # instead of silently treating "0 sites" as success.
            message = (
                "Error: No Sites matched the selector."
                if is_redaction_enabled()
                else f"Error: No Sites matched the selector: {_content_text(selector_str)}"
            )
            print(f"\n{message}\n", file=sys.stderr)
            return 1
        if output_format == "plain":
            print("\nNo Sites found in the workspace.\n")
            return 0

    if orchestrator.skipped_sites:
        # A site that does not load is one the operator expected to be here.
        # The names are already reported above. This makes the shortfall
        # visible to a wrapper script and to CI rather than only to a reader.
        print(
            f"Error: {len(orchestrator.skipped_sites)} Site(s) could not be "
            f"loaded, so this listing is incomplete. Correct the Site loading diagnostics.",
            file=sys.stderr,
        )
        return 1

    if sites and is_redaction_enabled():
        print(
            "Error: Site inspection output is private and unavailable while output "
            "redaction is enabled. For an authorized private destination, set "
            "SITEOPS_REDACT_OUTPUT=0.",
            file=sys.stderr,
        )
        return 1

    if output_format in {"yaml", "json"}:
        documents = [_site_document(site) for site in sorted(sites, key=lambda s: s.name)]
        if output_format == "json":
            try:
                _require_json_mapping_keys(documents)
                serialized = json.dumps(documents, indent=2, allow_nan=False) + "\n"
            except (TypeError, ValueError):
                print(
                    "Error: Resolved Site values cannot be represented as JSON. "
                    "Use --output yaml to inspect YAML values.",
                    file=sys.stderr,
                )
                return 1
        else:
            serialized = yaml.safe_dump_all(
                documents, sort_keys=False, default_flow_style=False,
            )
        print(serialized, end="")
        return 0

    _note_superseded_verbose(
        args, show_sources, "sites", "--show-sources", "the source file of each value"
    )

    ordered = sorted(sites, key=lambda s: s.name)
    for line in terminal.heading(f"Sites ({len(ordered)})", blank_after=False):
        print(line)
    if selector_str:
        print(f"  Selector: {_content_text(selector_str)}")
    print()

    if len(ordered) > 1 and not show_sources:
        for line in _site_rows(ordered):
            print(line)
        print()
        print("  Run `siteops sites NAME` for the resolved configuration of one Site.")
        print()
        return 0

    for site in ordered:
        # With --show-sources, re-load with provenance so each leaf line
        # can be annotated with the source file the value came from
        # (after inherits + overlay merge). Skipped otherwise
        # to keep the bare listing fast.
        prov: dict[str, str] | None = None
        if show_sources:
            try:
                _, prov = orchestrator.load_site_with_provenance(site.name)
            except (FileNotFoundError, ValueError) as e:
                print(f"  {_content_text(site.name)}  # provenance unavailable: {_content_text(str(e))}")
                continue

        print(f"  {_content_text(site.name)}")
        if site.required_features:
            print(f"    requiredFeatures:{_origin_suffix(prov, 'requiredFeatures')}")
            for feature in site.required_features:
                print(f"      - {_yaml_value(feature)}")
        print(f"    subscription:   {_yaml_value(site.subscription)}{_origin_suffix(prov, 'subscription')}")
        if site.resource_group:
            print(
                f"    resourceGroup:  {_yaml_value(site.resource_group)}"
                f"{_origin_suffix(prov, 'resourceGroup')}"
            )
        print(f"    location:       {_yaml_value(site.location)}{_origin_suffix(prov, 'location')}")

        if site.labels:
            print("    labels:")
            for key, value in sorted(site.labels.items()):
                print(
                    f"      {_content_text(str(key))}: {_yaml_value(value)}"
                    f"{_origin_suffix(prov, f'labels.{key}')}"
                )

        if site.properties:
            print("    properties:")
            _print_value(_redact_sensitive(site.properties), indent=6, prov=prov, key_prefix="properties")

        if site.parameters:
            print("    parameters:")
            _print_value(_redact_sensitive(site.parameters), indent=6, prov=prov, key_prefix="parameters")

        print()

    return 0


_EXTRA_SITES_DIRS_ENV = "SITEOPS_EXTRA_SITES_DIRS"


def _resolve_extra_sites_dirs(cli_dirs: list[Path] | None) -> list[Path]:
    """Resolve extra trusted site dirs from CLI flag and/or env var.

    Precedence: `--extra-sites-dir` wins over `SITEOPS_EXTRA_SITES_DIRS`.
    When both are provided, an INFO log records that the env var was ignored.

    The env var is parsed using `os.pathsep` (`;` on Windows, `:` on
    Unix) to match platform conventions for `PATH`-style variables. Empty
    segments are skipped so trailing separators are tolerated.

    Args:
        cli_dirs: Directories supplied via the `--extra-sites-dir` flag,
            or `None` if the flag was not used.

    Returns:
        List of paths to pass to `Orchestrator`. Empty list when neither
        source provides a value.
    """
    env_raw = os.environ.get(_EXTRA_SITES_DIRS_ENV, "")
    env_dirs = [Path(p) for p in env_raw.split(os.pathsep) if p]

    if cli_dirs:
        if env_dirs:
            print(
                f"Note: {_EXTRA_SITES_DIRS_ENV} env var ignored "
                f"(`--extra-sites-dir` takes precedence).",
                file=sys.stderr,
            )
        return list(cli_dirs)
    return env_dirs


def _parse_parallel(value: str) -> int:
    """Parse the `--parallel` value, accepting friendly aliases for unlimited.

    Accepts:
        max, auto, 0   -> 0 (unlimited)
        any positive int -> that int
        negative ints  -> argparse error

    The `0` form is preserved for backward compatibility but `max` reads
    more naturally for the no-cap case (the integer 0 is easy to misread
    as "no parallelism").
    """
    lowered = value.lower()
    if lowered in ("max", "auto"):
        return 0
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"--parallel must be a non-negative integer or 'max' / 'auto', got {value!r}"
        )
    if n < 0:
        raise argparse.ArgumentTypeError("--parallel must be >= 0")
    return n


class _ExactArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, allow_abbrev=False, **kwargs)


class _SingleValueOption(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        seen = getattr(namespace, "_single_values_seen", None)
        if seen is None:
            seen = set()
            namespace._single_values_seen = seen
        if self.dest in seen:
            raise argparse.ArgumentError(self, "may be supplied only once")
        seen.add(self.dest)
        setattr(namespace, self.dest, values)


def _auto_discover_workspace(start: Path) -> Path | None:
    """Auto-discover a workspace from `start` when -w was not supplied.

    Two cases siteops can resolve unambiguously:

      1. `start` itself looks like a workspace (has `sites/` and
         `manifests/` subdirs).
      2. `start` contains a `workspaces/` subdir with exactly one entry
         that has the workspace shape.

    Returns the resolved workspace Path on success. Returns None when
    the discovery is ambiguous or no workspace shape is found, and the
    caller falls back to using `start` directly (preserving the prior
    "default to cwd" behavior).
    """
    if (start / "sites").is_dir() and (start / "manifests").is_dir():
        return start
    workspaces_dir = start / "workspaces"
    if not workspaces_dir.is_dir():
        return None
    candidates = [
        d for d in sorted(workspaces_dir.iterdir())
        if d.is_dir() and (d / "sites").is_dir() and (d / "manifests").is_dir()
    ]
    if len(candidates) == 1:
        return candidates[0]
    return None


_SELECTOR_HELP = (
    "Select Sites by label, for example `environment=prod` or `name=munich-dev`. "
    "Repeatable: multiple `-l` flags AND-combine across distinct keys. "
    "Duplicate `name=` values OR-combine. Any other duplicate key is an "
    "error. `name=` accepts the basename, the relative path under a trusted "
    "`sites/` directory, or the file's internal `name:` field."
)
_TARGET_SELECTOR_HELP = (
    f"{_SELECTOR_HELP} With --site-file, --input-file or --input, the explicit "
    "Site must match every term instead, and `name=` compares its `name:` field."
)

# One description of what --source accepts. Each command adds what it selects.
_SOURCE_HELP = "Approved source name or github:OWNER/REPO locator"

_PARALLEL_HELP = (
    "Maximum Sites deployed at once: a positive integer, or 0, max or auto for "
    "no limit. Overrides the manifest's `parallel` setting."
)

_INPUT_HELP = (
    "Typed answer that is not secret, as NAME=VALUE or NAME=KEY=VALUE for one "
    "map entry (repeatable, overrides --input-file, map entries merge with it "
    "key by key)"
)

_ROOT_EPILOG = """
Global options such as -w, --project and --approved-source go before the command.

Examples:
  # Enroll the official content source once, then deploy AIO to one Arc cluster.
  siteops source enroll official
  siteops deploy aio-install --source "official@<release>" --input "cluster=<Arc-cluster-resource-ID>"
  # Inspect the typed inputs a manifest accepts.
  siteops inputs aio-install --source "official@<release>"
  # Pin a release in an operator project, then plan for selected Sites.
  siteops --approved-source official project pin ./factory --release <release>
  siteops --approved-source official --project ./factory plan aio-install -l name=plant-two,name=plant-three
  # Author content in a local checkout.
  siteops -w workspaces/iot-operations plan aio-install --input "cluster=<Arc-cluster-resource-ID>"

Environment:
  SITEOPS_REDACT_OUTPUT     1 withholds private details from output, 0 shows them.
                            Redaction is on by default when GITHUB_ACTIONS or
                            TF_BUILD is set.
  CI, GITHUB_ACTIONS,       When any is set, deploy requires --yes.
  TF_BUILD
  SITEOPS_CACHE_DIR         Absolute path of the content cache.
  SITEOPS_TEMP_DIR          Absolute parent directory for temporary files.
  SITEOPS_EXTRA_SITES_DIRS  Additional trusted Site directories, separated like
                            PATH. --extra-sites-dir takes precedence.
  SITEOPS_ARC_PROXY_WAIT    Seconds to wait for the Arc proxy (default 180).
  SITEOPS_ARC_PROXY_MAX_PORT_RETRIES
                            Arc proxy attempts when a port is in use (default 3).
  SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS
                            Polling errors in a row that stop a wait step
                            (default 10).
  SITEOPS_TELEMETRY_OPTOUT  1, true or yes turns off the usage data Site Ops
                            adds to Azure CLI requests.
  GH_TOKEN                  Optional GitHub token for source metadata requests.
  LOCALAPPDATA (Windows), XDG_CONFIG_HOME and XDG_CACHE_HOME
                            Locate approved sources and the default cache.
"""


def _global_option_hint(parser: argparse.ArgumentParser, args: argparse.Namespace, extras: list[str]) -> str | None:
    """Name global options given after the command, with the order that works."""
    usage = {
        option: f"{option} {action.metavar}" if action.metavar else option
        for action in parser._actions
        if action.option_strings and action.dest not in {"help", "version"}
        for option in action.option_strings
    }
    found = []
    for token in extras:
        option = token.split("=", 1)[0]
        if option not in usage and not token.startswith("--"):
            option = token[:2]
        if option in usage and option not in found:
            found.append(option)
    if not found:
        return None
    command = args.command or "COMMAND"
    group = getattr(args, f"{command}_command", None)
    if group:
        command += f" {group}"
    names = " and ".join(found)
    subject = f"{names} is a global option" if len(found) == 1 else f"{names} are global options"
    placement = " ".join(usage[option] for option in found)
    return f"{subject}. Put {'it' if len(found) == 1 else 'them'} before the command: siteops {placement} {command} ..."


def main() -> None:
    """Main entry point for the Site Ops CLI.

    On the main thread, a termination signal ends every Azure CLI call
    before Site Ops exits. A program that runs this in its own process keeps
    that guarantee when its own signal handlers only request a shutdown,
    which its ordinary code then carries out. A handler that raises while a
    termination runs can cut it short, before it ends the calls or before it
    exits. A program that needs such a handler runs Site Ops as a separate
    process.
    """
    if process_supervision.sigchld_ignored():
        # Left ignored, the kernel would reap each process Site Ops starts as it
        # exits, so a failed tool would read as a success and a timed-out tool's
        # process group could not be stopped. A handler is never inherited, so
        # code in this process installed it. It stays, and
        # `process_supervision.process_tree` refuses while it does.
        try:
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        except ValueError:
            # Off the main thread, where `process_supervision.process_tree` refuses instead.
            pass
    try:
        restore_termination_handler = _install_termination_handler()
    except RuntimeError:
        # Before any command starts a tool, which a termination could then leave running.
        print(
            "Error: Site Ops could not start the thread that ends its Azure CLI calls when it is asked "
            "to terminate, so it did not run the command. Retry when the system can start more threads.",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        _main()
    finally:
        restore_termination_handler()


def _main() -> None:
    # Reconfigure stdout/stderr to UTF-8 so the status glyphs render on
    # Windows consoles defaulting to cp1252. `reconfigure` is a no-op
    # when the stream is already UTF-8.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass
    parser = _ExactArgumentParser(
        prog="siteops",
        description="Azure Site Ops: multi-site Azure IaC orchestration.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_ROOT_EPILOG,
    )
    parser.add_argument("--version", action="version", version=f"siteops {__version__}")
    parser.add_argument(
        "-w",
        "--workspace",
        type=Path,
        action=_SingleValueOption,
        metavar="PATH",
        default=None,
        help=(
            "Local content directory. Overrides project package content without "
            "changing project Sites or its workspace pin. With --source, "
            "selects a workspace path inside that source instead. Without a project or -w, "
            "uses local workspace discovery from the current directory."
        ),
    )
    parser.add_argument(
        "--extra-sites-dir",
        dest="extra_sites_dirs",
        action="append",
        type=Path,
        default=None,
        metavar="DIR",
        help=(
            "Additional trusted Site directory (repeatable). Takes precedence "
            "over SITEOPS_EXTRA_SITES_DIRS."
        ),
    )
    parser.add_argument(
        "--project", type=Path, action=_SingleValueOption, metavar="DIRECTORY",
        help="Operator project directory for Sites and an optional workspace pin (a path, not a name)",
    )
    parser.add_argument(
        "--trust-policy", type=Path, action=_SingleValueOption, metavar="FILE",
        help=(
            "Local verification policy for published content. With --trusted-root, "
            "an alternative to an approved source."
        ),
    )
    parser.add_argument(
        "--trusted-root", type=Path, action=_SingleValueOption, metavar="FILE",
        help=(
            "Local trusted root snapshot for the trust policy. With --trust-policy, "
            "an alternative to an approved source."
        ),
    )
    parser.add_argument(
        "--approved-source", action=_SingleValueOption, metavar="NAME",
        help=(
            "Approved source that verifies a workspace pin, `project pin` or a "
            "--source github:OWNER/REPO locator. Content commands can instead name "
            "it in --source NAME@RELEASE."
        ),
    )

    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show debug logging.",
    )

    subparsers = parser.add_subparsers(dest="command")

    p_browse = subparsers.add_parser(
        "browse",
        help="Discover and inspect manifests",
        description=(
            "List and inspect manifests and their authored guidance without loading "
            "Sites, compiling templates or contacting deployment services. Reads a "
            "local workspace or a project's pinned package, or with --source, the "
            "published index of an approved source or repository."
        ),
    )
    p_browse.add_argument("name", nargs="?", help="Manifest name or path")
    p_browse.add_argument("--search", help="Case-insensitive text filter")
    p_browse.add_argument("--tag", action="append", default=[], help="Required tag (repeatable)")
    p_browse.add_argument("--category", help="Exact authored category")
    p_browse.add_argument(
        "--include-partials", action="store_true",
        help="Include partials, the manifests written to be included by other manifests",
    )
    p_browse.add_argument("--limit", type=int, help="Maximum inventory rows (positive integer)")
    p_browse.add_argument(
        "--output", choices=("plain", "json"), default="plain",
        help="Private output format (default: plain)",
    )
    p_browse.add_argument(
        "--source", action=_SingleValueOption, metavar="SOURCE[@REF]",
        help=(
            f"{_SOURCE_HELP} whose published index to read. Add @REF or use --ref "
            "for a branch, tag or commit."
        ),
    )
    p_browse.add_argument(
        "--ref", action=_SingleValueOption,
        help="Branch, tag or commit for --source (default: the repository's default branch)",
    )
    cache_mode = p_browse.add_mutually_exclusive_group()
    cache_mode.add_argument(
        "--refresh", action="store_true", help="Resolve the remote reference again before browsing",
    )
    cache_mode.add_argument(
        "--offline-content", dest="offline", action="store_true",
        help="Make no source requests: use cached index metadata with --source, or a cached project package and proof",
    )
    p_inputs = subparsers.add_parser(
        "inputs",
        help="Inspect the typed inputs of a manifest",
        description=(
            "Inspect the declared input contract. Complete answers preview "
            "one resolved Site without writing it. --example writes an "
            "incomplete answer file, and --save-site explicitly keeps a Site."
        ),
    )
    p_inputs.add_argument("manifest", help="Manifest name or path")
    p_inputs.add_argument(
        "--output", choices=("plain", "json"), default="plain",
        help="Input contract and optional private Site preview format (default: plain)",
    )
    p_inputs.add_argument(
        "--example", type=Path, action=_SingleValueOption, metavar="FILE",
        help="Write incomplete required answers and any resource ID that can derive them",
    )
    p_inputs.add_argument(
        "--input-file", type=Path, action=_SingleValueOption, metavar="FILE",
        help="Typed answers to preview or save one Site (no file written without --save-site)",
    )
    p_inputs.add_argument(
        "--input", dest="input_values", action="append", metavar="NAME=VALUE",
        help=_INPUT_HELP,
    )
    p_inputs.add_argument(
        "--save-site", type=Path, action=_SingleValueOption, metavar="FILE",
        help="Write a validated Site to a new file, checking selected Site identities before saving",
    )
    p_inputs.add_argument(
        "--read-resources", action="store_true",
        help="Read supplied ARM IDs and declared related resources before previewing the Site. Related reads stay in the parent resource's subscription and resource group",
    )
    p_inputs.add_argument(
        "--offline-content", dest="offline", action="store_true",
        help="Use the pinned package and proof already in cache, without source requests",
    )

    p_sites = subparsers.add_parser(
        "sites",
        help="List and inspect Sites",
        description=(
            "List selected Site configuration from the operator project or local workspace. Plain output "
            "shows several Sites one per line. Pass a positional name (filename or internal `name:`) "
            "to show one Site's resolved configuration."
        ),
    )
    p_sites.add_argument(
        "name",
        nargs="?",
        default=None,
        help=(
            "Site to show: its filename without extension, or its internal "
            "`name:` field. Equivalent to `-l name=<NAME>`."
        ),
    )
    p_sites.add_argument(
        "-l",
        "--selector",
        action="append",
        default=None,
        metavar="KEY=VALUE",
        help=_SELECTOR_HELP,
    )
    p_sites.add_argument(
        "--show-sources",
        action="store_true",
        help=(
            "Annotate every leaf with the source file the value came from "
            "after inheritance and overlays. Plain output only (default: false)."
        ),
    )
    p_sites.add_argument(
        "--output",
        choices=("plain", "yaml", "json"),
        default="plain",
        help=(
            "Private inspection format: plain display, YAML Site documents, or "
            "a JSON array. Masking sensitive keys does not make output safe to "
            "publish (default: plain)."
        ),
    )

    # validate command
    p_validate = subparsers.add_parser(
        "validate",
        help="Validate manifest structure and static references",
        description=(
            "Validate manifest syntax, files, and static references. "
            "Use `siteops plan MANIFEST --describe` for the plan shape "
            "without compiling."
        ),
    )
    p_validate.add_argument("manifest", help="Manifest name or path")
    p_validate.add_argument(
        "-l",
        "--selector",
        action="append",
        default=None,
        metavar="KEY=VALUE",
        help=_TARGET_SELECTOR_HELP,
    )
    _add_output_options(p_validate, "Validation result format (default: plain).")

    # plan command
    p_plan = subparsers.add_parser(
        "plan",
        help="Prepare and preflight a deployment plan",
        description=(
            "Validate, resolve, compile, and preflight a deployment plan "
            "without executing it."
        ),
    )
    p_plan.add_argument("manifest", help="Manifest name or path")
    p_plan.add_argument(
        "-l",
        "--selector",
        action="append",
        default=None,
        metavar="KEY=VALUE",
        help=_TARGET_SELECTOR_HELP,
    )
    p_plan.add_argument(
        "--describe",
        action="store_true",
        help=(
            "Show the plan shape without compiling templates or checking "
            "local tools (default: false)."
        ),
    )
    p_plan.add_argument(
        "-p",
        "--parallel",
        type=_parse_parallel,
        action=_SingleValueOption,
        default=None,
        metavar="N",
        help=f"{_PARALLEL_HELP} Recorded in the plan.",
    )
    _add_output_options(p_plan, "Plan output format (default: plain).", plan=True)

    # deploy command
    p_deploy = subparsers.add_parser(
        "deploy",
        help="Deploy a manifest to its Sites",
        description=(
            "Prepare and review deployment to one or more Sites, then confirm "
            "execution of that same plan. Use --yes for unattended deployment. "
            "Ctrl-C asks the run to stop and waits for the calls already in "
            "progress to return or reach their own timeout."
        ),
    )
    p_deploy.add_argument("manifest", help="Manifest name or path")
    p_deploy.add_argument(
        "--yes",
        action="store_true",
        help=(
            "Confirm deployment without an interactive prompt. Validation, "
            "approved source checks and target prerequisites still apply."
        ),
    )
    p_deploy.add_argument(
        "-l",
        "--selector",
        action="append",
        default=None,
        metavar="KEY=VALUE",
        help=_TARGET_SELECTOR_HELP,
    )
    p_deploy.add_argument(
        "-p",
        "--parallel",
        type=_parse_parallel,
        action=_SingleValueOption,
        default=None,
        metavar="N",
        help=_PARALLEL_HELP,
    )
    _add_output_options(p_deploy, "Final result format. JSON requires --yes (default: plain).")
    for command in (p_plan, p_deploy, p_validate):
        command.add_argument(
            "--site-file", type=Path, action=_SingleValueOption, metavar="FILE",
            help="Complete standalone Site file, used as the only Site instead of manifest targeting",
        )
        command.add_argument(
            "--input-file", type=Path, action=_SingleValueOption, metavar="FILE",
            help="Typed answers for the selected manifest's input contract",
        )
        command.add_argument(
            "--input", dest="input_values", action="append", metavar="NAME=VALUE",
            help=_INPUT_HELP,
        )
        command.add_argument(
            "--offline-content", dest="offline", action="store_true",
            help="Use the pinned package and proof already in cache, without source requests",
        )
    for command in (p_plan, p_deploy, p_validate, p_inputs):
        command.add_argument(
            "--source", dest="content_source", action=_SingleValueOption, metavar="SOURCE@RELEASE",
            help=(
                f"{_SOURCE_HELP}, with @RELEASE. Uses that verified published release "
                "directly instead of a workspace pin."
            ),
        )

    p_project = subparsers.add_parser(
        "project", help="Pin or show a project's published release",
        description=(
            "Pin a verified published release for an operator project, or show the "
            "current pin. Project Sites are not changed."
        ),
    )
    project_commands = p_project.add_subparsers(dest="project_command")
    for name, help_text in (
        ("pin", "Acquire an explicit release and atomically record its workspace selection"),
        ("show", "Show the recorded workspace selection without acquiring or verifying package content"),
    ):
        description = help_text
        if name == "pin":
            description = (
                "Acquire and verify an explicit workspace release, then atomically create or "
                "replace DIRECTORY/siteops.pin without changing Sites. Supply global "
                "--approved-source NAME, or independent global --trust-policy FILE and "
                "--trusted-root FILE options before 'project pin'."
            )
        command = project_commands.add_parser(name, help=help_text, description=description)
        command.add_argument("directory", nargs="?", type=Path, default=Path("."),
                             metavar="DIRECTORY", help="Operator project directory (default: current directory)")
        command.add_argument("--output", choices=("plain", "json"), default="plain",
                             help="Output format (default: plain)")
        if name == "pin":
            command.add_argument("--source", metavar="SOURCE[@RELEASE]",
                                 action=_SingleValueOption,
                                 help=f"{_SOURCE_HELP} to pin. Add @RELEASE or use --release. "
                                      "Omit it when global --approved-source NAME selects the source.")
            command.add_argument("--release", metavar="RELEASE",
                                 action=_SingleValueOption,
                                 help="Published release tag (or add @RELEASE to --source)")
            command.add_argument("--release-workspace", metavar="PATH",
                                 action=_SingleValueOption,
                                 help="Workspace path listed in the release descriptor, required when several are listed")

    p_source = subparsers.add_parser(
        "source", help="Enroll, inspect or remove approved sources",
        description=(
            "Manage approved sources: the publishers whose verified releases Site Ops "
            "accepts. Approved sources are kept in your user configuration, outside "
            "projects and packages."
        ),
    )
    source_commands = p_source.add_subparsers(dest="source_command")
    for name, help_text in (
        ("enroll", "Enroll or renew an approved source"),
        ("show", "Inspect one approved source in a private destination"),
        ("list", "List approved source names in a private destination"),
        ("remove", "Remove one approved source without changing a workspace pin"),
    ):
        description = help_text
        if name == "enroll":
            description += (
                ". Without trust files, Site Ops accepts the publisher's releases built from "
                "its main branch for 30 days, using the current trusted root from GitHub CLI. "
                "Rerun to renew. For a custom policy, supply global --trust-policy FILE and "
                "--trusted-root FILE before 'source enroll'."
            )
        command = source_commands.add_parser(name, help=help_text, description=description)
        if name != "list":
            command.add_argument(
                "name", metavar="NAME",
                help="Approved source name: lowercase letters, digits and hyphens",
            )
        if name == "enroll":
            command.add_argument(
                "--source", action=_SingleValueOption, metavar="github:OWNER/REPO",
                help="Repository to enroll, without a release (default: the publisher already "
                     "enrolled as NAME, otherwise the official Scale Kit publisher)",
            )

    p_index = subparsers.add_parser(
        "index", help="For content authors: build a public content index",
        description=(
            "For content authors: generate deterministic index files in the selected "
            "local workspace. Nothing is published remotely."
        ),
    )
    p_index.add_argument(
        "--public", action="store_true",
        help="Publish the authored descriptions in the index (required)",
    )
    p_index.add_argument(
        "--for-source", choices=("github",), help="Include optional freshness identities for a source adapter"
    )
    p_index.add_argument(
        "--check", action="store_true", help="Compare generated files without writing them"
    )

    p_cache = subparsers.add_parser(
        "cache", help="Inspect or remove cached content",
        description=(
            "Inspect the private content cache, or remove one entry. "
            "SITEOPS_CACHE_DIR selects the cache directory."
        ),
    )
    cache_commands = p_cache.add_subparsers(dest="cache_command")
    for name, help_text in (
        ("list", "List cached storage without verifying content or contacting sources"),
        ("remove", "Remove one cached entry, refusing active use and preserving project configuration"),
    ):
        command = cache_commands.add_parser(name, help=help_text, description=help_text)
        command.add_argument("--output", choices=("plain", "json"), default="plain",
                             help="Output format (default: plain)")
        if name == "list":
            command.add_argument("--kind", choices=("package", "proof", "metadata"),
                                 help="Limit inspection to one cache entry kind")
            command.add_argument("--id", help="Complete cache entry ID, used with --kind")
            command.add_argument("--limit", type=int, default=100, help="Maximum rows to inspect (default: 100)")
        else:
            command.add_argument("kind", choices=("package", "proof", "metadata"),
                                 help="Cache entry kind, as shown by cache list")
            command.add_argument("id", help="Complete lowercase entry ID from cache list")

    args, extras = parser.parse_known_args()
    if extras:
        hint = _global_option_hint(parser, args, extras)
        if hint is not None:
            parser.exit(2, f"{parser.prog}: error: {hint}\n")
        parser.error(f"unrecognized arguments: {' '.join(extras)}")
    for group, group_parser in (
        (None, parser), ("project", p_project), ("source", p_source), ("cache", p_cache),
    ):
        if args.command == group and (group is None or getattr(args, f"{group}_command") is None):
            group_parser.print_help(sys.stderr)
            sys.exit(2)
    if hasattr(args, "_single_values_seen"):
        del args._single_values_seen
    if args.command == "deploy":
        try:
            _require_interactive_deployment(args)
        except ValueError as error:
            parser.error(str(error))
    if (
        getattr(args, "content_source", None) is not None
        and args.command in {"plan", "deploy", "validate"} and args.project is None
        and not (args.site_file or args.input_file or args.input_values)
    ):
        parser.error("Direct content requires explicit Site inputs or --project for configured Sites.")

    # Flatten repeatable -l/--selector (action="append" gives a list) into
    # a single comma-joined string. Joining is safe because parse_selector
    # enforces the name-OR and non-name-duplicate rules over the merged
    # input, and every downstream caller consumes a string.
    if hasattr(args, "selector"):
        args.selector = _merge_selector_strings(getattr(args, "selector", None))

    # Setup logging - use verbose from subcommand if available, otherwise False
    verbose = getattr(args, "verbose", False)
    setup_logging(verbose)

    if args.command == "browse":
        sys.exit(cmd_browse(args))
    if args.command == "index":
        sys.exit(cmd_index(args))
    if args.command == "project":
        sys.exit(cmd_project(args))
    if args.command == "source":
        sys.exit(cmd_source(args))
    if args.command == "cache":
        sys.exit(cmd_cache(args))

    extra_sites_dirs = _resolve_extra_sites_dirs(args.extra_sites_dirs)
    commands = {
        "deploy": cmd_deploy,
        "plan": cmd_plan,
        "validate": cmd_validate,
        "inputs": cmd_inputs,
        "sites": cmd_sites,
    }
    if args.command in {"plan", "deploy", "validate"}:
        try:
            _output_settings(args)
        except ValueError as error:
            print(f"Error: {error}", file=sys.stderr)
            sys.exit(1)
    command_invoked = False
    # The context replaces args.workspace, so note a -w choice first.
    workspace_option = args.workspace is not None
    with _recording_command_output():
        try:
            with open_command_context(**_context_options(args)) as context:
                args.workspace = context.workspace
                binding = context.package.bind(args.manifest) if context.package is not None else None
                args.package_binding = binding
                args.revalidate_content = context.revalidate
                if (context.project is not None or context.source is not None) and args.command != "sites":
                    selected = context.source or (context.pin.selection if context.pin is not None else None)
                    if selected is not None:
                        if is_redaction_enabled():
                            print("Source: verified workspace.", file=sys.stderr)
                        else:
                            print(
                                f"Source: {_content_text(selected.source.reference)} "
                                f"@ {_content_text(selected.source.release)}, "
                                f"workspace {_content_text(selected.entry.workspace)} (verified package)",
                                file=sys.stderr,
                            )
                    else:
                        print("Source: local workspace override. Operator configuration comes from the project.",
                              file=sys.stderr)
                options: dict[str, Any] = {}
                if context.project is not None or context.package is not None:
                    options["site_config_root"] = context.site_root
                if binding is not None:
                    options["materialized_package"] = binding
                orchestrator = Orchestrator(
                    workspace=context.workspace,
                    extra_trusted_sites_dirs=extra_sites_dirs, **options,
                )
                command_invoked = True
                with azure_cli_run(_official_manifest(context, binding, workspace_option=workspace_option)):
                    exit_code = commands[args.command](args, orchestrator)
        except KeyboardInterrupt:
            print(
                "Deployment cancelled. No operations were submitted."
                if args.command == "deploy" and not command_invoked
                else "Command interrupted. Inspect any changes before retrying.",
                file=sys.stderr,
            )
            exit_code = 130
        except (FileNotFoundError, ValueError) as error:
            detail = _error_text(error) if isinstance(error, ArtifactError) or not is_redaction_enabled() else "Command preparation failed."
            print(f"Error: {_multiline_text(detail)}", file=sys.stderr)
            if isinstance(error, ManifestSelectionError) and not is_redaction_enabled():
                for choice in error.paths:
                    print(f"Explicit path: {_content_text(explicit_manifest_reference(choice))}", file=sys.stderr)
            _write_failure_document(args, error)
            exit_code = 1
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
