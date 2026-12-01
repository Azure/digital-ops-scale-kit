"""Event Hub receipt check for the OPC UA solution sample.

The harness gives the identity that runs the tests Azure Event Hubs Data
Receiver on the sample's event hub, reads through a consumer group of its own
from the time the run started deploying the sample, and looks for an event that
the Site's asset produced. It publishes evidence, such as counts, timestamps and
property names, and never event bodies or property values.

Only the live read imports the Event Hubs client, so the classification and
wait logic run offline with fakes.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import queue
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol
from urllib.parse import urlparse

from tests.integration.helpers.azure import run_az

DATA_RECEIVER_ROLE_ID = "a638d3c7-ab3a-418d-83e6-5f17a39d4fde"
EVENT_HUB_API_VERSION = "2024-01-01"
ASSET_API_VERSION = "2025-10-01"
ROLE_ASSIGNMENT_API_VERSION = "2022-04-01"
CONSUMER_GROUP = "siteops-receipt-check"
EVENT_HUBS_RESOURCE = "https://eventhubs.azure.net"

# Connector properties that may carry the asset's UUID. Names are compared in
# lower case without a `ce_` prefix, and values without an `ms-aio:` prefix.
# From AIO 2610 the OPC UA connector no longer emits `uuid`, and carries the
# asset reference as `aioassetref: ms-aio:<asset-uuid>`, as Microsoft's OPC UA
# message format describes. The receipt evidence records which of these names
# an event carried and which one matched.
IDENTITY_PROPERTIES = frozenset({"aioassetref", "uuid", "externalassetid", "subject"})
# The evidence lists at most this many property names, and a failure message fewer.
PROPERTY_NAMES_IN_EVIDENCE = 50
PROPERTY_NAMES_IN_MESSAGE = 20


class ReceiptOutcome(str, Enum):
    """How a receipt check ended. Only `RECEIVED` passes."""

    RECEIVED = "received"
    NOT_OBSERVED = "not-observed"
    ACCESS_DENIED = "access-denied"
    UNREACHABLE = "unreachable"


def _text(value: Any) -> str:
    """Decode a property key or value. Kafka headers reach AMQP readers as bytes."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else ""


