"""Offline contracts for the OPC UA sample's Event Hub receipt check.

Each negative control has a fake that a weaker check would accept: an event
from before the run, an event from another Site's asset, the asset's UUID in
a property that does not name the asset, and no event at all.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest
from azure.eventhub.exceptions import AuthenticationError, ConnectError

from tests.integration.helpers import eventhub
from tests.integration.helpers.eventhub import (
    DATA_RECEIVER_ROLE_ID,
    ReaderAccess,
    ReceiptCheck,
    ReceiptOutcome,
    grant_reader,
    receipt_failure,
    remove_reader,
    wait_for_receipt,
)

STARTED = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
ASSET = "0000aaaa-11bb-cccc-dd22-eeeeee333333"
OTHER_ASSET = "1111bbbb-22cc-dddd-ee33-ffffff444444"
HUB_ID = (
    "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-private"
    "/providers/Microsoft.EventHub/namespaces/ns-private/eventhubs/destinationeh"
)


class Event:
    def __init__(self, seconds, properties):
        self.enqueued_time = STARTED + timedelta(seconds=seconds)
        self.properties = properties

    @property
    def body(self):
        raise AssertionError("The receipt check read an event body.")


def _check(*events, authorized=True):
    check = ReceiptCheck(started_at=STARTED, asset_uuid=ASSET)
    check.authorized = authorized
    check.observe(events)
    return check


@pytest.mark.parametrize(
    ("properties", "matched"),
    [
        ({b"aioassetref": f"ms-aio:{ASSET.upper()}".encode()}, ["aioassetref"]),
        ({"aioassetref": f"ms-aio:{ASSET}", "subject": "oven"}, ["aioassetref"]),
        ({"uuid": ASSET, "subject": "oven"}, ["uuid"]),
        ({b"ce_subject": ASSET.encode(), b"ce_externalAssetId": ASSET.encode()},
         ["externalassetid", "subject"]),
    ],
    ids=["asset-reference-header", "asset-reference-without-uuid", "uuid", "cloud-event-headers"],
)
def test_a_fresh_event_from_the_asset_is_received(properties, matched):
    check = _check(Event(30, properties))

    assert check.outcome is ReceiptOutcome.RECEIVED
    assert check.evidence()["matchedProperties"] == matched
    assert check.evidence()["secondsAfterRunStart"] == 30.0


def test_an_event_from_before_the_run_is_not_received():
    stale = Event(-1, {"aioassetref": f"ms-aio:{ASSET}"})
    undated = Event(5, {"aioassetref": f"ms-aio:{ASSET}"})
    undated.enqueued_time = None

    check = _check(stale, undated)

    assert check.outcome is ReceiptOutcome.NOT_OBSERVED
    assert (check.events_read, check.before_run) == (2, 2)


@pytest.mark.parametrize(
    "properties",
    [
        {"aioassetref": f"ms-aio:{OTHER_ASSET}", "subject": "oven"},
        {"id": ASSET, "source": f"ms-aio:{ASSET}", "ce_dataschema": ASSET},
        {},
    ],
    ids=["another-sites-asset", "uuid-in-other-properties", "no-properties"],
)
def test_an_event_from_another_source_is_not_received(properties):
    check = _check(Event(30, properties))

    assert check.outcome is ReceiptOutcome.NOT_OBSERVED
    assert check.other_sources == 1



def test_evidence_names_every_property_of_events_from_the_run():
    """An event without an identity property counts as another source, and the evidence names
    what it carried, so a run shows whether the dataflow forwarded the connector's properties."""
    check = _check(
        Event(-1, {b"aioassetref": f"ms-aio:{ASSET}".encode()}),
        Event(30, {b"Payload Format Indicator": b"1", "traceparent": "00-trace"}),
    )

    assert check.outcome is ReceiptOutcome.NOT_OBSERVED
    assert check.evidence()["identityPropertiesSeen"] == []
    assert check.evidence()["propertyNamesSeen"] == ["Payload Format Indicator", "traceparent"]
    assert "Property names seen: Payload Format Indicator, traceparent." in receipt_failure(check, 300)


