# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Azure CLI's stderr, read in the forms of the command that wrote it, for a resource read and the executor."""

import random

import pytest

from siteops import arm_resources, azure_cli_errors
from siteops.azure_cli_errors import Command, LocalDiagnostic, Opaque, ServerResponse
from siteops.executor import _classify_az_error
from tests.azure_cli_stderr import ROWS, rest_form, sdk_form

# The commands the executor runs: `az deployment ... create` and Azure SDK reads of a deployment or a resource.
_EXECUTOR_COMMANDS = (Command.SDK, Command.DEPLOYMENT)


@pytest.mark.parametrize(("stderr", "command", "read", "resend"), ROWS)
def test_a_read_and_a_submission_take_each_failure_from_its_first_error_record(stderr, command, read, resend):
    assert azure_cli_errors.classify(stderr, command=command) == read
    if command in _EXECUTOR_COMMANDS:
        # A deployment's failed submission is looked up by name, and sent again, only after a transient failure.
        assert (_classify_az_error(stderr.decode(), command=command) == "transient") is resend
    else:
        assert resend is None


_REST_THROTTLED = rest_form("Too Many Requests", "TooManyRequests")
_ERROR_OBJECT = b'ERROR: {"code": "Throttled", "message": "Retry later."}\n'


@pytest.mark.parametrize(("stderr", "command", "reported"), [
    pytest.param(_REST_THROTTLED, Command.REST, ServerResponse("TooManyRequests", "Too Many Requests"), id="rest"),
    pytest.param(_REST_THROTTLED, Command.SDK, Opaque(), id="rest-from-sdk"),
    pytest.param(_REST_THROTTLED, Command.DEPLOYMENT, Opaque(), id="rest-from-deployment"),
    pytest.param(sdk_form("TooManyRequests"), Command.SDK, ServerResponse("TooManyRequests"), id="sdk"),
    pytest.param(sdk_form("TooManyRequests"), Command.REST, Opaque(), id="sdk-from-rest"),
    pytest.param(sdk_form("TooManyRequests"), Command.LOCAL, Opaque(), id="sdk-from-local"),
    pytest.param(b"ERROR: Operation returned an invalid status 'Bad Gateway'\n", Command.REST, Opaque(),
                 id="status-line-from-rest"),
    pytest.param(_ERROR_OBJECT, Command.DEPLOYMENT, ServerResponse("Throttled"), id="error-object"),
    pytest.param(_ERROR_OBJECT, Command.SDK, Opaque(), id="error-object-from-sdk"),
    pytest.param(_ERROR_OBJECT, Command.REST, Opaque(), id="error-object-from-rest"),
    # A status line counts only for a command with an Azure SDK client, whose responses Azure CLI frames.
    pytest.param(b"ERROR: status code: 429\n", Command.SDK, LocalDiagnostic("THROTTLED"), id="status"),
    pytest.param(b"ERROR: status code: 429\n", Command.REST, Opaque(), id="status-from-rest"),
    pytest.param(b"ERROR: status code: 429\n", Command.DEPLOYMENT, Opaque(), id="status-from-deployment"),
    pytest.param(b"ERROR: status code: 429\n", Command.LOCAL, Opaque(), id="status-from-local"),
    pytest.param(b"ERROR: Please run 'az login' to setup account.\n", Command.LOCAL, LocalDiagnostic("NOT_LOGGED_IN"),
                 id="local-message"),
    # A code can hold dots, underscores and hyphens, such as Microsoft Graph's `Authorization_RequestDenied`.
    pytest.param(sdk_form("Authorization_RequestDenied"), Command.SDK, ServerResponse("Authorization_RequestDenied"),
                 id="underscore"),
    pytest.param(sdk_form("Auth.Denied"), Command.SDK, ServerResponse("Auth.Denied"), id="dot"),
    pytest.param(b"ERROR: (Token-Expired)\nPlease run 'az login' to setup account.\n", Command.SDK,
                 ServerResponse("Token-Expired"), id="code-at-the-line-end"),
])
def test_each_command_reads_only_its_own_forms(stderr, command, reported):
    assert azure_cli_errors.parse(stderr.decode(), command=command) == reported


