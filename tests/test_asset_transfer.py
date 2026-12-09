"""Opaque transfer, origin policy, protocol bounds and native worker lifetime."""

import hashlib
import http.client
import io
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

from siteops import _http_asset_worker as worker
from siteops import _private_nodes
from siteops import asset_transfer as transfer
from siteops.artifacts import ArtifactError
from siteops.cache_filesystem import check_private_node, make_private_directory
from siteops.workspace_source import MAX_SOURCE_ARTIFACT_BYTES, ArtifactIdentity
from tests.process_doubles import StubbornProcess
from tests.shell_helpers import required_openssl
from tests.windows_security import owner_and_access, private_to

BODY = b"raise AssertionError('Downloaded content is data, not a local script.')\n"
IDENTITY = ArtifactIdentity("content.zip", len(BODY), hashlib.sha256(BODY).hexdigest())
ORIGIN = "https://source.example"
URL = ORIGIN + "/asset"
# The transfer worker must start and reach the stalled server within this deadline, even on a busy
# host. A stalled server holds the transfer far longer, so only the deadline can end it.
STALLED_DEADLINE = 8
STALL_SECONDS = 30
# The worker's own socket timeout is 15 seconds. A stalled transfer that ends sooner was ended by the
# supervisor's deadline.
STOPPED_WITHIN = STALLED_DEADLINE + 6
WORKER_SOCKET_TIMEOUT = 15


def request(**changes):
    return {"url": URL, "origins": [ORIGIN], "size": IDENTITY.size, "sha256": IDENTITY.sha256} | changes


def headers(*pairs):
    value = Message()
    for key, item in pairs:
        value[key] = item
    return value


class Response(io.BytesIO):
    def __init__(self, body=BODY, *, url=URL, status=200, fields=()):
        super().__init__(body)
        self.url = url
        self.status = status
        self.headers = headers(*fields)
        self.read_sizes = []

    def geturl(self):
        return self.url

    def read1(self, size):
        self.read_sizes.append(size)
        return super().read1(size)


@pytest.fixture
def private_parent(tmp_path):
    parent = tmp_path / "staging"
    make_private_directory(parent)
    return parent


@pytest.fixture
def opener(monkeypatch):
    result = Mock()
    monkeypatch.setattr(worker.urllib.request, "build_opener", lambda *handlers: result)
    return result


def download(parent, *, url=URL, origins=(ORIGIN,), **kwargs):
    return transfer.download_https_asset(
        url, IDENTITY, origins=origins, staging_parent=parent, **kwargs,
    )


@pytest.mark.parametrize("url", [
    "http://source.example/asset", "file:///asset", "https://user@source.example/asset",
    "https://source.example:0/asset", "https://source.example:/asset",
    "https://source.example:65536/asset", "https://source.example/asset#",
    "https://source.example\\other/asset", "https://source.example/has space",
    "https://source.example/\r\nheader", "https://source.example/\t",
    "https://source.example/\u00e9", "https://source.example.evil/asset",
    "https://source.example./asset", "https://source%2eexample/asset",
    "https://source.example:444/asset",
])
def test_invalid_url_stops_before_process_and_staging(private_parent, monkeypatch, url):
    run = Mock(side_effect=AssertionError("A rejected URL reached the worker."))
    monkeypatch.setattr(transfer, "_run_worker", run)
    with pytest.raises(transfer.AssetTransferError):
        with download(private_parent, url=url):
            pytest.fail("Rejected source was yielded.")
    run.assert_not_called()
    assert list(private_parent.iterdir()) == []


@pytest.mark.parametrize("changes", [
    {"size": True}, {"size": 0}, {"size": MAX_SOURCE_ARTIFACT_BYTES + 1},
    {"sha256": "A" * 64}, {"sha256": "0" * 63}, {"extra": 1},
    {"origins": []}, {"origins": [ORIGIN + "/path"]},
    {"origins": [ORIGIN + "?x=1"]}, {"origins": [ORIGIN, ORIGIN + ":443"]},
])
def test_worker_validates_its_input_independently(changes):
    with pytest.raises(worker.TransferFailure):
        worker.validate_request(request(**changes))