def test_a_failure_lists_a_bounded_number_of_property_names():
    names = {f"header-{index:02d}": "value" for index in range(25)}
    check = _check(Event(30, names))

    assert check.evidence()["propertyNamesSeen"] == sorted(names)
    message = receipt_failure(check, 300)
    assert "header-19 and 5 more." in message
    assert "header-20" not in message

def test_no_event_is_not_observed_once_authorized():
    check = _check()

    assert check.outcome is ReceiptOutcome.NOT_OBSERVED
    assert check.events_read == 0


def test_errors_separate_access_denied_from_unreachable():
    denied = _check(authorized=False)
    denied.observe_error(AuthenticationError("Management authentication failed."))
    denied.observe_error(ConnectError("amqp:unauthorized-access: 'Listen' claim(s) required"))
    refused_link = _check()
    refused_link.observe_error(ConnectError("amqp:unauthorized-access"))
    unreachable = _check(authorized=False)
    unreachable.observe_error(ConnectError("Failed to open the connection."))

    assert denied.outcome is ReceiptOutcome.ACCESS_DENIED
    assert denied.access_denied == 2
    assert refused_link.outcome is ReceiptOutcome.ACCESS_DENIED
    assert unreachable.outcome is ReceiptOutcome.UNREACHABLE
    assert unreachable.other_errors == {"ConnectError": 1}


def test_each_failure_names_its_outcome_and_publishes_no_values():
    not_observed = _check(Event(-5, {"uuid": ASSET}), Event(5, {"uuid": OTHER_ASSET}))
    denied = _check(authorized=False)
    denied.observe_error(AuthenticationError("denied"))
    unreachable = _check(authorized=False)
    unreachable.observe_error(ConnectError("down"))

    messages = {
        check.outcome: receipt_failure(check, 300) for check in (not_observed, denied, unreachable)
    }

    assert messages[ReceiptOutcome.NOT_OBSERVED].startswith("Event Hub receipt not observed.")
    assert "enqueued before the run: 1, from other sources: 1" in messages[
        ReceiptOutcome.NOT_OBSERVED
    ]
    assert messages[ReceiptOutcome.ACCESS_DENIED].startswith("Event Hub access denied.")
    assert messages[ReceiptOutcome.UNREACHABLE].startswith("Event Hub unreachable.")
    received = _check(Event(5, {"uuid": ASSET}))
    with pytest.raises(ValueError):
        receipt_failure(received, 300)
    for check in (not_observed, received):
        published = json.dumps(check.evidence()) + " ".join(messages.values())
        assert ASSET not in published and OTHER_ASSET not in published


class FakeReader:
    def __init__(self, denials, batches):
        self.denials = denials
        self.batches = list(batches)
        self.polls = 0

    def probe(self):
        if self.denials:
            self.denials -= 1
            raise AuthenticationError("Unauthorized access.")

    def poll(self, timeout):
        self.polls += 1
        self.now[0] += timeout
        return ("events", self.batches.pop(0)) if self.batches else None


def _wait(reader, wait_seconds=60):
    now = [0.0]
    reader.now = now
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    check = ReceiptCheck(started_at=STARTED, asset_uuid=ASSET)
    outcome = wait_for_receipt(
        reader, check, wait_seconds=wait_seconds, poll_seconds=10, clock=lambda: now[0], sleep=sleep
    )
    return outcome, check, sleeps


def test_wait_stops_at_the_first_event_from_the_asset():
    reader = FakeReader(
        denials=2,
        batches=[[Event(-1, {"uuid": ASSET})], [Event(5, {"uuid": OTHER_ASSET})],
                 [Event(9, {"uuid": ASSET})], [Event(10, {"uuid": ASSET})]],
    )

    outcome, check, sleeps = _wait(reader)

    assert outcome is ReceiptOutcome.RECEIVED
    assert (sleeps, reader.polls, check.access_denied) == ([10, 10], 3, 2)
    assert check.evidence()["matchedEnqueuedAt"] == "2026-11-30T12:00:09+00:00"


