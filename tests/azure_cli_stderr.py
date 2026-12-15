# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""What Azure CLI writes to stderr for a failed call, for the tests of a resource read and the executor.

Each row holds the stderr, the command that writes it, the resource read's category for it, and whether
the executor counts it as transient, which lets a deployment's failed submission be sent again once
Azure reports the deployment missing. The executor runs only commands with an Azure SDK client and
`az deployment ... create`, so a row for `az rest` or a command that sends no request holds None there.
"""

import json

import pytest

from siteops.azure_cli_errors import Command

REST, SDK, DEPLOYMENT, LOCAL = Command.REST, Command.SDK, Command.DEPLOYMENT, Command.LOCAL


def rest_form(reason, code=None, body=None):
    """What `az rest` writes for a response: its reason phrase, then its body in parentheses."""
    text = body if body is not None else json.dumps({"error": {"code": code, "message": "Synthetic message."}})
    return f"ERROR: {reason}({text})\n".encode() if text else f"ERROR: {reason}\n".encode()


def sdk_form(code, message="Synthetic message."):
    """What a command with an Azure SDK client, such as `az resource show`, writes for an ARM error."""
    return f"ERROR: ({code}) {message}\nCode: {code}\nMessage: {message}\n".encode()


def json_body(code, message):
    return json.dumps({"error": {"code": code, "message": message}})


# azure-core refuses to send a token to an `http` endpoint before any request.
BEARER_REFUSAL = "Bearer token authentication is not permitted for non-TLS protected (non-https) URLs."
_ADVICE = b"Interactive authentication is needed. Please run:\naz logout\naz login\n"

# Azure CLI 2.70.0 and 2.94.1 wrote these, byte for byte, for a failed `az rest` call against a loopback
# server answering each status, with an ARM error body unless noted.
RECORDED_REST = [
    pytest.param(rest_form("Bad Request", "InvalidParameter"), "FAILED", id="400"),
    pytest.param(rest_form("Unauthorized", "AuthenticationFailed"), "FAILED", id="401"),
    pytest.param(rest_form("Unauthorized", "InvalidAuthenticationToken") + _ADVICE, "NOT_LOGGED_IN",
                 id="401-with-challenge"),
    pytest.param(rest_form("Forbidden", "AuthorizationFailed"), "FORBIDDEN", id="403"),
    pytest.param(rest_form("Not Found", "ResourceNotFound"), "NOT_FOUND", id="404"),
    pytest.param(rest_form("Not Found", "ResourceGroupNotFound"), "NOT_FOUND", id="404-group"),
    pytest.param(rest_form("Conflict", "Conflict"), "FAILED", id="409"),
    pytest.param(rest_form("Too Many Requests", "TooManyRequests"), "THROTTLED", id="429"),
    pytest.param(rest_form("Too Many Requests", "SubscriptionRequestsThrottled"), "THROTTLED",
                 id="429-subscription"),
    # AKS's resource provider answers a throttled request with the code `Throttled`.
    pytest.param(rest_form("Too Many Requests", "Throttled"), "THROTTLED", id="429-throttled"),
    pytest.param(rest_form("", "Throttled"), "THROTTLED", id="429-throttled-without-reason"),
    pytest.param(rest_form("Internal Server Error", "InternalServerError"), "SERVER_ERROR", id="500"),
    pytest.param(rest_form("Internal Server Error", body=json_body(
        "InternalServerError", "The resource was not found in a cache.",
    )), "SERVER_ERROR", id="500-saying-not-found"),
    pytest.param(rest_form("Bad Gateway", "BadGateway"), "SERVER_ERROR", id="502"),
    pytest.param(rest_form("Service Unavailable", "ServiceUnavailable"), "SERVER_ERROR", id="503"),
    pytest.param(rest_form("Gateway Timeout", "GatewayTimeout"), "SERVER_ERROR", id="504"),
    pytest.param(rest_form("Internal Server Error", body="<html>Synthetic failure.</html>"), "SERVER_ERROR",
                 id="500-not-json"),
    pytest.param(rest_form("", "ServiceUnavailable"), "SERVER_ERROR", id="503-without-reason"),
    pytest.param(rest_form("Bad Gateway", body=""), "SERVER_ERROR", id="502-without-body"),
    pytest.param(
        b"ERROR: The command failed with an unexpected error. Here is the traceback:\n"
        b"ERROR: HTTPConnectionPool(host='127.0.0.1', port=<port>): Max retries exceeded with url: /x "
        b"(Caused by NewConnectionError(\"Failed to establish a new connection\"))\nTraceback (most recent call last):\n",
        "FAILED", id="connection-refused",
    ),
    pytest.param(
        b"ERROR: HTTPSConnectionPool(host='127.0.0.1', port=<port>): Max retries exceeded with url: /x "
        b"(Caused by SSLError(SSLCertVerificationError(1, '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify "
        b"failed: self-signed certificate (_ssl.c:1085)')))\nCertificate verification failed. This typically "
        b"happens when using Azure CLI behind a proxy that intercepts traffic with a self-signed certificate.\n",
        "FAILED", id="untrusted-certificate",
    ),
]

# What both versions wrote for `az resource show`, through the handler that reports an Azure SDK error.
RECORDED_SDK = [
    pytest.param(sdk_form("AuthorizationFailed"), "FORBIDDEN", False, id="403"),
    pytest.param(sdk_form("ResourceNotFound"), "NOT_FOUND", False, id="404"),
    pytest.param(sdk_form("ResourceGroupNotFound"), "NOT_FOUND", False, id="404-group"),
    pytest.param(sdk_form("TooManyRequests"), "THROTTLED", True, id="429"),
    pytest.param(sdk_form("SubscriptionRequestsThrottled"), "THROTTLED", True, id="429-subscription"),
    pytest.param(sdk_form("Throttled"), "THROTTLED", True, id="429-throttled"),
    pytest.param(b"ERROR: Operation returned an invalid status 'Too Many Requests'\n", "THROTTLED", True,
                 id="429-not-json"),
    pytest.param(sdk_form("InternalServerError"), "SERVER_ERROR", True, id="500"),
    pytest.param(sdk_form("InternalServerError", "The resource was not found in a cache."), "SERVER_ERROR", True,
                 id="500-saying-not-found"),
    pytest.param(sdk_form("BadGateway"), "SERVER_ERROR", True, id="502"),
    pytest.param(sdk_form("ServiceUnavailable"), "SERVER_ERROR", True, id="503"),
    pytest.param(sdk_form("GatewayTimeout"), "SERVER_ERROR", True, id="504"),
    pytest.param(b"ERROR: Operation returned an invalid status 'Internal Server Error'\n", "SERVER_ERROR", True,
                 id="500-not-json"),
    pytest.param(f"ERROR: {BEARER_REFUSAL}\n".encode(), "INVALID_ENDPOINT", False, id="http-endpoint"),
]


def read_cases(recorded):
    """The stderr and the read's category of each recorded row, for a read's or a list's own test."""
    return [pytest.param(*param.values[:2], id=param.id) for param in recorded]


