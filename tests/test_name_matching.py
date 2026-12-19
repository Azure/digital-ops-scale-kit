"""A declared name is suggested only for a misspelling of it, at every site that suggests one."""

import time
from collections import deque

import pytest

from siteops import name_matching
from siteops.manifest_selection import nearest_manifest
from siteops.models import _suggest_known_key
from siteops.name_matching import choices, distance, matches, suggestion
from siteops.workspace_compatibility import feature_suggestion

SKIPS = ("skipAllRoleAssignments", "skipSchemaRegistryStorageRoleAssignments",
         "skipAioSchemaRegistryRoleAssignments", "skipSecretSyncKeyVaultRoleAssignments")


@pytest.mark.parametrize("typed,declared", [
    ("skipallroleassignments", "skipAllRoleAssignments"),
    ("SKIPALLROLEASSIGNMENTS", "skipAllRoleAssignments"),
    ("skipAllRoleAssignment", "skipAllRoleAssignments"),
    ("arm-tags", "arm-tag"),
    ("skipAllRoleAsignments", "skipAllRoleAssignments"),
    ("skipallroleasignments", "skipAllRoleAssignments"),
    ("enableSecertSync", "enableSecretSync"),
    ("locaton", "location"),
    ("clster", "cluster"),
    ("wiat", "wait"),
    ("skipLalRoleAssignments", "skipAllRoleAssignments"),
    ("example.widgets-controls/v1", "example.widget-control/v1"),
    ("step-report/v1", "step-reports/v1"),
    ("test-manifes", "test-manifest"),
    # One letter at a word's edge, or a swap inside a prefixed word, is still a typing error.
    ("aio-nstall", "aio-install"),
    ("aio-unintsall", "aio-uninstall"),
    ("olcation", "location"),
    # A trailing s after two letters, and letters around a number or a version.
    ("resourceIds", "resourceId"),
    ("siteIds", "siteId"),
    ("aio-installs", "aio-install"),
    ("widgte-v2", "widget-v2"),
    ("widgte2", "widget2"),
])
def test_a_misspelling_that_keeps_every_word_matches(typed, declared):
    assert distance(typed, declared) is not None


@pytest.mark.parametrize("typed,declared", [
    # A 3 letter word allows only a swap of two of its own letters.
    ("skipAclRoleAssignments", "skipAllRoleAssignments"),
    ("skipAlRoleAssignments", "skipAllRoleAssignments"),
    ("skipAioRoleAssignments", "skipAllRoleAssignments"),
    ("skipAlRlleAssignments", "skipAllRoleAssignments"),
    # A letter added between two words is charged to the word that allows less.
    ("skipAllxxRoleAssignments", "skipAllRoleAssignments"),
    ("skipAllxRoleAssignments", "skipAllRoleAssignments"),
    # A number or a version never changes.
    ("step-reports/v2", "step-reports/v1"),
    ("opc-ua-connector-2", "opc-ua-connector-1"),
    ("release-2609", "release-2608"),
    # A word left out, added or reworded is not a misspelling.
    ("skipVaultRoleAssignments", "skipSecretSyncKeyVaultRoleAssignments"),
    ("skipRoleAssignments", "skipAllRoleAssignments"),
    ("deleteCluster", "forceDeleteCluster"),
    ("fooLocation", "location"),
    ("region", "deploymentRegion"),
    ("aio-uninstall", "aio-install"),
    ("aksee-delete", "aksee-upgrade"),
    ("description", "subscription"),
    # Two letters added, left out or replaced together at a word's start or end change the word, in either
    # direction.
    ("aio-install", "aio-uninstall"),
    ("aio-installation", "aio-uninstallation"),
    ("aio-uninstallation", "aio-installation"),
    ("provision", "deprovision"),
    ("deprovision", "provision"),
    ("register", "unregister"),
    ("widget-install", "widget-reinstall"),
    ("widget-install", "widget-installer"),
    ("widget-installer", "widget-install"),
    ("increaseLimit", "decreaseLimit"),
    ("internalAccess", "externalAccess"),
    # Too long, or not ASCII and not the same in another case.
    ("a" * 300, "a" * 300),
    ("lokätion", "location"),
    # Edits and the trailing s apply only to printable ASCII names.
    ("café", "cafés"),
    ("ß", "sss"),
    ("locat\tion", "location"),
    ("locat\x00ion", "location"),
])
def test_anything_else_does_not_match(typed, declared):
    assert distance(typed, declared) is None


@pytest.mark.parametrize("first,second", [
    # A digit typed for a letter, or added.
    ("clust3r", "cluster"),
    ("aio-instal2", "aio-install"),
    ("aio-install2", "aio-install"),
    ("clus3ter", "cluster"),
    ("deployment2-cluster", "deployment-cluster"),
    ("deployment12", "deployment"),
    ("deploymentv1", "deployment"),
    # A punctuation mark typed for a letter, or added.
    ("aio-inst_ll", "aio-install"),
    ("aio-inst@ll", "aio-install"),
    ("aio-inst-all", "aio-install"),
    ("aio-install-", "aio-install"),
    ("aio-install/", "aio-install"),
    ("aio install", "aioinstall"),
    # A trailing s after a number, a version, a punctuation mark or a one-letter word.
    ("step-reports/v1s", "step-reports/v1"),
    ("widget-v2s", "widget-v2"),
    ("v10s", "v10"),
    ("aio-install2s", "aio-install2"),
    ("release-2608s", "release-2608"),
    ("plant-opc1s", "plant-opc1"),
    ("123s", "123"),
    ("aio-install-s", "aio-install-"),
    ("widget-as", "widget-a"),
    ("stage-2as", "stage-2a"),
])
def test_a_number_a_version_or_a_punctuation_mark_must_already_match(first, second):
    """4986693994: a suggestion corrects letters only, so a name that adds, leaves out or changes a number, a version
    or a punctuation mark matches in neither direction."""
    assert (distance(first, second), distance(second, first)) == (None, None)


