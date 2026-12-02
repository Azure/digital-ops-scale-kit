"""Files copied from other repositories match the record that pins their source.

`upstream-files.yaml` lists each copy. The record checks run offline over every
entry, so a copy cannot drift from its pinned upstream commit, lose its license
header or reference a floating container image. The refresh checks drive
`scripts/refresh-upstream-file.py` through its real opener chain with a closed
HTTPS handler, so no request leaves the process.
"""

import hashlib
import importlib.util
import io
import json
import re
import sys
from email.message import Message
from pathlib import Path
from urllib.request import BaseHandler
from urllib.response import addinfourl

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import upstream_files  # noqa: E402
from upstream_files import UpstreamFileError  # noqa: E402

RECORD = ROOT / upstream_files.RECORD_NAME


def _entries():
    try:
        text = upstream_files.lf_text(RECORD.read_bytes(), RECORD.name)
        return upstream_files.parse_record(text, complete=False)
    except UpstreamFileError:
        # test_record_is_complete_and_canonical reports the error.
        return ()


ENTRIES = _entries()


def _text(entry):
    return upstream_files.lf_text((ROOT / entry.path).read_bytes(), entry.path)


def test_record_is_complete_and_canonical():
    text = upstream_files.lf_text(RECORD.read_bytes(), RECORD.name)
    entries = upstream_files.parse_record(text)

    assert entries, "The record lists no copies, so the checks below cover nothing."
    assert text == upstream_files.render_record(entries), (
        f"{RECORD.name} differs from its canonical form. Run "
        f"{upstream_files.REFRESH_COMMAND} for the changed entry."
    )


_COPIED_HEADER = re.compile(r"^(?:#|//)[ \t]*(?:Copied|Adapted) from ", re.MULTILINE)
_SCANNED_SUFFIXES = {".bicep", ".json", ".k8s", ".ps1", ".py", ".sh", ".yaml", ".yml"}


def test_every_copied_workspace_file_is_recorded():
    """A workspace file whose header names a repository it came from has an entry."""
    copied = sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "workspaces").rglob("*")
        if path.is_file()
        and path.suffix in _SCANNED_SUFFIXES
        and _COPIED_HEADER.search(
            "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[:10])
        )
    )

    assert copied, "No copied workspace file was found, so this check covers nothing."
    unrecorded = sorted(set(copied) - {entry.path for entry in ENTRIES})
    assert not unrecorded, (
        f"Record these copies in {RECORD.name} and run {upstream_files.REFRESH_COMMAND}: "
        f"{unrecorded}"
    )


@pytest.mark.parametrize("entry", ENTRIES, ids=lambda entry: entry.path)
def test_copy_matches_its_recorded_sha256(entry):
    copy = ROOT / entry.path
    assert copy.is_file(), f"{entry.path} is listed in {RECORD.name} but does not exist."
    assert upstream_files.text_sha256(copy.read_bytes(), entry.path) == entry.sha256, (
        f"{entry.path} differs from the copy {RECORD.name} records. Change it "
        f"through the record and {upstream_files.REFRESH_COMMAND}."
    )


@pytest.mark.parametrize("entry", ENTRIES, ids=lambda entry: entry.path)
def test_copy_header_names_its_source_commit_and_license(entry):
    text = _text(entry)
    header = text.split("\n\n", 1)[0]

    assert text.startswith(upstream_files.render_header(entry))
    for expected in (
        entry.upstream.repository,
        entry.upstream.commit,
        entry.upstream.path,
        entry.copyright,
        f"SPDX-License-Identifier: {entry.license}",
    ):
        assert expected in header, f"The header of {entry.path} omits {expected!r}."