def _commanded(command, recorded):
    return [pytest.param(param.values[0], command, param.values[1], (param.values[2:] or (None,))[0],
                         id=f"{command.name.lower()}-{param.id}")
            for param in recorded]


def _row(stderr, command, read, resend, row_id):
    return pytest.param(stderr.encode() if isinstance(stderr, str) else stderr, command, read, resend, id=row_id)


_PROVIDER = "ERROR: (InvalidParameter) The value '{0}' is not allowed.\r\nCode: InvalidParameter\r\n" \
            "Message: The value '{0}' is not allowed.\r\n"

ROWS = [
    *_commanded(REST, RECORDED_REST),
    *_commanded(SDK, RECORDED_SDK),
    # Azure CLI 2.94.1's code renders these: an Azure SDK error with inner details, `az deployment`'s error
    # object for a deployment it refused before it started, and its HTTP client's failed connections.
    _row(b"ERROR: (Conflict) Outer.\nCode: Conflict\nMessage: Outer.\nException Details:\t(TooManyRequests) Inner.\n"
         b"\tCode: TooManyRequests\n\tMessage: Inner.\n", SDK, "FAILED", False, "throttling-only-in-details"),
    _row(b'ERROR: (Conflict) Outer.\nCode: Conflict\nMessage: Outer.\nInner error: {\n    "code": '
         b'"InternalServerError",\n    "message": "Inner."\n}\n', SDK, "FAILED", False, "server-error-only-in-inner-error"),
    _row(sdk_form("InvalidParameter", "The value 'ServiceUnavailable' is not allowed."), SDK, "FAILED", False,
         "code-in-a-message"),
    _row(sdk_form("InvalidParameter", "Unsupported value:\n(Throttled) is not allowed."), DEPLOYMENT, "FAILED", False,
         "code-on-a-message-line"),
    # Compute answers a throttled request with `OperationNotAllowed` and `TooManyRequests` in its details.
    _row(b"ERROR: (OperationNotAllowed) Operation could not be completed.\nCode: OperationNotAllowed\n"
         b"Message: Operation could not be completed.\nException Details:\t(TooManyRequests) Too many requests.\n"
         b"\tCode: TooManyRequests\n\tMessage: Too many requests.\n", DEPLOYMENT, "FAILED", False,
         "compute-429-operation-not-allowed"),
    _row(b'ERROR: {"code": "Throttled", "message": "Retry later."}\n', DEPLOYMENT, "THROTTLED", True,
         "refused-deployment-throttled"),
    _row(b'ERROR: {"code": "InvalidTemplate", "message": "Deployment template validation failed."}\n', DEPLOYMENT,
         "FAILED", False, "refused-deployment-invalid-template"),
    _row(b'ERROR: {"code": "Conflict", "message": "Outer."}\n\nInner Errors: \n'
         b'{"code": "TooManyRequests", "message": "Inner."}\n', DEPLOYMENT, "FAILED", False,
         "refused-deployment-throttling-only-in-inner-errors"),
    _row(b"ERROR: ('Connection aborted.', ConnectionResetError(10054, 'An existing connection was forcibly closed "
         b"by the remote host', None, 10054, None))\n", DEPLOYMENT, "FAILED", True, "connection-reset-windows"),
    _row(b"ERROR: ('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))\n", SDK, "FAILED",
         True, "connection-reset-linux"),
    _row(b"ERROR: HTTPSConnectionPool(host='management.azure.com', port=443): Read timed out. (read timeout=300)\n",
         DEPLOYMENT, "FAILED", True, "read-timed-out"),
    _row(b"ERROR: ('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))\n",
         DEPLOYMENT, "FAILED", True, "closed-without-a-response"),
    _row(b"ERROR: (<HTTPSConnection(host='management.azure.com', port=443) at 0x22e316727b0>, 'Connection to "
         b"management.azure.com timed out. (connect timeout=300)')\n", DEPLOYMENT, "FAILED", True,
         "connect-timed-out"),
    _row(b"ERROR: HTTPSConnection(host='management.azure.com', port=443): Failed to establish a new connection: "
         b"[Errno 111] Connection refused\n", SDK, "FAILED", True, "connection-refused-linux"),
    # Windows's refusal stays unknown, as it was before Site Ops read Azure CLI's forms.
    _row(b"ERROR: HTTPSConnection(host='management.azure.com', port=443): Failed to establish a new connection: "
         b"[WinError 10061] No connection could be made because the target machine actively refused it\n", SDK,
         "FAILED", False, "connection-refused-windows"),
    _row(b"ERROR: ('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))\n", REST, "FAILED",
         None, "connection-reset-from-az-rest"),
    # Azure CLI 2.94.1's own messages, and its refusal of an `http` endpoint, which counts only as the whole
    # of the record's first line.
    _row(b"ERROR: Please run 'az login' to setup account.\n", REST, "NOT_LOGGED_IN", None, "setup-account"),
    _row(b"ERROR: User 'someone@example.com' does not exist in MSAL token cache. Run `az login`.\n", SDK,
         "NOT_LOGGED_IN", False, "not-in-token-cache"),
    _row(b"ERROR: Could not retrieve credential from local cache for service principal 00000000. Run `az login` "
         b"for this service principal.\n", SDK, "NOT_LOGGED_IN", False, "service-principal-not-in-cache"),
    _row(b"ERROR: AADSTS50173: The provided grant has expired. TokensValidFrom date (before which tokens are not "
         b"valid) is '2026-01-01'.\nInteractive authentication is needed. Please run:\naz login\n", REST,
         "NOT_LOGGED_IN", None, "expired-grant"),
    _row(b"ERROR: AADSTS50079: You must enroll in MFA to access '00000000' (Azure Resource Manager).\n"
         b"Interactive authentication is needed. Please run:\naz login\n", SDK, "NOT_LOGGED_IN", False,
         "sign-in-needs-mfa"),
    _row(b"ERROR: Subscription '00000000-0000-0000-0000-000000000001' not found. Check the spelling and casing and "
         b"try again.\n", SDK, "SUBSCRIPTION_MISSING", False, "subscription-not-found"),
    _row(b"ERROR: Subscription '00000000-0000-0000-0000-000000000001' not found. Profile has tenant-level account "
         b"only.\n", REST, "SUBSCRIPTION_MISSING", None, "tenant-level-account"),
    _row(b"ERROR: No subscription found. Run 'az account set' to select a subscription.\n", LOCAL,
         "SUBSCRIPTION_MISSING", None, "no-subscription"),
    _row(f"ERROR: {BEARER_REFUSAL}\r\n", SDK, "INVALID_ENDPOINT", False, "http-endpoint-crlf"),
    _row(f"ERROR: {BEARER_REFUSAL}", SDK, "INVALID_ENDPOINT", False, "http-endpoint-without-a-line-end"),
    _row(f"ERROR: {BEARER_REFUSAL}\nTo learn more, run az cloud show.\n", SDK, "INVALID_ENDPOINT", False,
         "http-endpoint-then-advice"),
    _row(sdk_form("ProviderSpecificFailure", BEARER_REFUSAL), SDK, "FAILED", False, "http-refusal-in-a-message"),
    _row(sdk_form("AuthorizationFailed", BEARER_REFUSAL), SDK, "FORBIDDEN", False, "http-refusal-after-a-code"),
    _row(f"ERROR: {BEARER_REFUSAL} Retry later.\n", SDK, "FAILED", False, "http-refusal-then-more"),
    _row(f"ERROR: The command failed.\n{BEARER_REFUSAL}\n", SDK, "FAILED", False, "http-refusal-on-a-later-line"),
    _row(f"ERROR: The command failed.\nERROR: {BEARER_REFUSAL}\n", SDK, "FAILED", False,
         "http-refusal-on-a-later-error-line"),
    _row(rest_form("Bad Request", body=json_body("X", BEARER_REFUSAL)), REST, "FAILED", None,
         "http-refusal-in-a-json-body"),
    _row(rest_form("Bad Request", body=BEARER_REFUSAL), REST, "FAILED", None, "http-refusal-in-a-text-body"),
    # A message that is not on the list is not Azure CLI's, whatever it says.
    _row(b"ERROR: Sign in failed (1). Please run 'az login' to setup account.\n", SDK, "FAILED", False,
         "unlisted-message"),
    # Without an `ERROR: ` line, a form counts where stderr starts.
    _row(b"(TooManyRequests) Synthetic.\n", SDK, "THROTTLED", True, "code-without-an-error-line"),
    _row(b"Code: Throttled\nMessage: Synthetic.\n", SDK, "THROTTLED", True, "code-line-without-an-error-line"),
    _row(b"Operation returned an invalid status 'Bad Gateway'\n", SDK, "SERVER_ERROR", True,
         "status-without-an-error-line"),
    _row(b"Validation failed:\n(TooManyRequests) Synthetic.\n", SDK, "FAILED", False, "code-on-a-later-line"),
    _row(b"Validation failed:\nCode: Throttled\n", SDK, "FAILED", False, "code-line-on-a-later-line"),
    _row(f"{BEARER_REFUSAL}\n", SDK, "INVALID_ENDPOINT", False, "http-endpoint-without-an-error-line"),
    # The first error record decides. A message, a body and a later line are the server's text.
    _row("WARNING: check\r\nERROR: Operation returned an invalid status 'Bad Gateway'\r\n", SDK, "SERVER_ERROR",
         True, "status-after-a-warning"),
    _row("WARNING: Advisory\r\nERROR: (BadArgument) Invalid value\r\n\tCode: TenantRequestsThrottled\r\n"
         "ERROR: (BadGateway)\r\n", DEPLOYMENT, "FAILED", False, "later-error-line"),
    _row("ERROR: (GatewayTimeout) Principal could not be found.", SDK, "SERVER_ERROR", True,
         "code-before-not-found-words"),
    _row("ERROR: (InvalidParameter) Upstream reported ERROR: (Throttled) while validating.", DEPLOYMENT, "FAILED",
         False, "error-line-in-a-message"),
    _row("ERROR: (Conflict) See log error: (ServiceUnavailable) for details.", DEPLOYMENT, "FAILED", False,
         "code-in-parentheses-in-a-message"),
    _row("ERROR: (InvalidParameter) Rate-limit mode\n(throttled) is unsupported.\n", DEPLOYMENT, "FAILED", False,
         "code-word-on-a-message-line"),
    _row("ERROR: (InvalidParameter) Template line:\n\t(TooManyRequests) example\n", DEPLOYMENT, "FAILED", False,
         "code-on-an-indented-message-line"),
    _row("ERROR: (InvalidParameter) Rejected:\nCode: Throttled\nCode: InvalidParameter\nMessage: Rejected:\n"
         "Code: Throttled\n", DEPLOYMENT, "FAILED", False, "code-line-in-a-message"),
    _row("ERROR: (Conflict) Policy check failed:\n  code: serviceunavailable\n", DEPLOYMENT, "FAILED", False,
         "code-key-in-a-message"),
    _row("ERROR: (InvalidParameter) The value '{\"code\": \"Throttled\"}' is not allowed.", DEPLOYMENT, "FAILED",
         False, "json-code-in-a-message"),
    _row("ERROR: (InvalidParameter) Invalid payload: {'code': 'BadGateway'}", DEPLOYMENT, "FAILED", False,
         "python-code-in-a-message"),
    _row('ERROR: (Conflict) Parameter "code": "throttled" rejected.', DEPLOYMENT, "FAILED", False,
         "quoted-code-in-a-message"),
    _row("ERROR: (Conflict) Another operation on the resource was throttled.", DEPLOYMENT, "FAILED", False,
         "throttled-in-a-message"),
    _row("ERROR: (BadArgument) " + "x" * 131072 + ' {"code":"TenantRequestsThrottled"}\r\n', DEPLOYMENT, "FAILED",
         False, "long-message"),
    # A provider's message is never Azure CLI's status, timeout or connection report.
    _row(_PROVIDER.format("HTTP status code: 429"), DEPLOYMENT, "FAILED", False, "status-in-a-message"),
    _row(_PROVIDER.format("connection reset"), DEPLOYMENT, "FAILED", False, "connection-reset-in-a-message"),
    _row(_PROVIDER.format("Read timed out"), DEPLOYMENT, "FAILED", False, "timed-out-in-a-message"),
    _row("ERROR: (InvalidParameter) Rejected.\nCode: InvalidParameter\nMessage: Rejected.\nException Details:\t"
         "(Detail) The service is temporarily unavailable.\n", DEPLOYMENT, "FAILED", False, "unavailable-in-details"),
    _row(sdk_form("LinkedAuthorizationFailed", "The client does not have authorization to perform action."), SDK,
         "FORBIDDEN", False, "linked-authorization-failed"),
    _row(sdk_form("InvalidParameter", "The client does not have authorization to perform action."), SDK,
         "FAILED", False, "authorization-words-in-a-message"),
    _row(sdk_form("Token-Expired", "Please run 'az login' to setup account."), SDK, "FAILED", False,
         "sign-in-words-in-a-message"),
    _row(sdk_form("InvalidParameter", "Proxy said HTTPSConnectionPool(host='x', port=443): Read timed out."),
         DEPLOYMENT, "FAILED", False, "transport-report-in-a-message"),
    _row(rest_form("Bad Request", body="HTTPSConnectionPool(host='x', port=443): Read timed out."), REST, "FAILED",
         None, "transport-report-in-a-body"),
    # `az deployment`'s error object fills its line. Any other JSON names no code.
    _row('ERROR: {"error": {"code": "ResourceNotFound", "message": "Synthetic."}}\n', DEPLOYMENT, "NOT_FOUND", False,
         "error-envelope"),
    _row('ERROR: {"error": {"code": "Throttled", "message": "Retry later."}}', DEPLOYMENT, "THROTTLED", True,
         "throttled-error-envelope"),
    _row("ERROR: " + json.dumps({"message": 'Retry for the value "x".', "code": "BadGateway"}) + "\t\r\n",
         DEPLOYMENT, "SERVER_ERROR", True, "error-object-reordered"),
    _row('ERROR: {"code": "Throttled", "message": "Synthetic."} and more\n', DEPLOYMENT, "FAILED", False,
         "error-object-then-more"),
    _row('ERROR: {"result": {"code": "Throttled", "message": "Please run az login"}}\n', DEPLOYMENT, "FAILED",
         False, "other-json"),
    _row('ERROR: {"result": {"code": "ServiceUnavailable"}}', DEPLOYMENT, "FAILED", False, "code-in-other-json"),
    _row('ERROR: {"error": {"code": "InvalidParameter", "message": "bad"}, "debug": {"code": "Throttled"}}',
         DEPLOYMENT, "FAILED", False, "code-beside-the-envelope"),
    _row('ERROR: {"code": "Throttled"}', DEPLOYMENT, "FAILED", False, "code-without-a-message"),
    _row('ERROR: {"code":"BadGateway","message":{"text":"report"}}\r\n', DEPLOYMENT, "FAILED", False,
         "message-that-is-not-text"),
    _row('ERROR: {"message":"invalid", "error":null, "code":"BadGateway"}', DEPLOYMENT, "FAILED", False,
         "envelope-without-an-error"),
    _row('ERROR: [{"error":{"code":"ServerTimeout","message":"sample"}}]\r\n', DEPLOYMENT, "FAILED", False,
         "array"),
    # Azure CLI 2.70.0's and 2.94.1's template handler prints a failed request's body as Azure sent it, so the
    # record can be a wrapped envelope, or any text at all.
    _row('ERROR: {\r\n  "error": {\r\n    "code": "TooManyRequests",\r\n    "message": "Retry later."\r\n  }\r\n}\n',
         DEPLOYMENT, "THROTTLED", True, "wrapped-envelope-crlf"),
    _row('ERROR: {\n  "error": {\n    "code": "ServiceUnavailable"\n  }\n}\n', DEPLOYMENT, "SERVER_ERROR", True,
         "wrapped-envelope-lf"),
    _row('ERROR: {\n  "error": {"code": "Conflict", "message": "x"}\n}\nERROR: (Throttled) Retry later.\n',
         DEPLOYMENT, "FAILED", False, "wrapped-envelope-then-another-record"),
    _row('ERROR: {\n  "error": {"code": "TooManyRequests"}\n} and more\n', DEPLOYMENT, "FAILED", False,
         "wrapped-envelope-then-text"),
    _row('ERROR: {"error": {"code": "Conflict", "message": "x", "details": [{"code": "TooManyRequests"}]}}\n',
         DEPLOYMENT, "FAILED", False, "throttling-only-in-envelope-details"),
    _row('ERROR: \r\n{"error": {"code": "BadGateway"}}\r\n', DEPLOYMENT, "SERVER_ERROR", True,
         "envelope-after-a-line-break"),
    _row("ERROR: <html><body>Service Unavailable</body></html>\n", DEPLOYMENT, "FAILED", False, "raw-html-body"),
    _row('ERROR: {"code": "DeploymentFailed", "message": "Connection reset by the server."}\n', DEPLOYMENT,
         "FAILED", False, "connection-reset-in-an-error-object"),
    # An `az rest` body is the server's text. Only a body that is one JSON document has a code, at its root.
    _row(rest_form("Internal Server Error", body="<html>\n(ResourceNotFound) Synthetic.</html>"), REST,
         "SERVER_ERROR", None, "code-line-in-a-body"),
    _row(rest_form("Internal Server Error", body="ResourceNotFound) Synthetic."), REST, "SERVER_ERROR", None,
         "body-that-reads-as-a-code"),
    _row(rest_form("Conflict", body="<html>\n(TooManyRequests) Synthetic.</html>"), REST, "FAILED", None,
         "code-line-in-a-body-of-another-status"),
    _row(rest_form("Conflict", body="<html>\nOperation returned an invalid status 'Service Unavailable'"), REST,
         "FAILED", None, "status-line-in-a-body"),
    _row(rest_form("Not Found", body=' {"error": {"code": "SubscriptionNotFound"}}'), REST, "SUBSCRIPTION_MISSING",
         None, "body-after-a-space"),
    _row(rest_form("", body='\r\n\t{"error": {"code": "ServiceUnavailable"}}'), REST, "SERVER_ERROR", None,
         "body-after-white-space-without-a-reason"),
    _row('ERROR: Bad Gateway(\r\n {"error": {\r\n "code": "Throttled",\r\n "message":"retry"\r\n }}\r\n)\r\n', REST,
         "THROTTLED", None, "pretty-json-and-crlf"),
    _row('WARNING: Could not refresh.\r\nERROR: Bad Request(\r\n{"error":{"code":"tHrOtTlEd","message":'
         '"bad \\"argument\\"."}}\r\n)\r\n', REST, "THROTTLED", None, "code-in-another-case"),
    _row("ERROR: Bad Request(" + json.dumps({"error": {
        "code": "BadArgument", "message": 'Use "a\\"b" not {\'code\': \'RequestTimeout\'}.',
    }}) + ")", REST, "FAILED", None, "escaped-quotes-in-a-body"),
    _row('ERROR: Bad Request(<html>Example: ({"error": {"code": "ServiceUnavailable"}})</html>)', REST, "FAILED",
         None, "json-quoted-in-html"),
    _row('ERROR: Bad Request(<html>Example: ({"error": {"code": "Throttled"}})</html>)', REST, "FAILED", None,
         "throttled-quoted-in-html"),
    _row('ERROR: Bad Request(The field was rejected. Reference sample ({"error":{"code":"Throttled"}}))', REST,
         "FAILED", None, "json-quoted-in-text"),
    _row('ERROR: Bad Request({"error":{"code":"Throttled"}} trailing non-JSON data)', REST, "FAILED", None,
         "json-with-trailing-data"),
    _row('ERROR: Bad Request([{"error":{"code":"Throttled"}}])\n', REST, "FAILED", None, "json-array"),
    _row('ERROR: Bad Request({"payload":[{"error":{"code":"SubscriptionRequestsThrottled"}}]})', REST, "FAILED",
         None, "nested-envelope"),
    _row('ERROR: Bad Request({"code": "Throttled", "field": "status"})', REST, "FAILED", None, "code-at-the-root"),
    _row('ERROR: Bad Request({"data": {"code": "Throttled"}})', REST, "FAILED", None, "code-in-other-data"),
    _row('ERROR: Bad Request({"error": {"code": "InvalidParameter", "message": "Rejected {\'code\': \'Throttled\'}"}})',
         REST, "FAILED", None, "code-in-a-body-message"),
    _row('ERROR: Bad Request(<html><script>const x = {"code": "GatewayTimeout"};</script></html>)', REST, "FAILED",
         None, "code-in-a-script"),
    _row("ERROR: Bad Request(<html>\n(TooManyRequests) cached\n</html>)\n", REST, "FAILED", None,
         "code-on-a-body-line"),
    _row("ERROR: Bad Request(Validation failed:\nCode: InternalServerError\n)\n", REST, "FAILED", None,
         "code-line-in-a-text-body"),
    _row('ERROR: Bad Request({"error": {"code": "InvalidParameter", "message": "The job timed out."}})\n', REST,
         "FAILED", None, "timed-out-in-a-body"),
    # Azure CLI's own messages and advice count only outside the body, after the parenthesis that ends stderr.
    _row(rest_form("Conflict", body="<html>\n(ResourceNotFound) Synthetic.</html>"), REST, "FAILED", None,
         "not-found-code-in-a-body"),
    _row(rest_form("Unauthorized", body="<html>\n(AuthorizationFailed) Synthetic.</html>"), REST, "FAILED", None,
         "forbidden-code-in-a-body"),
    _row(rest_form("Unauthorized", body=json_body("InvalidAuthenticationToken", "Run az login.")), REST, "FAILED",
         None, "az-login-in-a-json-body"),
    _row(rest_form("Unauthorized", body="Please run 'az login' to setup account."), REST, "FAILED", None,
         "az-login-in-a-text-body"),
    _row(rest_form("Conflict", body=json_body("Conflict", "Subscription 'x' not found.")), REST, "FAILED", None,
         "subscription-message-in-a-body"),
    _row(rest_form("", body=json_body("Conflict", "Please run 'az login'.")), REST, "FAILED", None,
         "az-login-in-a-body-without-a-reason"),
    _row(rest_form("", body="<html>\n(ResourceNotFound) Synthetic.</html>"), REST, "FAILED", None,
         "not-found-code-in-a-body-without-a-reason"),
    _row(rest_form("", body="Please run 'az login' to setup account."), REST, "FAILED", None,
         "az-login-in-a-text-body-without-a-reason"),
    _row(rest_form("", body="ResourceNotFound)Synthetic."), REST, "FAILED", None,
         "code-then-text-in-a-body-without-a-reason"),
    _row(b"ERROR: Conflict(1) (ResourceNotFound))\n", REST, "FAILED", None, "number-then-a-parenthesis"),
    _row(b'ERROR: Unauthorized("err") AuthorizationFailed)\n', REST, "FAILED", None, "text-then-a-parenthesis"),
    _row(b'ERROR: Unauthorized({"error": {"code": "InvalidAuthenticationToken"}})\nPlease run az login)\n', REST,
         "FAILED", None, "line-that-the-body-closes"),
    _row(b'ERROR: Unauthorized({"error": {"code": "InvalidAuthenticationToken"}}) Please run az login\n', REST,
         "FAILED", None, "text-after-the-body"),
    _row(rest_form("Unauthorized", body='"Synthetic message."') + b"Please run 'az login' to setup account.\n", REST,
         "FAILED", None, "message-after-the-body"),
    _row(b'ERROR: Bad Request({"error": {"code": "ResourceNotFound"}})\nERROR: Please run az login\n', REST, "FAILED",
         None, "error-line-after-the-body"),
    _row(rest_form("Unauthorized", body="<html>Denied.</html>") + _ADVICE, REST, "NOT_LOGGED_IN", None,
         "advice-after-a-text-body"),
    _row(b"ERROR: (<html>Please run az login</html>)\n", REST, "FAILED", None, "text-body-without-a-reason"),
    # A reason phrase is words of letters, right before the body. Any other split of a reason from its body is
    # not provable, so the response is opaque.
    _row(rest_form("Service  Unavailable", "ServiceUnavailable"), REST, "SERVER_ERROR", None, "two-spaces"),
    _row(rest_form("Service  Unavailable", body=""), REST, "SERVER_ERROR", None, "two-spaces-without-a-body"),
    _row(rest_form("Service\tUnavailable", "ServiceUnavailable"), REST, "SERVER_ERROR", None, "tab"),
    _row(rest_form("Error 503", "ServiceUnavailable"), REST, "FAILED", None, "digits"),
    _row(rest_form("Conflict ", body=json_body("Conflict", "Please run 'az login'.")), REST, "FAILED", None,
         "space-before-the-body"),
    _row(rest_form("Conflict: retry", body=json_body("Conflict", "Subscription 'x' not found.")), REST, "FAILED",
         None, "punctuation"),
    _row(rest_form("Service Unavailable (maintenance)", "ServiceUnavailable"), REST, "FAILED", None,
         "parenthesis-in-the-reason"),
    _row(rest_form("Conflict(retry)", "ServiceUnavailable"), REST, "FAILED", None,
         "parenthesis-without-a-space-in-the-reason"),
    _row(rest_form("(retry)", "ServiceUnavailable"), REST, "FAILED", None, "reason-that-starts-with-a-parenthesis"),
    _row("ERROR: Conflict (retry)(<html>ResourceNotFound is not an allowed value.</html>)", REST, "FAILED", None,
         "qualified-reason-with-not-found-in-html"),
    _row("ERROR: Conflict (retry)(<html>Please run az login before retrying.</html>)", REST, "FAILED", None,
         "qualified-reason-with-az-login-in-html"),
    _row('ERROR: Conflict (retry)({"error":{"code":"ServiceUnavailable"}})', REST, "FAILED", None,
         "qualified-reason-with-a-json-body"),
    _row("ERROR: Conflict (retry)(<html>status code: 429</html>)", REST, "FAILED", None,
         "qualified-reason-with-a-status-in-html"),
    _row("ERROR: Too Many Requests (retry)(<html>x</html>)", REST, "FAILED", None, "qualified-throttling-reason"),
    _row("ERROR: Conflict(retry)(<html>ResourceNotFound</html>)", REST, "FAILED", None, "ambiguous-split"),
    # A status line that leads the record counts only for a command with an Azure SDK client. `az rest` writes
    # none, and `az deployment ... create` can print a raw body that holds one.
    _row("ERROR: status code: 429 TooManyRequests", SDK, "THROTTLED", True, "status-429"),
    _row("ERROR: status code: 503 ServiceUnavailable", SDK, "SERVER_ERROR", True, "status-503"),
    _row("ERROR: status code: 403 Forbidden", SDK, "FORBIDDEN", False, "status-403"),
    _row("ERROR: status code: 503 ServiceUnavailable", REST, "FAILED", None, "status-from-az-rest"),
    # The executor's own whole-text checks still come first, for any command.
    _row("ERROR: (Throttled) Check SubscriptionNotFound, ResourceNotFound and InvalidTemplate.", DEPLOYMENT,
         "THROTTLED", False, "subscription-words-in-a-throttled-message"),
    _row("ERROR: (Throttled) Check ResourceNotFound and InvalidTemplate.", DEPLOYMENT, "THROTTLED", False,
         "not-found-words-in-a-throttled-message"),
    _row("ERROR: (Throttled) Check InvalidTemplate.", DEPLOYMENT, "THROTTLED", False,
         "permanent-words-in-a-throttled-message"),
]