def test_names_that_differ_only_in_case_match_whatever_their_characters():
    assert distance("Café", "café") == 0 and distance("loc\tation", "LOC\tATION") == 0


def test_a_length_difference_beyond_two_edits_is_refused_without_a_search(monkeypatch):
    """Each edit changes the length by at most one, so such names cannot match, and searching them costs 64
    candidates a quarter of a second."""
    monkeypatch.setattr(name_matching, "_words", lambda name: pytest.fail("searched"))
    assert distance("Abcd" * 63, "Abcd" * 61) is None


class _CountingDeque(deque):
    """The search's queue, counting each state the search takes from it."""

    taken = 0

    def popleft(self):
        type(self).taken += 1
        return super().popleft()


def test_matching_stays_fast_at_the_contract_limits(monkeypatch):
    """A contract declares at most 64 inputs, and a name over 256 characters never matches. 64 such names that
    share a prefix of 4 letter words, against a name that matches none of them, are the case that once took
    20 seconds, since every alignment within two edits is tried. The search now takes about 72,000 states for
    all 64, where it once took 12 million, so the bound counts states, which no machine or coverage run changes.
    The clock only guards against a hang."""
    monkeypatch.setattr(name_matching, "deque", _CountingDeque)
    monkeypatch.setattr(_CountingDeque, "taken", 0)
    declared = [("Abcd" * 63) + f"{index:02d}Zz" for index in range(64)]
    start = time.perf_counter()
    found = matches(("Abcd" * 63) + "99Zz", declared)
    elapsed = time.perf_counter() - start
    assert found == () and 0 < _CountingDeque.taken <= 150_000, _CountingDeque.taken
    assert elapsed < 60, f"{elapsed:.2f} s"
    typed = declared[7][:5] + declared[7][6] + declared[7][5] + declared[7][7:120] + declared[7][121:]
    assert matches(typed, declared) == (declared[7],)


def test_the_nearest_names_are_all_returned_in_the_order_given():
    assert matches("tierHold", ["tierCold", "tierWarm", "tierBold"]) == ("tierCold", "tierBold")
    assert suggestion("tierHold", ["tierCold", "tierBold"]) is None
    assert matches("tierCodl", ["tierCold", "tierBold"]) == ("tierCold",)
    assert choices(("a", "b", "c", "d")) == ("a", "b", "c", "d") and choices(("a", "b", "c", "d", "e")) == ()


@pytest.mark.parametrize("typed", [
    "skipValutRoleAssignments", "skipStoragRoleAssignments", "skipAoiRoleAssignments", "skipAioRoleAssignments",
    "skipAdrRoleAssignments", "skipArcRoleAssignments", "skipAksRoleAssignments", "skipAmlRoleAssignments",
    "skipAltRoleAssignments", "skipEventHubsRoleAssignments", "skipRegistryRoleAssignments",
    "skipAioStorageRoleAssignments", "skipAioKeyVaultRoleAssignments", "skipaioroleassignments",
])
def test_no_guess_at_one_grant_is_offered_the_global_skip(typed):
    assert matches(typed, SKIPS) == ()


@pytest.mark.parametrize("feature,known,expected", [
    ("step-reports/v2", ["step-reports/v1", "manifest/v1"], ""),
    ("manifest/v2", ["manifest/v1", "step-reports/v1"], ""),
    ("aio.role-assignment-control/v3", ["aio.role-assignment-control/v1", "aio.role-assignment-control/v2"], ""),
    ("example.widget-contrl/v1", ["example.widget-control/v1"], " Did you mean example.widget-control/v1?"),
    ("step-reprots/v1", ["step-reports/v1"], " Did you mean step-reports/v1?"),
])
def test_a_missing_feature_is_never_offered_another_version(feature, known, expected):
    assert feature_suggestion(feature, known) == expected


MANIFESTS = [(name, f"manifests/{name}/manifest.yaml") for name in (
    "aio-install", "aio-resources", "aio-upgrade", "aksee-bootstrap", "aksee-upgrade", "secretsync",
    "secretsync-sample",
)]


@pytest.mark.parametrize("selection,expected", [
    ("aio-uninstall", None), ("aksee-install", None), ("aksee-delete", None), ("aio-reset", None),
    ("secretsync-install", None), ("aio-instal", "aio-install"), ("aksee-upgarde", "aksee-upgrade"),
])
def test_a_manifest_name_is_suggested_only_for_a_misspelling(selection, expected):
    nearest = nearest_manifest(selection, MANIFESTS)
    assert (nearest[0] if nearest else None) == expected


def test_an_install_selection_is_never_offered_an_uninstall_manifest():
    """The inverse of `aio-uninstall`: leaving out `un` changes the action, so it is not a misspelling either."""
    uninstall = ("aio-uninstall", "manifests/aio-uninstall/manifest.yaml")
    assert nearest_manifest("aio-install", [uninstall]) is None
    assert nearest_manifest("aio-instal", [("aio-install", "manifests/aio-install/manifest.yaml"), uninstall]) == (
        "aio-install", "manifests/aio-install/manifest.yaml")


@pytest.mark.parametrize("key,expected", [
    ("description", None), ("subscripton", "subscription"), ("paramters", "parameters"),
])
def test_an_unknown_key_is_offered_only_the_key_it_misspells(key, expected):
    assert _suggest_known_key(key, {"name", "subscription", "resourceGroup", "location", "parameters"}) == expected