def test_wait_reports_access_denied_when_the_role_never_takes_effect():
    reader = FakeReader(denials=100, batches=[])

    outcome, check, sleeps = _wait(reader, wait_seconds=25)

    assert outcome is ReceiptOutcome.ACCESS_DENIED
    assert (sleeps, reader.polls) == ([10, 10, 5], 0)


def test_wait_reads_until_the_deadline_without_a_matching_event():
    reader = FakeReader(denials=0, batches=[[], [Event(5, {"uuid": OTHER_ASSET})]])

    outcome, check, _ = _wait(reader, wait_seconds=25)

    assert outcome is ReceiptOutcome.NOT_OBSERVED
    assert (reader.polls, check.other_sources) == (3, 1)


def _access(principal_id="11111111-2222-3333-4444-555555555555"):
    return ReaderAccess(
        hub_id=HUB_ID,
        host="ns-private.servicebus.windows.net",
        principal_id=principal_id,
        principal_type="ServicePrincipal",
    )


def test_grant_and_removal_address_one_assignment_on_the_event_hub(monkeypatch):
    calls = []
    monkeypatch.setattr(eventhub, "run_az", lambda args, **kwargs: calls.append((args, kwargs)))
    access = _access()

    grant_reader(access)
    remove_reader(access)

    put_group, create, delete_assignment, delete_group = (args for args, _ in calls)
    assert put_group[:6] == ["az", "rest", "--method", "put", "--body", "{}"]
    assert put_group[-1] == f"{HUB_ID}/consumergroups/siteops-receipt-check?api-version=2024-01-01"
    options = dict(zip(create[4::2], create[5::2]))
    assert create[:4] == ["az", "role", "assignment", "create"]
    assert options == {
        "--assignee-object-id": access.principal_id,
        "--assignee-principal-type": "ServicePrincipal",
        "--role": DATA_RECEIVER_ROLE_ID,
        "--scope": HUB_ID,
        "--name": access.assignment_name,
        "-o": "none",
    }
    assert delete_assignment[-1] == f"{access.assignment_id}?api-version=2022-04-01"
    assert delete_group[-1] == put_group[-1]
    assert all({HUB_ID, access.principal_id} <= set(kwargs["redact"]) for _, kwargs in calls)
    assert access.assignment_name == _access().assignment_name
    assert access.assignment_name != _access("99999999-2222-3333-4444-555555555555").assignment_name


def test_existing_or_absent_resources_pass_and_other_failures_raise(monkeypatch):
    def fail_with(message, command="role"):
        def run(args, **kwargs):
            if command in args:
                raise RuntimeError(message)
        return run

    monkeypatch.setattr(eventhub, "run_az", fail_with("(RoleAssignmentExists) exists"))
    grant_reader(_access())

    monkeypatch.setattr(eventhub, "run_az", fail_with("az rest failed: Not Found", "delete"))
    remove_reader(_access())

    monkeypatch.setattr(eventhub, "run_az", fail_with("(AuthorizationFailed) condition"))
    with pytest.raises(RuntimeError, match=r"^Event Hub access denied\..*AuthorizationFailed"):
        grant_reader(_access())
    monkeypatch.setattr(eventhub, "run_az", fail_with("(SkuNotSupported) basic", "put"))
    with pytest.raises(RuntimeError, match=r"^Event Hub reader not set up\..*SkuNotSupported"):
        grant_reader(_access())
    monkeypatch.setattr(eventhub, "run_az", fail_with("(AuthorizationFailed) condition", "delete"))
    with pytest.raises(RuntimeError, match="AuthorizationFailed"):
        remove_reader(_access())
