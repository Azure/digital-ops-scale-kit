# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Regenerate a file copied from another repository from its upstream-files.yaml entry.

The script fetches the upstream file at the recorded commit, checks its
SHA-256, applies the recorded changes, writes the copy with a header naming
its source, commit and license, and records the copy's SHA-256. An image
change whose target names a tag without a digest is pinned to the digest the
registry serves for that tag. A copy whose entry records `edits` keeps its
content: the script updates its header and pinned images and records it.
Maintainers run it by hand, and tests/test_upstream_files.py checks the result
offline.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import re
import ssl
import sys
from dataclasses import replace
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, OpenerDirector, Request, build_opener

# PYTHONSAFEPATH omits the script directory, so the sibling module is found
# through an explicit path entry.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import upstream_files  # noqa: E402
from upstream_files import ImageChange, Upstream, UpstreamFile, UpstreamFileError  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MAX_UPSTREAM_BYTES = 1024 * 1024
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
TIMEOUT_SECONDS = 30
MANIFEST_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
_COMMIT = re.compile(r"[0-9a-f]{40}")


class RefreshError(Exception):
    """The copy could not be refreshed. Nothing was written."""


class _RefuseRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RefreshError(
            f"{req.full_url} answered with a redirect. Only the recorded location is read."
        )


def https_opener() -> OpenerDirector:
    """An opener that verifies TLS 1.2 or newer and refuses redirects."""
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return build_opener(_RefuseRedirects(), HTTPSHandler(context=context))


def fetch(
    opener: OpenerDirector,
    url: str,
    *,
    limit: int,
    accept: str | None = None,
) -> tuple[bytes, Message]:
    """Read one bounded HTTPS response body without credentials.

    Raises:
        RefreshError: the request failed, redirected or exceeded `limit` bytes.
    """
    if not url.startswith("https://"):
        raise RefreshError(f"{url} is not an HTTPS URL.")
    request = Request(url, headers={"Accept": accept} if accept else {}, method="GET")
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            if response.status != 200:
                raise RefreshError(f"{url} returned HTTP {response.status}.")
            body = response.read(limit + 1)
            headers = response.headers
    except HTTPError as error:
        error.close()
        raise RefreshError(f"{url} returned HTTP {error.code}.") from None
    except (URLError, OSError) as error:
        raise RefreshError(f"{url} could not be read: {getattr(error, 'reason', error)}.") from None
    if len(body) > limit:
        raise RefreshError(f"{url} returned more than {limit} bytes.")
    return body, headers


def resolve_image(opener: OpenerDirector, reference: str) -> tuple[str, list[str]]:
    """Pin `registry/repository:tag` to the digest of the manifest the registry serves.

    The digest is computed from the manifest bytes and must equal the digest
    the registry reports. Returns the pinned reference and the platforms an
    index covers.

    Raises:
        RefreshError: the tag is missing or the registry response is inconsistent.
    """
    image = upstream_files.parse_image(reference)
    if image.registry is None or image.tag is None or image.digest is not None:
        raise RefreshError(
            f"Name the registry and tag to pin, such as mcr.microsoft.com/<repository>:<tag>, "
            f"not '{reference}'."
        )
    url = f"https://{image.registry}/v2/{image.repository}/manifests/{image.tag}"
    try:
        body, headers = fetch(
            opener, url, limit=MAX_MANIFEST_BYTES, accept=", ".join(MANIFEST_TYPES)
        )
    except RefreshError as error:
        raise RefreshError(
            f"Tag '{image.tag}' of {image.name} could not be resolved. {error}"
        ) from None
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    reported = headers.get("Docker-Content-Digest")
    if reported is not None and reported != digest:
        raise RefreshError(
            f"{url} reported digest {reported}, but its manifest hashes to {digest}."
        )
    media_type = (headers.get("Content-Type") or "").split(";", 1)[0].strip()
    if media_type not in MANIFEST_TYPES:
        raise RefreshError(f"{url} returned '{media_type}', which is not an image manifest.")
    try:
        document = json.loads(body)
    except ValueError:
        raise RefreshError(f"{url} returned a manifest that is not JSON.") from None
    platforms = []
    for row in document.get("manifests", []) if isinstance(document, dict) else []:
        platform = row.get("platform", {}) if isinstance(row, dict) else {}
        parts = [platform.get("os"), platform.get("architecture"), platform.get("variant")]
        version = f" {platform['os.version']}" if platform.get("os.version") else ""
        platforms.append("/".join(str(part) for part in parts if part) + version)
    return f"{image.name}:{image.tag}@{digest}", platforms