def test_port_and_escaped_path_controls():
    assert worker.validate_request(request(url=ORIGIN + ":443/a%20b?download=1")) == {
        ("source.example", 443),
    }
    assert worker.validate_request(request(
        url="https://[::1]:8443/a", origins=["https://[::1]:8443"],
    )) == {("::1", 8443)}
    assert MAX_SOURCE_ARTIFACT_BYTES == worker.MAX_ASSET_BYTES


@pytest.mark.parametrize("fields", [
    (), (("Content-Length", str(len(BODY))),),
    (("Content-Encoding", "Identity"),), (("Transfer-Encoding", "chunked"),),
])
def test_worker_streams_exact_opaque_bytes(opener, tmp_path, fields):
    response = Response(fields=fields)
    opener.open.return_value = response
    target = tmp_path / "asset.bin"
    assert worker.transfer(request(), str(target)) == {
        "status": "ok", "size": IDENTITY.size, "sha256": IDENTITY.sha256,
    }
    assert target.read_bytes() == BODY
    assert max(response.read_sizes) <= IDENTITY.size + 1
    assert response.closed
    call = opener.open.call_args
    assert call.kwargs == {"timeout": 15}
    assert call.args[0].header_items() == [
        ("Accept", "application/octet-stream"), ("Accept-encoding", "identity"),
        ("User-agent", "siteops-artifact-source"),
    ]
    if os.name != "nt":
        assert target.stat().st_mode & 0o777 == 0o600
    else:
        assert owner_and_access(target) == private_to(_private_nodes.current_sid(), directory=False)


@pytest.mark.parametrize("body", [BODY[:-1], BODY + b"x", b"x" * len(BODY)])
def test_worker_rejects_changed_bytes(opener, tmp_path, body):
    opener.open.return_value = Response(body)
    with pytest.raises(worker.TransferFailure, match="identity"):
        worker.transfer(request(), str(tmp_path / "asset"))


@pytest.mark.parametrize("fields", [
    (("Content-Length", "0"),), (("Content-Length", "9" * 5000),),
    (("Content-Length", str(len(BODY))), ("Content-Length", str(len(BODY)))),
    (("Content-Encoding", "gzip"),),
    (("Content-Encoding", "identity"), ("Content-Encoding", "gzip")),
    (("Transfer-Encoding", "gzip"),),
    (("Transfer-Encoding", "chunked"), ("Content-Length", str(len(BODY)))),
])
def test_response_guards_precede_body_reads(opener, tmp_path, fields):
    response = Response(fields=fields)
    response.read1 = Mock(side_effect=AssertionError("Invalid framing was consumed."))
    opener.open.return_value = response
    with pytest.raises(worker.TransferFailure):
        worker.transfer(request(), str(tmp_path / "asset"))
    response.read1.assert_not_called()
    assert response.closed
    assert not (tmp_path / "asset").exists()


@pytest.mark.parametrize("error,code", [
    (TimeoutError("private detail"), "timeout"),
    (ConnectionResetError("private detail"), "network"),
])
def test_read_failures_preserve_category_without_raw_values(opener, tmp_path, error, code):
    response = Response()
    response.read1 = Mock(side_effect=error)
    opener.open.return_value = response
    with pytest.raises(worker.TransferFailure) as caught:
        worker.transfer(request(), str(tmp_path / "asset"))
    assert caught.value.result == {"status": code}


def redirect(url, location):
    body = io.BytesIO(b"Untrusted redirect body")
    body.read = Mock(side_effect=AssertionError("Redirect bodies must not be drained."))
    error = urllib.error.HTTPError(url, 302, "private diagnostic", headers(("Location", location)), body)
    return error, body


def test_approved_redirect_closes_body_and_rebuilds_anonymous_headers(opener, tmp_path):
    other = "https://assets.example"
    error, body = redirect(URL, other + "/signed?opaque=value")
    response = Response(url=other + "/signed?opaque=value")
    opener.open.side_effect = [error, response]
    worker.transfer(request(origins=[ORIGIN, other]), str(tmp_path / "asset"))
    assert body.closed
    assert opener.open.call_count == 2
    for call in opener.open.call_args_list:
        assert {key.lower() for key, _ in call.args[0].header_items()} == {
            "accept", "accept-encoding", "user-agent",
        }