def test_a_reader_names_the_command_it_ran():
    with pytest.raises(TypeError):
        azure_cli_errors.parse("ERROR: (Throttled) Retry later.", command="az rest")


# Pieces of the forms Azure CLI writes, and of what a server or a broken pipe can put in them.
_STDERR_PIECES = (
    "ERROR: ", "ERROR: ", "(", ")", "({", "})", "{", "}", "[", "]", '"', "'", ":", ",", " ", "  ", "\t", "\r", "\n",
    "\r\n", '{"error": {"code": "ServiceUnavailable"}}', '{"error": {"code": 1}}', '"error"', '"code"',
    "Service Unavailable", "Conflict", "Unauthorized", "Not Found", "(ResourceNotFound)", "(Auth.Denied)",
    "Code: ", "Message: ", "Operation returned an invalid status '", "Please run 'az login'", "az login",
    "Subscription 'x' not found", "does not have authorization", "status code: 429", "503", "-", ".", "_",
    "('Connection aborted.', ", "HTTPSConnectionPool(host=", "timed out", "Interactive authentication is needed.",
    "\u00e9", "\u0130", "\ufffd", "\x00", "\\", "null", "true", "1e999", "[" * 64,
)


def _adversarial_stderr(rng):
    def pieces(most):
        return "".join(rng.choice(_STDERR_PIECES) for _ in range(rng.randrange(most)))

    shape = rng.random()
    if shape < 0.1:
        return bytes(rng.randrange(256) for _ in range(rng.randrange(1, 200)))
    if shape < 0.6:
        # The `az rest` layout, with anything in its reason, body and the text around them.
        body = rng.choice(('{"error": {"code": "ServiceUnavailable"}}', '{"error": {"code": "TooManyRequests"}}', ""))
        return f"{pieces(3)}ERROR: {pieces(6)}({pieces(2)}{body}{pieces(2)}){pieces(6)}".encode()
    return pieces(40).encode("utf-8")


@pytest.mark.parametrize("command", list(Command))
@pytest.mark.parametrize("stderr", [
    pytest.param(b'ERROR: Conflict\r(x)({"error": {"code": "ServiceUnavailable"}})\n', id="interior-cr"),
    pytest.param(b'ERROR: Conflict\r\n({"error": {"code": "ServiceUnavailable"}})\n', id="crlf-before-the-body"),
    pytest.param(b"ERROR: (" + b"[" * 100000 + b"\n", id="deep-nesting"),
    pytest.param(b"ERROR: (" + b"[" * 100000 + b")\n", id="deep-nesting-in-a-body"),
    pytest.param(b"ERROR: {" + b'"a":[' * 100000 + b"\n", id="deep-nesting-in-an-error-object"),
    pytest.param(b"ERROR: (" + b"(" * 5000 + b"{" * 5000 + b"\n", id="many-parentheses"),
    pytest.param(b"\xff\xfe\x00ERROR: \x80(\x81)\n", id="not-utf-8"),
    pytest.param(b"", id="empty"),
])
def test_the_classifier_names_a_category_for_any_stderr(stderr, command):
    assert azure_cli_errors.classify(stderr, command=command) in arm_resources._ERROR_TEXT


def test_the_classifier_names_a_category_for_random_stderr():
    rng = random.Random(20261212)
    for _ in range(3000):
        stderr = _adversarial_stderr(rng)
        for command in Command:
            try:
                code = azure_cli_errors.classify(stderr, command=command)
            except Exception as error:  # noqa: BLE001 - any exception is the failure under test
                pytest.fail(f"classify raised {type(error).__name__} for {command.name} and {stderr!r}")
            assert code in arm_resources._ERROR_TEXT, (command, stderr)