def _local_path(root: Path, entry: UpstreamFile) -> Path:
    path = root.joinpath(*entry.path.split("/"))
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        raise RefreshError(f"'{entry.path}' resolves outside the repository.") from None
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise RefreshError(f"'{entry.path}' must be a regular file.")
    if not path.parent.is_dir():
        raise RefreshError(f"The directory for '{entry.path}' does not exist.")
    return path


def _fetch_upstream(opener: OpenerDirector, entry: UpstreamFile, out) -> bytes:
    body, _ = fetch(opener, entry.upstream.download_url, limit=MAX_UPSTREAM_BYTES)
    digest = hashlib.sha256(body).hexdigest()
    if entry.upstream.sha256 is not None and digest != entry.upstream.sha256:
        raise RefreshError(
            f"{entry.upstream.download_url} has SHA-256 {digest}, "
            f"but {upstream_files.RECORD_NAME} records {entry.upstream.sha256}."
        )
    out(f"Fetched {entry.upstream.path} at {entry.upstream.commit} (SHA-256 {digest}).")
    return body


def _pin_images(opener: OpenerDirector, entry: UpstreamFile, out) -> tuple[ImageChange, ...]:
    changes = []
    for change in entry.images:
        if upstream_files.parse_image(change.target).digest is None:
            pinned, platforms = resolve_image(opener, change.target)
            covered = f" for {', '.join(platforms)}" if platforms else ""
            out(f"Pinned {change.target} to {pinned}{covered}.")
            change = replace(change, target=pinned)
        changes.append(change)
    return tuple(changes)


def _edited_copy(local: Path, entry: UpstreamFile, updated: UpstreamFile) -> bytes:
    """The edited copy on disk, with its header and newly pinned images updated.

    Raises:
        RefreshError: the copy is missing, lacks its header or does not use a recorded image.
    """
    if not local.exists():
        raise RefreshError(f"'{entry.path}' records edits, so write the file before recording it.")
    text = upstream_files.lf_text(local.read_bytes(), entry.path)
    header = upstream_files.render_header(updated)
    for current in (upstream_files.render_header(entry), header):
        if text.startswith(current):
            text = header + text[len(current):]
            break
    else:
        raise RefreshError(
            f"'{entry.path}' must start with the header that {upstream_files.RECORD_NAME} "
            f"gives it:\n{header}"
        )
    images = upstream_files.image_references(text)
    pinned = []
    for before, after in zip(entry.images, updated.images):
        current = before.target if before.target in images else _repinned(entry.path, images, before.target)
        if current != after.target:
            pinned.append(replace(after, source=current))
    return upstream_files.apply_image_changes(text, tuple(pinned)).encode("utf-8")


def _repinned(path: str, images: list[str], target: str) -> str:
    """The one image in an edited copy that a new record target for the same repository replaces.

    Raises:
        RefreshError: the copy uses no image, or more than one, from that repository.
    """
    def name(reference: str) -> str | None:
        try:
            return upstream_files.parse_image(reference).name
        except UpstreamFileError:
            return None

    matches = sorted({image for image in images if name(image) == name(target)})
    if not matches:
        raise RefreshError(f"'{path}' does not use {target}, which its entry records.")
    if len(matches) > 1:
        raise RefreshError(
            f"'{path}' uses {', '.join(matches)}, so its entry's {target} could replace more "
            "than one. Write the new image into the copy, then run this script again."
        )
    return matches[0]


def _require_sources(entry: UpstreamFile, upstream: Upstream, upstream_bytes: bytes) -> None:
    """Check that the upstream file still uses each image that an edited copy's entry replaces.

    Raises:
        RefreshError: a recorded `from` image is absent from the upstream file.
    """
    images = upstream_files.image_references(upstream_files.lf_text(upstream_bytes, "The upstream file"))
    stale = [change.source for change in entry.images if change.source not in images]
    if stale:
        raise RefreshError(
            f"{upstream.path} at {upstream.commit} no longer uses {', '.join(stale)}, which "
            f"{upstream_files.RECORD_NAME} records as `from`. Update the image changes in its entry."
        )