@pytest.mark.parametrize("location", [
    "http://source.example/asset", "https://unapproved.example/asset",
    "https://source.example:0/asset", "https://user@source.example/asset",
    "file:///private", "//unapproved.example/asset", "/line\nbreak", "/fragment#",
])
def test_disallowed_redirect_stops_before_following(opener, tmp_path, location):
    error, body = redirect(URL, location)
    opener.open.side_effect = error
    with pytest.raises(worker.TransferFailure):
        worker.transfer(request(), str(tmp_path / "asset"))
    assert opener.open.call_count == 1
    assert body.closed


def test_redirect_limit_and_relative_control(opener, tmp_path):
    observations = [redirect(URL, "/again") for _ in range(worker.MAX_REDIRECTS + 1)]
    opener.open.side_effect = [error for error, _ in observations]
    with pytest.raises(worker.TransferFailure, match="redirect"):
        worker.transfer(request(), str(tmp_path / "asset"))
    assert opener.open.call_count == worker.MAX_REDIRECTS + 1
    assert all(body.closed for _, body in observations)
    assert opener.open.call_args_list[-1].args[0].full_url == ORIGIN + "/again"


@pytest.mark.parametrize("status,fields,code", [
    (404, (), "http"), (429, (("Retry-After", "20"),), "rate-limit"),
    (403, (("X-RateLimit-Remaining", "0"),), "rate-limit"),
])
def test_http_failures_do_not_read_response_body(opener, tmp_path, status, fields, code):
    body = io.BytesIO(b"private response")
    body.read = Mock(side_effect=AssertionError("Error body read."))
    opener.open.side_effect = urllib.error.HTTPError(URL, status, "private", headers(*fields), body)
    with pytest.raises(worker.TransferFailure) as caught:
        worker.transfer(request(), str(tmp_path / "asset"))
    assert caught.value.result["status"] == code
    assert caught.value.result["httpStatus"] == status
    assert body.closed
    assert "private" not in json.dumps(caught.value.result)


def test_retry_after_handles_numeric_and_date_values(monkeypatch):
    monkeypatch.setattr(worker.time, "time", lambda: 0)
    assert worker._retry_after(headers(("Retry-After", "Thu, 01 Jan 1970 00:01:00 GMT"))) == 60
    assert worker._retry_after(headers(("Retry-After", "12"))) == 12
    assert worker._retry_after(headers(("Retry-After", "invalid"))) is None
    assert worker._retry_after(headers(("Retry-After", "1"), ("Retry-After", "2"))) is None


def test_worker_never_overwrites_existing_file(opener, tmp_path):
    target = tmp_path / "asset"
    target.write_bytes(b"operator file")
    opener.open.return_value = Response()
    with pytest.raises(worker.TransferFailure, match="io"):
        worker.transfer(request(), str(target))
    assert target.read_bytes() == b"operator file"


@pytest.mark.parametrize("raw", [
    b'{"url":1,"url":2}', b'{"size":NaN}', b"[]", b"\xff",
    b"[" * 2000, b"x" * (worker.MAX_REQUEST_BYTES + 1),
], ids=["duplicate", "nan", "array", "encoding", "nesting", "limit"])
def test_native_worker_rejects_invalid_protocol(private_parent, raw):
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(transfer._WORKER)],
        cwd=private_parent, input=raw, capture_output=True, timeout=10,
    )
    assert result.returncode == 1
    assert json.loads(result.stdout) == {"status": "input"}
    assert result.stderr == b""
    assert list(private_parent.iterdir()) == []