@pytest.mark.parametrize("entry", ENTRIES, ids=lambda entry: entry.path)
def test_copy_has_no_floating_images(entry):
    """Each image keeps a digest or a version tag, and each recorded change is applied.

    An upstream version tag may stay unchanged, so a copy can match objects an
    earlier deployment applied from the same upstream file. Some fields, such
    as a Job's pod template, cannot change in place.
    """
    images = upstream_files.image_references(_text(entry))

    floating = [image for image in images if upstream_files.is_floating(image)]
    assert not floating, (
        f"{entry.path} references floating images: {floating}. "
        f"Pin them with an image change in {RECORD.name}."
    )
    for change in entry.images:
        assert change.target in images, f"{entry.path} does not use {change.target}."
        assert change.source not in images, f"{entry.path} still uses {change.source}."


@pytest.mark.parametrize("entry", ENTRIES, ids=lambda entry: entry.path)
def test_copy_license_notice_ships_with_packages(entry):
    """A copy under this repository's license and copyright is covered by `LICENSE`.

    Any other copy needs its notice in `ThirdPartyNotices.txt`, the other
    license file that release declarations package with the workspace.
    """
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    license_id = re.search(r'^license = "([^"]+)"$', project, re.MULTILINE).group(1)
    copyrights = {
        line.strip()
        for line in (ROOT / "LICENSE").read_text(encoding="utf-8").splitlines()
        if line.startswith("Copyright")
    }
    if entry.license == license_id and entry.copyright in copyrights:
        return
    notices = (ROOT / "ThirdPartyNotices.txt").read_text(encoding="utf-8")
    assert entry.upstream.repository in notices, (
        f"{entry.path} is licensed {entry.license} by '{entry.copyright}'. "
        f"Add the notice from {entry.upstream.repository} to ThirdPartyNotices.txt."
    )


@pytest.mark.parametrize(
    ("reference", "floating"),
    [
        ("mcr.microsoft.com/iotedge/opc-plc", True),
        ("mcr.microsoft.com/iotedge/opc-plc:latest", True),
        ("mcr.microsoft.com/iotedge/opc-plc:latest-arm32v7", True),
        ("mcr.microsoft.com/iotedge/opc-plc:preview", True),
        ("mcr.microsoft.com/oss/kubernetes/kubectl:v1.27.1", False),
        ("mcr.microsoft.com/iotedge/opc-plc:latest@sha256:" + "1" * 64, False),
        ("localhost:5000/app@sha256:" + "1" * 64, False),
    ],
)
def test_floating_images_lack_a_digest_and_a_version_tag(reference, floating):
    assert upstream_files.is_floating(reference) is floating


UPSTREAM = (
    b"apiVersion: v1\nkind: Pod\nspec:\n  containers:\n"
    b"  - name: app\n    image: registry.example/app:latest\n"
)
MANIFEST = json.dumps({
    "schemaVersion": 2,
    "mediaType": "application/vnd.oci.image.index.v1+json",
    "manifests": [
        {"digest": "sha256:" + "4" * 64, "platform": {"os": "linux", "architecture": "amd64"}},
    ],
}).encode()
COMMIT = "a" * 40
RAW = f"https://raw.githubusercontent.com/example/upstream/{COMMIT}/deploy.yaml"
TAG = "https://registry.example/v2/app/manifests/1.2.3"


def _entry_row(*, sha256=None, upstream_sha256=None, target="registry.example/app:1.2.3"):
    upstream = {
        "repository": "https://github.com/example/upstream",
        "commit": COMMIT,
        "path": "deploy.yaml",
    }
    if upstream_sha256 is not None:
        upstream["sha256"] = upstream_sha256
    row = {
        "path": "sample/app.k8s",
        "upstream": upstream,
        "license": "MIT",
        "copyright": "Copyright (c) Example.",
        "modifications": {
            "images": [
                {"from": "registry.example/app:latest", "to": target, "reason": "Pins a release."},
            ],
        },
    }
    if sha256 is not None:
        row["sha256"] = sha256
    return row


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"upstream": {"commit": "0072eb6"}}, "full 40 character"),
        ({"images": {"to": "registry.example/app:1.2.3"}}, "pinned by digest"),
        ({"images": {"to": "registry.example/app@sha256:" + "1" * 64}}, "must name a tag"),
        ({"images": {"note": "unrecorded"}}, "unknown key 'note'"),
    ],
)
def test_record_rejects_floating_or_abbreviated_pins(change, message):
    entry = _entry_row(
        sha256="2" * 64,
        upstream_sha256="3" * 64,
        target="registry.example/app:1.2.3@sha256:" + "1" * 64,
    )
    assert upstream_files.parse_record(json.dumps({"files": [entry]}))
    entry["upstream"].update(change.get("upstream", {}))
    entry["modifications"]["images"][0].update(change.get("images", {}))

    with pytest.raises(UpstreamFileError, match=message):
        upstream_files.parse_record(json.dumps({"files": [entry]}))