def refresh(
    path: str,
    *,
    commit: str | None = None,
    check: bool = False,
    root: Path = ROOT,
    opener: OpenerDirector | None = None,
    out=print,
) -> bool:
    """Regenerate one copy and its entry. Returns whether either differs from what is on disk.

    With `check`, nothing is written. With `commit`, the copy is updated to that
    upstream commit and the upstream diff is printed for review. A copy with
    edits keeps its content, so port that diff into it by hand.

    Raises:
        RefreshError: the copy could not be refreshed. Nothing was written.
        UpstreamFileError: the record or the upstream file does not follow the convention.
    """
    opener = opener or https_opener()
    record_path = root / upstream_files.RECORD_NAME
    record_text = upstream_files.lf_text(record_path.read_bytes(), upstream_files.RECORD_NAME)
    entries = upstream_files.parse_record(record_text, complete=False)
    wanted = path.replace("\\", "/")
    entry = next((item for item in entries if item.path == wanted), None)
    if entry is None:
        raise RefreshError(f"{upstream_files.RECORD_NAME} has no entry for '{wanted}'.")
    local = _local_path(root, entry)

    upstream_bytes = _fetch_upstream(opener, entry, out)
    upstream = replace(entry.upstream, sha256=hashlib.sha256(upstream_bytes).hexdigest())
    if commit is not None and commit != entry.upstream.commit:
        if not _COMMIT.fullmatch(commit):
            raise RefreshError(
                "Pass a full 40 character lowercase commit SHA, such as one from "
                f"`git ls-remote {entry.upstream.repository} refs/heads/main`."
            )
        moved = replace(entry.upstream, commit=commit, sha256=None)
        new_bytes = _fetch_upstream(opener, replace(entry, upstream=moved), out)
        diff = difflib.unified_diff(
            upstream_files.lf_text(upstream_bytes, "The upstream file").splitlines(keepends=True),
            upstream_files.lf_text(new_bytes, "The upstream file").splitlines(keepends=True),
            f"{entry.upstream.path}@{entry.upstream.commit}",
            f"{entry.upstream.path}@{commit}",
        )
        out("".join(diff) or f"{entry.upstream.path} is identical at both commits.")
        upstream = replace(moved, sha256=hashlib.sha256(new_bytes).hexdigest())
        upstream_bytes = new_bytes

    updated = replace(entry, upstream=upstream, images=_pin_images(opener, entry, out))
    if entry.edits is None:
        content = upstream_files.render_copy(updated, upstream_bytes)
    else:
        _require_sources(entry, upstream, upstream_bytes)
        content = _edited_copy(local, entry, updated)
    updated = replace(updated, sha256=hashlib.sha256(content).hexdigest())
    new_record = upstream_files.render_record(
        tuple(updated if item is entry else item for item in entries)
    )
    current = local.read_bytes() if local.exists() else None
    try:
        copy_changed = current is None or (
            upstream_files.lf_text(current, entry.path) != content.decode("utf-8")
        )
    except UpstreamFileError:
        copy_changed = True
    record_changed = new_record != record_text

    if check:
        for changed, name in (
            (copy_changed, entry.path),
            (record_changed, upstream_files.RECORD_NAME),
        ):
            out(f"{name} {'differs from' if changed else 'matches'} its refreshed content.")
        return copy_changed or record_changed
    if copy_changed:
        local.write_bytes(content)
    if record_changed:
        record_path.write_bytes(new_record.encode("utf-8"))
    out(f"{entry.path} {'updated' if copy_changed else 'unchanged'}, SHA-256 {updated.sha256}.")
    out(f"{upstream_files.RECORD_NAME} {'updated' if record_changed else 'unchanged'}.")
    return copy_changed or record_changed


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("path", help=f"Path of the copy, as listed in {upstream_files.RECORD_NAME}")
    parser.add_argument(
        "--commit",
        help="Update the copy to this full upstream commit SHA and print the upstream diff",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Report whether the copy and its entry are current, without writing. Exits 1 on drift",
    )
    args = parser.parse_args()
    try:
        changed = refresh(args.path, commit=args.commit, check=args.check)
    except (RefreshError, UpstreamFileError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 1 if args.check and changed else 0


if __name__ == "__main__":
    sys.exit(main())