@pytest.fixture(scope="module")
def tls_material(tmp_path_factory):
    """Generate one disposable loopback identity per module run and remove its private key."""
    directory = tmp_path_factory.mktemp("asset-transfer-tls")
    directory.chmod(0o700)
    certificate, key = directory / "certificate.pem", directory / "key.pem"
    environment = {
        name: value for name, value in os.environ.items()
        if name.upper() in {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE"}
    }
    try:
        try:
            result = subprocess.run([
                str(required_openssl()), "req", "-x509", "-newkey", "rsa:2048",
                "-sha256", "-nodes", "-days", "1", "-config", os.devnull,
                "-subj", "/CN=localhost",
                "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
                "-addext", "basicConstraints=critical,CA:TRUE",
                "-keyout", str(key), "-out", str(certificate),
            ], cwd=directory, env=environment, stdin=subprocess.DEVNULL,
                capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            pytest.fail("OpenSSL could not generate the temporary loopback certificate.", pytrace=False)
        if result.returncode != 0 or not certificate.is_file() or not key.is_file():
            pytest.fail("OpenSSL did not generate the temporary loopback certificate and key.", pytrace=False)
        key.chmod(0o600)
        yield certificate, key
    finally:
        key.unlink(missing_ok=True)
        certificate.unlink(missing_ok=True)


@pytest.fixture
def https_source(monkeypatch, tls_material):
    certificate, key = tls_material
    responses = {"/asset": (200, [("Content-Length", str(len(BODY)))], BODY)}
    observed = []
    entered = threading.Event()
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            observed.append((self.path, dict(self.headers)))
            if self.path == "/stall-headers":
                entered.set()
                release.wait(STALL_SECONDS)
                return
            status, fields, body = responses[self.path]
            self.send_response(status)
            for name, value in fields:
                self.send_header(name, value)
            self.end_headers()
            try:
                self.wfile.write(body)
                self.wfile.flush()
                if self.path == "/stall-body":
                    entered.set()
                    release.wait(STALL_SECONDS)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certificate, key)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    origin = f"https://127.0.0.1:{server.server_port}"
    try:
        yield origin, responses, observed, entered
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


@pytest.fixture
def observed_processes(monkeypatch):
    native = subprocess.Popen
    processes = []
    calls = []

    def start(argv, **kwargs):
        calls.append((argv, kwargs))
        process = native(argv, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(transfer.subprocess, "Popen", start)
    yield processes, calls
    assert all(process.poll() is not None for process in processes)


def test_https_fixture_sets_tls_floor_before_wrapping_or_listening(monkeypatch, tmp_path):
    context = Mock()
    context.minimum_version = object()
    server = Mock(server_port=1234)
    thread = Mock()
    thread.is_alive.return_value = False

    def wrap(sock, *, server_side):
        assert context.minimum_version == ssl.TLSVersion.TLSv1_2
        assert server_side is True
        thread.start.assert_not_called()
        return object()

    context.wrap_socket.side_effect = wrap
    monkeypatch.setattr(ssl, "SSLContext", Mock(return_value=context))
    monkeypatch.setattr(sys.modules[__name__], "ThreadingHTTPServer", Mock(return_value=server))
    monkeypatch.setattr(threading, "Thread", Mock(return_value=thread))
    material = (tmp_path / "certificate.pem", tmp_path / "key.pem")
    fixture = https_source.__wrapped__(monkeypatch, material)
    try:
        next(fixture)
        thread.start.assert_called_once_with()
    finally:
        fixture.close()
    context.wrap_socket.assert_called_once()
    context.load_cert_chain.assert_called_once_with(*material)


def test_https_fixture_accepts_a_verified_tls12_client(https_source, tls_material):
    origin, _, _, _ = https_source
    parsed = urlsplit(origin)
    certificate, _ = tls_material
    context = ssl.create_default_context(cafile=str(certificate))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    connection = http.client.HTTPSConnection(parsed.hostname, parsed.port, context=context, timeout=5)
    try:
        connection.request("GET", "/asset")
        response = connection.getresponse()
        assert response.status == 200
        assert response.read() == BODY
    finally:
        connection.close()


def test_https_fixture_has_no_committed_private_key():
    assert not (Path(__file__).parent / "fixtures" / "localhost-test.pem").exists()


def test_tls_identity_is_fresh_private_and_removed_after_use(tmp_path_factory):
    first, second = (tls_material.__wrapped__(tmp_path_factory) for _ in range(2))
    paths = []
    try:
        for fixture in (first, second):
            paths.append(next(fixture))
        certificates = [ssl.PEM_cert_to_DER_cert(cert.read_text(encoding="ascii")) for cert, _ in paths]
        assert hashlib.sha256(certificates[0]).digest() != hashlib.sha256(certificates[1]).digest()
        for certificate, key in paths:
            assert certificate != key
            assert ssl.PEM_HEADER in certificate.read_text(encoding="ascii")
            if os.name == "posix":
                assert key.stat().st_mode & 0o777 == 0o600
                assert key.parent.stat().st_mode & 0o777 == 0o700
    finally:
        first.close()
        second.close()
    assert all(not path.exists() for pair in paths for path in pair)


@pytest.mark.parametrize("fault", ["exit", "timeout", "missing-output"])
def test_tls_fixture_reports_generation_failure_without_retaining_partial_material(
    tmp_path_factory, monkeypatch, capsys, fault,
):
    paths = []
    monkeypatch.setattr(sys.modules[__name__], "required_openssl", lambda: Path("fixture-openssl"))

    def generate(arguments, **options):
        paths.extend(Path(arguments[arguments.index(flag) + 1]) for flag in ("-keyout", "-out"))
        for path in paths:
            path.write_bytes(b"synthetic-partial-output")
        assert options["timeout"] == 30
        assert options["stdin"] == subprocess.DEVNULL
        if fault == "timeout":
            raise subprocess.TimeoutExpired(arguments, 30, stderr=b"private-diagnostic-marker")
        if fault == "missing-output":
            paths[-1].unlink()
        return subprocess.CompletedProcess(arguments, 1 if fault == "exit" else 0,
                                           b"", b"private-diagnostic-marker")

    monkeypatch.setattr(subprocess, "run", generate)
    fixture = tls_material.__wrapped__(tmp_path_factory)
    with pytest.raises(pytest.fail.Exception, match="temporary loopback certificate"):
        next(fixture)
    assert all(not path.exists() for path in paths)
    captured = capsys.readouterr()
    assert "private-diagnostic-marker" not in captured.out + captured.err


def test_https_fixture_rejects_an_untrusted_tls_client(https_source):
    origin, _, _, _ = https_source
    parsed = urlsplit(origin)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    connection = http.client.HTTPSConnection(parsed.hostname, parsed.port, context=context, timeout=5)
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            connection.request("GET", "/asset")
    finally:
        connection.close()


def test_native_transfer_is_private_opaque_and_independent_of_workspace_imports(
    https_source, private_parent, observed_processes, monkeypatch, tmp_path,
):
    origin, _, observed, _ = https_source
    monkeypatch.setenv("GH_TOKEN", "test-source-token")
    monkeypatch.setenv("GITHUB_TOKEN", "test-source-token")
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "tls-keys"))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    (tmp_path / "sitecustomize.py").write_text("raise AssertionError('workspace import')\n")
    sentinel = private_parent / "operator.txt"
    sentinel.write_bytes(b"preserve")
    with download(private_parent, url=origin + "/asset", origins=(origin,)) as asset:
        assert asset.name == "asset.bin"
        assert asset.read_bytes() == BODY
        check_private_node(asset.parent, directory=True)
        check_private_node(asset, directory=False)
        if os.name == "nt":
            # The isolated worker and Site Ops each name the current user as the owner.
            for path in (asset, asset.parent / "request.json"):
                assert owner_and_access(path) == private_to(_private_nodes.current_sid(), directory=False)
        saved = asset
    assert not saved.parent.exists()
    assert list(private_parent.iterdir()) == [sentinel]
    assert not (tmp_path / "tls-keys").exists()
    argv, kwargs = observed_processes[1][0]
    assert argv == [sys.executable, "-I", "-S", str(transfer._WORKER)]
    assert kwargs["shell"] is False
    assert all(
        key.lower() not in {"gh_token", "github_token", "pythonpath", "sslkeylogfile"} for key in kwargs["env"]
    )
    assert len(observed) == 1
    assert "Authorization" not in observed[0][1]
    assert observed[0][1]["Accept-Encoding"] == "identity"