@pytest.mark.parametrize(
    ("modifications", "message"),
    [({}, "must list images, edits or both"), ({"edits": ""}, "must be text on one line")],
)
def test_record_rejects_empty_modifications(modifications, message):
    entry = _entry_row()
    entry["modifications"] = modifications

    with pytest.raises(UpstreamFileError, match=message):
        upstream_files.parse_record(json.dumps({"files": [entry]}), complete=False)


class _ClosedHTTPS(BaseHandler):
    handler_order = 100

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def https_open(self, request):
        self.calls.append(request.full_url)
        status, headers, body = self.responses[request.full_url]
        message = Message()
        for name, value in headers.items():
            message[name] = value
        response = addinfourl(io.BytesIO(body), message, request.full_url, status)
        response.msg = "OK" if status == 200 else "Found"
        return response


@pytest.fixture
def refresh_script():
    spec = importlib.util.spec_from_file_location(
        "refresh_upstream_file",
        ROOT / "scripts" / "refresh-upstream-file.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _repository(tmp_path, row):
    (tmp_path / "sample").mkdir()
    (tmp_path / upstream_files.RECORD_NAME).write_bytes(json.dumps({"files": [row]}).encode())
    return tmp_path


def _opener(refresh_script, responses):
    served = _ClosedHTTPS(responses)
    opener = refresh_script.https_opener()
    opener.add_handler(served)
    return opener, served


def _manifest_response(digest=None):
    headers = {
        "Content-Type": "application/vnd.oci.image.index.v1+json",
        "Docker-Content-Digest": digest or "sha256:" + hashlib.sha256(MANIFEST).hexdigest(),
    }
    return 200, headers, MANIFEST


def _record(root):
    return (root / upstream_files.RECORD_NAME).read_bytes().decode("utf-8")


def test_refresh_writes_the_copy_and_completes_its_entry(refresh_script, tmp_path):
    root = _repository(tmp_path, _entry_row())
    copy_path = root / "sample" / "app.k8s"
    opener, served = _opener(
        refresh_script,
        {RAW: (200, {}, UPSTREAM), TAG: _manifest_response()},
    )
    output = []

    assert refresh_script.refresh("sample/app.k8s", root=root, opener=opener, out=output.append)

    pinned = "registry.example/app:1.2.3@sha256:" + hashlib.sha256(MANIFEST).hexdigest()
    copy = copy_path.read_bytes()
    [entry] = upstream_files.parse_record(_record(root))
    assert entry.upstream.sha256 == hashlib.sha256(UPSTREAM).hexdigest()
    assert entry.images[0].target == pinned
    assert entry.sha256 == hashlib.sha256(copy).hexdigest()
    assert copy == (
        upstream_files.render_header(entry)
        + UPSTREAM.decode().replace("registry.example/app:latest", pinned)
    ).encode()
    assert _record(root) == upstream_files.render_record((entry,))
    assert any("linux/amd64" in line for line in output)

    served.calls.clear()
    check = {"check": True, "root": root, "opener": opener, "out": output.append}
    assert not refresh_script.refresh("sample/app.k8s", **check)
    assert served.calls == [RAW]
    copy_path.write_bytes(copy + b"# edited\n")
    assert refresh_script.refresh("sample/app.k8s", **check)
    assert copy_path.read_bytes() == copy + b"# edited\n"


@pytest.mark.parametrize(
    "fault",
    ["upstream-digest", "registry-digest", "redirect", "missing-image"],
)
def test_refresh_writes_nothing_when_a_source_does_not_match(refresh_script, tmp_path, fault):
    row = _entry_row(upstream_sha256=hashlib.sha256(UPSTREAM).hexdigest())
    responses = {RAW: (200, {}, UPSTREAM), TAG: _manifest_response()}
    if fault == "upstream-digest":
        responses[RAW] = (200, {}, UPSTREAM + b"# changed upstream\n")
        expected = "records " + hashlib.sha256(UPSTREAM).hexdigest()
    elif fault == "registry-digest":
        responses[TAG] = _manifest_response("sha256:" + "0" * 64)
        expected = "reported digest"
    elif fault == "redirect":
        responses[RAW] = (302, {"Location": "https://other.example/deploy.yaml"}, b"")
        expected = "redirect"
    else:
        row["upstream"].pop("sha256")
        responses[RAW] = (200, {}, UPSTREAM.replace(b"app:latest", b"app:2.0.0"))
        expected = "no longer references registry.example/app:latest"
    root = _repository(tmp_path, row)
    record_before = _record(root)
    opener, served = _opener(refresh_script, responses)

    with pytest.raises((refresh_script.RefreshError, UpstreamFileError), match=expected):
        refresh_script.refresh("sample/app.k8s", root=root, opener=opener, out=lambda line: None)

    assert not (root / "sample" / "app.k8s").exists()
    assert _record(root) == record_before
    assert "https://other.example/deploy.yaml" not in served.calls


def test_refresh_to_another_commit_prints_the_upstream_diff(refresh_script, tmp_path):
    upstream_sha256 = hashlib.sha256(UPSTREAM).hexdigest()
    root = _repository(tmp_path, _entry_row(upstream_sha256=upstream_sha256))
    moved = "b" * 40
    changed = UPSTREAM.replace(b"name: app", b"name: renamed")
    opener, _ = _opener(refresh_script, {
        RAW: (200, {}, UPSTREAM),
        RAW.replace(COMMIT, moved): (200, {}, changed),
        TAG: _manifest_response(),
    })
    output = []

    refresh_script.refresh(
        "sample/app.k8s", commit=moved, root=root, opener=opener, out=output.append
    )

    diff = "\n".join(output)
    assert f"--- deploy.yaml@{COMMIT}" in diff and f"+++ deploy.yaml@{moved}" in diff
    assert "-  - name: app\n" in diff and "+  - name: renamed\n" in diff
    [entry] = upstream_files.parse_record(_record(root))
    assert entry.upstream.commit == moved
    assert entry.upstream.sha256 == hashlib.sha256(changed).hexdigest()
    assert b"name: renamed" in (root / "sample" / "app.k8s").read_bytes()


def test_refresh_keeps_an_edited_copy_and_records_it(refresh_script, tmp_path):
    row = _entry_row()
    row["modifications"]["edits"] = "Renames the container."
    root = _repository(tmp_path, row)
    [entry] = upstream_files.parse_record(json.dumps({"files": [row]}), complete=False)
    edited = (
        UPSTREAM.decode()
        .replace("name: app", "name: edited")
        .replace("registry.example/app:latest", "registry.example/app:1.2.3")
    )
    copy_path = root / "sample" / "app.k8s"
    copy_path.write_bytes((upstream_files.render_header(entry) + edited).encode())
    opener, _ = _opener(refresh_script, {RAW: (200, {}, UPSTREAM), TAG: _manifest_response()})
    run = {"root": root, "opener": opener, "out": lambda line: None}

    assert refresh_script.refresh("sample/app.k8s", **run)

    pinned = "registry.example/app:1.2.3@sha256:" + hashlib.sha256(MANIFEST).hexdigest()
    [recorded] = upstream_files.parse_record(_record(root))
    copy = copy_path.read_bytes()
    assert recorded.edits == "Renames the container."
    assert recorded.images[0].target == pinned
    assert recorded.sha256 == hashlib.sha256(copy).hexdigest()
    assert copy.decode().startswith("# Adapted from ")
    assert copy == (
        upstream_files.render_header(recorded)
        + edited.replace("registry.example/app:1.2.3", pinned)
    ).encode()

    copy_path.write_bytes(edited.encode())
    record = _record(root)
    with pytest.raises(refresh_script.RefreshError, match="must start with the header"):
        refresh_script.refresh("sample/app.k8s", **run)
    assert copy_path.read_bytes() == edited.encode()
    assert _record(root) == record


def _edited_repository(tmp_path, row, image):
    """A repository whose copy of `row` has edits and uses `image`, with its header."""
    row["modifications"]["edits"] = "Renames the container."
    root = _repository(tmp_path, row)
    [entry] = upstream_files.parse_record(json.dumps({"files": [row]}), complete=False)
    edited = UPSTREAM.decode().replace("name: app", "name: edited").replace("registry.example/app:latest", image)
    (root / "sample" / "app.k8s").write_bytes((upstream_files.render_header(entry) + edited).encode())
    return root, edited


def test_refresh_repins_an_already_pinned_edited_copy(refresh_script, tmp_path):
    old = "registry.example/app:1.2.3@sha256:" + "1" * 64
    root, edited = _edited_repository(tmp_path, _entry_row(target="registry.example/app:1.2.4"), old)
    tag = TAG.replace("1.2.3", "1.2.4")
    opener, _ = _opener(refresh_script, {RAW: (200, {}, UPSTREAM), tag: _manifest_response()})
    copy_path = root / "sample" / "app.k8s"

    assert refresh_script.refresh("sample/app.k8s", root=root, opener=opener, out=lambda line: None)

    pinned = "registry.example/app:1.2.4@sha256:" + hashlib.sha256(MANIFEST).hexdigest()
    [recorded] = upstream_files.parse_record(_record(root))
    assert recorded.images[0].target == pinned
    assert copy_path.read_bytes() == (
        upstream_files.render_header(recorded) + edited.replace(old, pinned)
    ).encode()

    both = edited.replace(old, pinned) + "  - name: second\n    image: " + old + "\n"
    copy_path.write_bytes((upstream_files.render_header(recorded) + both).encode())
    record = _record(root).replace(pinned, "registry.example/app:1.2.5@sha256:" + "5" * 64)
    (root / upstream_files.RECORD_NAME).write_bytes(record.encode())
    with pytest.raises(refresh_script.RefreshError, match="could replace more than one"):
        refresh_script.refresh("sample/app.k8s", root=root, opener=opener, out=lambda line: None)
    assert _record(root) == record


def test_refresh_requires_each_recorded_source_in_the_upstream_file(refresh_script, tmp_path):
    pinned = "registry.example/app:1.2.3@sha256:" + "1" * 64
    row = _entry_row(upstream_sha256=hashlib.sha256(UPSTREAM).hexdigest(), target=pinned)
    root, edited = _edited_repository(tmp_path, row, pinned)
    record = _record(root)
    moved = "b" * 40
    opener, _ = _opener(refresh_script, {
        RAW: (200, {}, UPSTREAM),
        RAW.replace(COMMIT, moved): (200, {}, UPSTREAM.replace(b"app:latest", b"app:2.0.0")),
    })

    with pytest.raises(refresh_script.RefreshError, match="no longer uses registry.example/app:latest"):
        refresh_script.refresh("sample/app.k8s", commit=moved, root=root, opener=opener, out=lambda line: None)

    assert _record(root) == record
    assert edited in (root / "sample" / "app.k8s").read_text(encoding="utf-8")