def _timestamp(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds") if value else None


def is_access_denied(error: BaseException) -> bool:
    """Whether a client error means the identity may not read the event hub."""
    return type(error).__name__ == "AuthenticationError" or "unauthorized" in str(error).lower()


@dataclass
class ReceiptCheck:
    """Classifies what the reader sees and keeps only publishable evidence."""

    started_at: datetime
    asset_uuid: str
    authorized: bool = False
    events_read: int = 0
    before_run: int = 0
    other_sources: int = 0
    identity_properties: set[str] = field(default_factory=set)
    property_names: set[str] = field(default_factory=set)
    matched_properties: tuple[str, ...] = ()
    matched_at: datetime | None = None
    access_denied: int = 0
    denied_while_reading: bool = False
    other_errors: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.started_at.tzinfo is None:
            raise ValueError("The run start must carry a time zone.")
        self.asset_uuid = self.asset_uuid.strip().lower()
        if not self.asset_uuid:
            raise ValueError("The asset UUID must not be empty.")

    @property
    def outcome(self) -> ReceiptOutcome:
        if self.matched_at is not None:
            return ReceiptOutcome.RECEIVED
        if self.authorized and (self.events_read or not self.denied_while_reading):
            return ReceiptOutcome.NOT_OBSERVED
        if self.access_denied:
            return ReceiptOutcome.ACCESS_DENIED
        return ReceiptOutcome.UNREACHABLE

    def observe(self, events: Iterable[Any]) -> None:
        """Classify a batch. Reads each event's enqueued time and properties only."""
        for event in events:
            self.events_read += 1
            enqueued = event.enqueued_time
            if enqueued is None or enqueued < self.started_at:
                self.before_run += 1
                continue
            matched = self._asset_properties(event.properties or {})
            if not matched:
                self.other_sources += 1
            elif self.matched_at is None:
                self.matched_at = enqueued
                self.matched_properties = matched

    def _asset_properties(self, properties: Mapping[Any, Any]) -> tuple[str, ...]:
        matched = set()
        for key, value in properties.items():
            self.property_names.add(_text(key))
            name = _text(key).lower().removeprefix("ce_")
            if name not in IDENTITY_PROPERTIES:
                continue
            self.identity_properties.add(name)
            if _text(value).strip().lower().removeprefix("ms-aio:") == self.asset_uuid:
                matched.add(name)
        return tuple(sorted(matched))

    def observe_error(self, error: BaseException) -> None:
        if is_access_denied(error):
            self.access_denied += 1
            self.denied_while_reading = self.denied_while_reading or self.authorized
        else:
            category = type(error).__name__
            self.other_errors[category] = self.other_errors.get(category, 0) + 1

    def evidence(self) -> dict[str, Any]:
        """Counts, timestamps and property names. Never bodies or property values."""
        seconds = None
        if self.matched_at is not None:
            seconds = round((self.matched_at - self.started_at).total_seconds(), 1)
        return {
            "outcome": self.outcome.value,
            "authorized": self.authorized,
            "eventsRead": self.events_read,
            "eventsBeforeRun": self.before_run,
            "eventsFromOtherSources": self.other_sources,
            "identityPropertiesSeen": sorted(self.identity_properties),
            "propertyNamesSeen": sorted(self.property_names)[:PROPERTY_NAMES_IN_EVIDENCE],
            "matchedProperties": list(self.matched_properties),
            "runStartedAt": _timestamp(self.started_at),
            "matchedEnqueuedAt": _timestamp(self.matched_at),
            "secondsAfterRunStart": seconds,
            "accessDeniedErrors": self.access_denied,
            "otherErrors": dict(sorted(self.other_errors.items())),
        }


def receipt_failure(check: ReceiptCheck, wait_seconds: float) -> str:
    """The failure message for an outcome other than `RECEIVED`, built from evidence."""
    outcome = check.outcome
    if outcome is ReceiptOutcome.NOT_OBSERVED:
        seen = ", ".join(sorted(check.identity_properties)) or "none"
        names = sorted(check.property_names)
        listed = ", ".join(names[:PROPERTY_NAMES_IN_MESSAGE]) or "none"
        if len(names) > PROPERTY_NAMES_IN_MESSAGE:
            listed += f" and {len(names) - PROPERTY_NAMES_IN_MESSAGE} more"
        return (
            "Event Hub receipt not observed. The deployment succeeded and the reader was "
            f"authorized, but no event from the Site's oven asset arrived in {wait_seconds:.0f}s. "
            f"Events read: {check.events_read}, enqueued before the run: {check.before_run}, "
            f"from other sources: {check.other_sources}. Identity properties seen: {seen}. "
            f"Property names seen: {listed}. Check the dataflow's health, that its Event Hub "
            "endpoint copies MQTT properties, and the AIO extension's Azure Event Hubs Data "
            "Sender role."
        )
    if outcome is ReceiptOutcome.ACCESS_DENIED:
        return (
            f"Event Hub access denied. The reader got {check.access_denied} authorization errors "
            f"and read no events in {wait_seconds:.0f}s. Check that Azure Event Hubs Data "
            "Receiver is assigned to the identity running the tests on the sample's event hub."
        )
    if outcome is ReceiptOutcome.UNREACHABLE:
        errors = ", ".join(f"{name} {count}" for name, count in sorted(check.other_errors.items()))
        return (
            f"Event Hub unreachable. The reader did not connect in {wait_seconds:.0f}s. "
            f"Errors by type: {errors or 'none'}."
        )
    raise ValueError("A received event is not a failure.")


class Reader(Protocol):
    def probe(self) -> None: ...

    def poll(self, timeout: float) -> tuple[str, Any] | None: ...


def wait_for_receipt(
    reader: Reader,
    check: ReceiptCheck,
    *,
    wait_seconds: float,
    poll_seconds: float = 10.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> ReceiptOutcome:
    """Wait for read access, then for the first event from the asset.

    One monotonic deadline covers both waits. Each evaluates before it sleeps,
    and a sleep never passes the deadline. `poll` returns `("events", batch)`,
    `("error", exception)` or `None` when nothing arrived in time.
    """
    deadline = clock() + wait_seconds
    while True:
        try:
            reader.probe()
            check.authorized = True
            break
        except Exception as error:
            check.observe_error(error)
        remaining = deadline - clock()
        if remaining <= 0:
            return check.outcome
        sleep(min(poll_seconds, remaining))
    while check.outcome is not ReceiptOutcome.RECEIVED:
        remaining = deadline - clock()
        if remaining <= 0:
            break
        item = reader.poll(min(poll_seconds, remaining))
        if item is None:
            continue
        kind, payload = item
        if kind == "events":
            check.observe(payload)
        else:
            check.observe_error(payload)
    return check.outcome


class CliTokenCredential:
    """Event Hubs credential that reuses the Azure CLI sign in."""

    def __init__(self) -> None:
        self._token: Any = None

    def get_token(self, *scopes: str, **kwargs: Any) -> Any:
        from azure.core.credentials import AccessToken

        if self._token is None or self._token.expires_on - time.time() < 300:
            proc = run_az(
                ["az", "account", "get-access-token", "--resource", EVENT_HUBS_RESOURCE, "-o", "json"],
                timeout=60,
            )
            try:
                token = json.loads(proc.stdout)
                self._token = AccessToken(token["accessToken"], int(token["expires_on"]))
            except (ValueError, KeyError, TypeError):
                raise RuntimeError("Azure CLI returned no usable Event Hubs token.") from None
        return self._token


@dataclass(frozen=True)
class ReaderAccess:
    """The consumer group and role assignment that let the harness read one event hub."""

    hub_id: str
    host: str
    principal_id: str
    principal_type: str

    @property
    def hub_name(self) -> str:
        return self.hub_id.rsplit("/", 1)[1]

    @property
    def consumer_group_id(self) -> str:
        return f"{self.hub_id}/consumergroups/{CONSUMER_GROUP}"

    @property
    def assignment_name(self) -> str:
        """Derived from the event hub, principal and role, so a rerun converges on it."""
        key = f"{CONSUMER_GROUP}:{self.hub_id.lower()}:{self.principal_id}:{DATA_RECEIVER_ROLE_ID}"
        return str(uuid.uuid5(uuid.NAMESPACE_URL, key))

    @property
    def assignment_id(self) -> str:
        return f"{self.hub_id}/providers/Microsoft.Authorization/roleAssignments/{self.assignment_name}"

    @property
    def redact(self) -> tuple[str, ...]:
        return (self.hub_id, self.host, self.principal_id, self.assignment_name)


def _arm_get(resource_id: str, api_version: str) -> dict[str, Any]:
    proc = run_az(
        ["az", "rest", "--method", "get", "--url", f"{resource_id}?api-version={api_version}", "-o", "json"],
        timeout=120,
        redact=(resource_id,),
    )
    try:
        value = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RuntimeError("An Azure Resource Manager read returned invalid JSON.") from None
    if not isinstance(value, dict):
        raise RuntimeError("An Azure Resource Manager read returned no object.")
    return value


def asset_uuid(asset_id: str) -> str:
    """The UUID Azure Device Registry gave the asset when it was created."""
    value = (_arm_get(asset_id, ASSET_API_VERSION).get("properties") or {}).get("uuid")
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError("The Site's asset reports no `uuid` in Azure Device Registry.")
    return value


def reader_access(namespace_id: str, hub_name: str, credential: CliTokenCredential) -> ReaderAccess:
    """Resolve the signed in principal and the namespace host without Microsoft Graph."""
    try:
        payload = credential.get_token().token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        principal_id = str(claims["oid"])
        account = json.loads(run_az(["az", "account", "show", "-o", "json"], timeout=60).stdout)
    except (ValueError, KeyError, IndexError, TypeError):
        raise RuntimeError("Could not read the signed in principal from Azure CLI.") from None
    user_type = (account.get("user") or {}).get("type")
    endpoint = (_arm_get(namespace_id, EVENT_HUB_API_VERSION).get("properties") or {}).get(
        "serviceBusEndpoint"
    )
    host = urlparse(endpoint).hostname if isinstance(endpoint, str) else None
    if not host:
        raise RuntimeError("The Event Hubs namespace reports no service endpoint.")
    return ReaderAccess(
        hub_id=f"{namespace_id}/eventhubs/{hub_name}",
        host=host,
        principal_id=principal_id,
        principal_type="User" if user_type == "user" else "ServicePrincipal",
    )


def grant_reader(access: ReaderAccess) -> None:
    """Create the consumer group and assign Azure Event Hubs Data Receiver on the event hub.

    Both writes are idempotent. An existing assignment of the role to the same
    principal on the event hub also gives read access, so it is accepted. A
    failure message starts with the outcome a test reports.
    """
    try:
        run_az(
            ["az", "rest", "--method", "put", "--body", "{}", "-o", "none",
             "--url", f"{access.consumer_group_id}?api-version={EVENT_HUB_API_VERSION}"],
            timeout=120,
            redact=access.redact,
        )
    except RuntimeError as error:
        raise RuntimeError(f"Event Hub reader not set up. No consumer group: {error}") from None
    try:
        run_az(
            ["az", "role", "assignment", "create",
             "--assignee-object-id", access.principal_id,
             "--assignee-principal-type", access.principal_type,
             "--role", DATA_RECEIVER_ROLE_ID,
             "--scope", access.hub_id,
             "--name", access.assignment_name,
             "-o", "none"],
            timeout=120,
            redact=access.redact,
        )
    except RuntimeError as error:
        if "RoleAssignmentExists" not in str(error):
            raise RuntimeError(
                "Event Hub access denied. Azure Event Hubs Data Receiver was not assigned on "
                f"the sample's event hub: {error}"
            ) from None


def remove_reader(access: ReaderAccess) -> None:
    """Delete the harness's role assignment and consumer group. Absent ones are skipped."""
    for resource_id, api_version in (
        (access.assignment_id, ROLE_ASSIGNMENT_API_VERSION),
        (access.consumer_group_id, EVENT_HUB_API_VERSION),
    ):
        try:
            run_az(
                ["az", "rest", "--method", "delete", "-o", "none",
                 "--url", f"{resource_id}?api-version={api_version}"],
                timeout=120,
                redact=access.redact,
            )
        except RuntimeError as error:
            if "notfound" not in str(error).lower().replace(" ", ""):
                raise


class EventHubReader:
    """Reads every partition on a worker thread and queues what arrives."""

    def __init__(self, access: ReaderAccess, started_at: datetime, credential: Any) -> None:
        from azure.eventhub import EventHubConsumerClient

        self._client = EventHubConsumerClient(
            fully_qualified_namespace=access.host,
            eventhub_name=access.hub_name,
            consumer_group=CONSUMER_GROUP,
            credential=credential,
            retry_total=1,
            load_balancing_interval=10,
        )
        self._started_at = started_at
        self._queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._thread: threading.Thread | None = None

    def probe(self) -> None:
        self._client.get_partition_ids()

    def poll(self, timeout: float) -> tuple[str, Any] | None:
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._client.receive_batch,
                kwargs={
                    "on_event_batch": lambda _context, batch: self._queue.put(("events", batch)),
                    "on_error": lambda _context, error: self._queue.put(("error", error)),
                    "starting_position": self._started_at,
                    "starting_position_inclusive": True,
                    "max_batch_size": 100,
                    "max_wait_time": 5,
                },
                daemon=True,
            )
            self._thread.start()
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self) -> None:
        self._client.close()
        if self._thread is not None:
            self._thread.join(timeout=30)


@contextlib.contextmanager
def _quiet_client_logs() -> Iterator[None]:
    """The Event Hubs client logs hosts and entity names, which test output must not carry."""
    logger = logging.getLogger("azure")
    level = logger.level
    logger.setLevel(logging.CRITICAL)
    try:
        yield
    finally:
        logger.setLevel(level)


def read_receipt(access: ReaderAccess, check: ReceiptCheck, *, wait_seconds: float) -> ReceiptOutcome:
    """Read the event hub from the run start until the asset's event arrives or time runs out."""
    with _quiet_client_logs():
        reader = EventHubReader(access, check.started_at, CliTokenCredential())
        try:
            return wait_for_receipt(reader, check, wait_seconds=wait_seconds)
        finally:
            reader.close()