def test_native_redirect_and_chunked_delivery(https_source, private_parent):
    origin, responses, observed, _ = https_source
    responses["/start"] = (302, [("Location", "/chunked")], b"ignored")
    framed = f"{len(BODY):x}\r\n".encode() + BODY + b"\r\n0\r\n\r\n"
    responses["/chunked"] = (200, [("Transfer-Encoding", "chunked")], framed)
    with download(private_parent, url=origin + "/start", origins=(origin,)) as asset:
        assert asset.read_bytes() == BODY
    assert [path for path, _ in observed] == ["/start", "/chunked"]
    assert list(private_parent.iterdir()) == []


@pytest.mark.parametrize("path", ["/stall-headers", "/stall-body"])
def test_native_deadline_stops_worker_before_staging_cleanup(
    https_source, private_parent, observed_processes, path,
):
    origin, responses, _, entered = https_source
    responses["/stall-body"] = (200, [("Content-Length", str(len(BODY)))], BODY[:1])
    start = time.monotonic()
    with pytest.raises(transfer.AssetTransferError) as caught:
        with download(private_parent, url=origin + path, origins=(origin,), timeout=STALLED_DEADLINE):
            pytest.fail("A stalled transfer was yielded.")
    assert caught.value.code == "source.timeout"
    assert entered.is_set()
    assert time.monotonic() - start < STOPPED_WITHIN < WORKER_SOCKET_TIMEOUT < STALL_SECONDS
    assert observed_processes[0][0].poll() is not None
    assert list(private_parent.iterdir()) == []


def test_native_tls_verification_is_required(https_source, private_parent, monkeypatch, tmp_path):
    origin, _, _, _ = https_source
    empty = tmp_path / "empty-roots.pem"
    empty.write_text("")
    monkeypatch.setenv("SSL_CERT_FILE", str(empty))
    with pytest.raises(transfer.AssetTransferError, match="source could not"):
        with download(private_parent, url=origin + "/asset", origins=(origin,)):
            pytest.fail("Untrusted TLS was accepted.")
    assert list(private_parent.iterdir()) == []


@pytest.mark.parametrize("fields", [
    [("X-Large", "a" * 8192)],
    [(f"X-{number}", "value") for number in range(65)],
], ids=["line", "count"])
def test_native_headers_are_bounded(https_source, private_parent, fields):
    origin, responses, _, _ = https_source
    responses["/asset"] = (200, fields, BODY)
    with pytest.raises(transfer.AssetTransferError):
        with download(private_parent, url=origin + "/asset", origins=(origin,)):
            pytest.fail("Oversized headers were accepted.")
    assert list(private_parent.iterdir()) == []


def test_native_proxy_connection_has_absolute_deadline(private_parent, observed_processes, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(STALLED_DEADLINE + 5)

        def accept():
            connection, _ = server.accept()
            with connection:
                entered.set()
                release.wait(STALL_SECONDS)

        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{server.getsockname()[1]}")
        monkeypatch.setenv("https_proxy", os.environ["HTTPS_PROXY"])
        monkeypatch.setenv("NO_PROXY", "")
        monkeypatch.setenv("no_proxy", "")
        try:
            start = time.monotonic()
            with pytest.raises(transfer.AssetTransferError) as caught:
                with download(private_parent, timeout=STALLED_DEADLINE):
                    pytest.fail("Stalled proxy was accepted.")
            assert caught.value.code == "source.timeout"
            assert entered.is_set()
            assert time.monotonic() - start < STOPPED_WITHIN < WORKER_SOCKET_TIMEOUT < STALL_SECONDS
            assert list(private_parent.iterdir()) == []
        finally:
            release.set()
            thread.join(timeout=6)
            assert not thread.is_alive()


@pytest.mark.parametrize("body", [BODY[:-1], BODY + b"x", b"0" * len(BODY)])
def test_native_byte_identity_precedes_yield(https_source, private_parent, body):
    origin, responses, _, _ = https_source
    responses["/asset"] = (200, [], body)
    with pytest.raises(transfer.AssetTransferError) as caught:
        with download(private_parent, url=origin + "/asset", origins=(origin,)):
            pytest.fail("Changed bytes were yielded.")
    assert caught.value.code == "source.identity"
    assert list(private_parent.iterdir()) == []


def test_supervisor_rechecks_bytes_instead_of_trusting_worker_status(private_parent, monkeypatch):
    def run(operation, request_bytes, timeout):
        asset = operation / "asset.bin"
        asset.write_bytes(b"x" * len(BODY))
        asset.chmod(0o600)
        return 0, json.dumps({
            "status": "ok", "size": IDENTITY.size, "sha256": IDENTITY.sha256,
        }).encode()

    monkeypatch.setattr(transfer, "_run_worker", run)
    with pytest.raises(transfer.AssetTransferError) as caught:
        with download(private_parent):
            pytest.fail("A worker status authorized changed bytes.")
    assert caught.value.code == "source.identity"
    assert list(private_parent.iterdir()) == []


@pytest.mark.parametrize("raw", [
    b"{}", b"[]", b'{"status":"ok","status":"ok"}',
    b'{"status":"http","httpStatus":true}', b'{"status":"http","httpStatus":900}',
    b'{"status":"http","detail":"private"}', b'{"status":[]}',
])
def test_invalid_status_is_value_safe(raw):
    with pytest.raises(transfer.AssetTransferError) as caught:
        transfer._check_result(1, raw, IDENTITY)
    assert caught.value.code == "source.worker"
    assert "private" not in str(caught.value)


def test_numeric_retry_details_are_retained():
    with pytest.raises(transfer.AssetTransferError) as caught:
        transfer._check_result(1, json.dumps({
            "status": "rate-limit", "httpStatus": 429, "retryAfter": 30, "resetAt": 1234567890,
        }).encode(), IDENTITY)
    assert (caught.value.code, caught.value.http_status) == ("source.rate-limit", 429)
    assert (caught.value.retry_after, caught.value.reset_at) == (30, 1234567890)


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_native_worker_output_is_bounded(private_parent, monkeypatch, tmp_path, observed_processes, stream):
    script = tmp_path / "verbose.py"
    script.write_text(
        f"import sys, time\nsys.{stream}.write('x' * 100000)\nsys.{stream}.flush()\ntime.sleep(10)\n",
    )
    monkeypatch.setattr(transfer, "_WORKER", script)
    with pytest.raises(transfer.AssetTransferError) as caught:
        with download(private_parent):
            pytest.fail("Excessive worker output was accepted.")
    assert caught.value.code == "source.worker"
    assert list(private_parent.iterdir()) == []


def test_unconfirmed_worker_exit_retains_only_its_operation(private_parent, monkeypatch, caplog):
    monkeypatch.setattr(transfer, "_run_worker", Mock(side_effect=transfer._WorkerStillRunning()))
    with pytest.raises(transfer.AssetTransferError):
        with download(private_parent):
            pytest.fail("A live worker result was accepted.")
    remaining = list(private_parent.iterdir())
    assert len(remaining) == 1
    assert remaining[0].name.startswith("transfer-")
    assert "worker exit could not be confirmed" in caplog.text


@pytest.mark.parametrize(("honors", "retained"), [({"kill"}, False), (set(), True)], ids=["killed", "survives-kill"])
def test_worker_that_ignores_termination_is_killed_before_staging_is_removed(
    private_parent, monkeypatch, caplog, honors, retained,
):
    worker_process = StubbornProcess(honors, stdout=io.BytesIO(), stderr=io.BytesIO())
    monkeypatch.setattr(transfer.subprocess, "Popen", lambda *args, **kwargs: worker_process)
    with pytest.raises(transfer.AssetTransferError) as caught:
        with download(private_parent, timeout=0.05):
            pytest.fail("An unfinished transfer was yielded.")
    assert (worker_process.requests, worker_process.unbounded_waits) == (["stop", "kill"], 0)
    assert caught.value.code == ("source.worker" if retained else "source.timeout")
    assert [path.name[:9] for path in private_parent.iterdir()] == (["transfer-"] if retained else [])
    assert ("worker exit could not be confirmed" in caplog.text) is retained


class _ClosedPipe(io.BytesIO):
    """An empty worker pipe that records its close, and fails it when `fails` is set."""

    def __init__(self, fails=False):
        super().__init__()
        self.fails, self.closes = fails, 0

    def close(self):
        self.closes += 1
        super().close()
        if self.fails:
            raise OSError("The pipe could not be closed.")


@pytest.mark.parametrize(("refused", "failing", "honors"), [
    ("stdout", None, {"stop"}), ("stderr", None, {"stop"}), ("stderr", "stdout", {"stop"}), ("stdout", None, set()),
], ids=["first-reader", "second-reader", "second-reader-and-a-failed-close", "worker-survives-its-stop"])
def test_a_worker_reader_that_cannot_start_is_a_worker_failure(
    private_parent, monkeypatch, refused, failing, honors,
):
    pipes = {"stdout": _ClosedPipe(failing == "stdout"), "stderr": _ClosedPipe()}
    worker_process = StubbornProcess(honors, **pipes)
    monkeypatch.setattr(transfer.subprocess, "Popen", lambda *args, **kwargs: worker_process)

    class Refused(threading.Thread):
        def start(self):
            # A loaded host refuses this reader's thread.
            if self._args[0] is pipes[refused]:
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(transfer, "threading", SimpleNamespace(**{**vars(threading), "Thread": Refused}))
    with pytest.raises(transfer.AssetTransferError) as caught:
        with download(private_parent):
            pytest.fail("A transfer without its reader was yielded.")
    assert caught.value.code == "source.worker"
    assert worker_process.requests == (["stop"] if honors else ["stop", "kill"])
    # Even when the worker's exit cannot be confirmed, and its operation is then kept.
    assert pipes["stdout"].closes and pipes["stderr"].closes
    assert len(list(private_parent.iterdir())) == (0 if honors else 1)


@pytest.mark.parametrize("path", ["refused-reader", "timeout"])
def test_a_worker_that_survives_its_stop_cannot_hold_the_transfer(private_parent, monkeypatch, path):
    # A real worker that keeps both pipes open and never exits, as one that survived its stop does.
    worker_process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
    )

    def survives(_process):
        raise transfer._WorkerStillRunning()

    class Refused(threading.Thread):
        def start(self):
            if path == "refused-reader" and self._args[0] is worker_process.stderr:
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(transfer.subprocess, "Popen", lambda *args, **kwargs: worker_process)
    monkeypatch.setattr(transfer, "_stop_worker", survives)
    monkeypatch.setattr(transfer, "threading", SimpleNamespace(**{**vars(threading), "Thread": Refused}))
    outcome = {}

    def transfer_asset():
        try:
            with download(private_parent, timeout=0.5):
                pytest.fail("An unfinished transfer was yielded.")
        except BaseException as error:
            outcome["error"] = error

    caller = threading.Thread(target=transfer_asset, daemon=True)
    caller.start()
    try:
        # A started reader still reads a pipe the worker holds, so closing that pipe here would wait for the worker.
        caller.join(10)
        assert not caller.is_alive(), "the transfer waited for a worker that survived its stop"
        assert isinstance(outcome["error"], transfer.AssetTransferError)
        assert outcome["error"].code == "source.worker"
    finally:
        worker_process.kill()
        worker_process.wait()
        caller.join(10)


def test_caller_failure_keeps_its_meaning_and_cleans_staging(https_source, private_parent):
    origin, _, _, _ = https_source
    with pytest.raises(OSError, match="caller"):
        with download(private_parent, url=origin + "/asset", origins=(origin,)):
            raise OSError("caller")
    assert list(private_parent.iterdir()) == []


@pytest.mark.parametrize("timeout", [0, -1, True, float("nan"), float("inf"), 301])
def test_invalid_deadline_creates_nothing(private_parent, timeout):
    with pytest.raises(transfer.AssetTransferError):
        with download(private_parent, timeout=timeout):
            pytest.fail("An invalid deadline was used.")
    assert list(private_parent.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_shared_staging_parent_is_not_repaired(private_parent):
    private_parent.chmod(0o755)
    with pytest.raises(ArtifactError):
        with download(private_parent):
            pytest.fail("Shared staging was accepted.")
    assert private_parent.stat().st_mode & 0o777 == 0o755
    assert list(private_parent.iterdir()) == []
