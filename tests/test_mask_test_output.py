"""Live test output is masked before it reaches a job log or a published JUnit report."""

import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, quote_plus

import pytest

from tests.yaml_documents import cached_safe_load

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "mask-test-output.py"
FILTER = "2>&1 | python3 -I -S -B scripts/mask-test-output.py stream"
TENANT = "0b5d4c1e-2f3a-4b6c-8d9e-0f1a2b3c4d5e"
CLUSTER = "9e8d7c6b-5a4f-4e3d-a2c1-b0a9f8e7d6c5"
TOKEN = "eyJhbGciOiJub25lIn0.eyJzdWIiOiJzaXRlIn0.c2lnbmF0dXJl"
SIGNATURE = "c2lnbmF0dXJlLWtleQ%3D%3D"
ACCOUNT_KEY = "YWNjb3VudC1rZXk="
# Each value reaches the output through its own channel: a failure, a warning, a property and a
# collection error. The underscores check GUIDs inside compound identifiers.
SAMPLE = f'''
import warnings


def test_credential_issuer_matches_the_cluster(record_property):
    resolved = "https://oidc.example.net/{TENANT}/{CLUSTER}/"
    issuer = "https://oidc.example.net/{TENANT}/{CLUSTER}"
    record_property("identity", "uami_{CLUSTER}")
    warnings.warn("cluster arc_{CLUSTER} is slow")
    print("{TOKEN}", "https://account.blob.core.windows.net/c?sv=1&sig={SIGNATURE}", "AccountKey={ACCOUNT_KEY};")
    assert issuer == resolved
'''
BROKEN = f'raise RuntimeError("subscription sub_{TENANT} is not readable")\n'
# Workers can color a diff, and a JUnit report writes the escape as `#x1B`. The masker removes the colors
# itself, so a color code cannot split a GUID.


def _text(report: Path) -> str:
    elements = list(ElementTree.parse(report).getroot().iter())
    values = [*(item.text or "" for item in elements), *(v for item in elements for v in item.attrib.values())]
    return "\n".join(values)


@pytest.mark.parametrize("options", [["-v"], ["-vv", "-n", "2"]], ids=["repository-default", "workflow-xdist"])
def test_published_output_masks_every_channel_and_keeps_the_difference(tmp_path, options):
    (tmp_path / "test_sample.py").write_text(SAMPLE, encoding="utf-8")
    (tmp_path / "test_broken.py").write_text(BROKEN, encoding="utf-8")
    report = tmp_path / "report.xml"
    raw = subprocess.run(
        [
            sys.executable, "-m", "pytest", *options, "--tb=long", "-p", "no:cacheprovider",
            "--continue-on-collection-errors", "-o", "junit_logging=all", f"--junitxml={report}",
            f"--basetemp={tmp_path / 'basetemp'}",
        ],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=120, check=False,
    )
    terminal = raw.stdout + raw.stderr
    assert raw.returncode == 1, terminal
    assert f"arc_{CLUSTER}" in terminal and f"sub_{TENANT}" in terminal
    assert f"uami_{CLUSTER}" in _text(report)
    masked = subprocess.run(
        [sys.executable, str(SCRIPT), "stream"], input=terminal,
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=True,
    ).stdout
    published = tmp_path / "published.xml"
    subprocess.run([sys.executable, str(SCRIPT), "junit", str(report), str(published)], timeout=60, check=True)
    junit = _text(published)
    clusters = {}
    for channel, published in (("log", masked), ("junit", junit)):
        # The final segments catch a GUID that a shortened value cut at `...`.
        for value in (TENANT, CLUSTER, TENANT[-8:], CLUSTER[-8:], TOKEN, SIGNATURE, ACCOUNT_KEY):
            assert value not in published
        assert "<token>" in published and "sig=<secret>" in published and "AccountKey=<secret>" in published
        assert "\x1b" not in published and "#x1B" not in published
        slash = re.search(r"^E\s+[-+] https://oidc\.example\.net/<guid-\d+>/(<guid-\d+>)/$", published, re.M)
        assert slash, published
        assert re.search(rf"^E\s+[-+] https://oidc\.example\.net/<guid-\d+>/{slash[1]}$", published, re.M)
        clusters[channel] = slash[1]
    # One stream numbers a GUID once, so the warning names the cluster from the failed comparison.
    assert f"arc_{clusters['log']}" in masked
    assert f"uami_{clusters['junit']}" in junit and re.search(r"sub_<guid-\d+>", masked)


GROUP = "rg-Site-Pool-1"
OPAQUE = "opaque.Token-value~1"
OVERRIDES = json.dumps({"munich-dev": {"subscription": TENANT, "vault": "kv-private-munich"}})
# An assertion compares ARM IDs whose group differs only in case. Credentials appear as headers and as text.
CONFIGURED = f"""E  assert '/subscriptions/{TENANT}/resourceGroups/{GROUP.upper()}/providers/x' == \
'/subscriptions/{TENANT}/resourcegroups/{GROUP.lower()}/providers/x'
headers {{'Authorization': 'SharedKey account:{ACCOUNT_KEY}', 'Accept': 'json'}}
Authorization: Bearer {OPAQUE}
retry with bearer {OPAQUE} on kv-private-munich for munich-dev in {GROUP}_fleet
"""


def test_configured_groups_and_credentials_are_masked_in_the_log_and_the_report(tmp_path):
    environment = {**os.environ, "MASK_RESOURCE_GROUPS": f"rg-other, {GROUP}", "SITE_OVERRIDES": OVERRIDES}
    log = subprocess.run(
        [sys.executable, str(SCRIPT), "stream"], input=CONFIGURED, env=environment,
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=True,
    ).stdout
    raw, published = tmp_path / "raw.xml", tmp_path / "published.xml"
    suite = ElementTree.Element("testsuite")
    case = ElementTree.SubElement(suite, "testcase", name=f"test_group[{GROUP}]")
    ElementTree.SubElement(case, "failure", message=CONFIGURED).text = CONFIGURED
    ElementTree.ElementTree(suite).write(raw, encoding="utf-8", xml_declaration=True)
    subprocess.run([sys.executable, str(SCRIPT), "junit", str(raw), str(published)],
                   env=environment, timeout=60, check=True)
    # The raw report stays as pytest wrote it, and only the separate copy is masked.
    assert GROUP in raw.read_text(encoding="utf-8")
    for output in (log, _text(published)):
        for value in (GROUP.casefold(), OPAQUE.casefold(), ACCOUNT_KEY.casefold(), "kv-private-munich", "munich-dev"):
            assert value not in output.casefold()
        assert "/resourceGroups/<resource-group-1>/" in output and "/resourcegroups/<resource-group-1>/" in output
        assert "'Authorization': '<secret>'" in output and "Authorization: <secret>" in output
        assert "bearer <token>" in output and "<resource-group-1>_fleet" in output
        assert "/subscriptions/<guid-1>/" in output
    assert "test_group[<resource-group-1>]" in _text(published)


ESCAPED = 'kv "private" \\ vault/é'
HTML = "share<private> & it's"
SAS = "https://acct.blob.core.windows.net/c?sv=1&sig=c2lnbmF0dXJl"
# Encoders escape an override value in several ways, and a token can contain a configured value.
ENCODED = "\n".join((
    "payload " + json.dumps({"vault": ESCAPED}),
    "payload " + json.dumps({"vault": ESCAPED}, ensure_ascii=False).replace("/", "\\/"),
    "html " + json.dumps(HTML)[1:-1].replace("<", "\\u003C").replace(">", "\\u003E").replace("&", "\\u0026")
    .replace("'", "\\u0027"),
    f"repr {ESCAPED!r}",
    "Authorization: Bearer xyzmunichtoken123",
    f"retry with bearer abcmunichdef456 for {SAS}",
)) + "\n"

def test_credentials_are_masked_before_configured_values_in_their_escaped_forms(tmp_path):
    environment = {**os.environ, "SITE_OVERRIDES": json.dumps(
        {"site": {"vault": ESCAPED, "region": "munich", "share": SAS, "html": HTML}})}
    log = subprocess.run(
        [sys.executable, str(SCRIPT), "stream"], input=ENCODED, env=environment,
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=True,
    ).stdout
    raw, published = tmp_path / "raw.xml", tmp_path / "published.xml"
    suite = ElementTree.Element("testsuite")
    ElementTree.SubElement(ElementTree.SubElement(suite, "testcase", name="case"), "failure").text = ENCODED
    ElementTree.ElementTree(suite).write(raw, encoding="utf-8", xml_declaration=True)
    subprocess.run([sys.executable, str(SCRIPT), "junit", str(raw), str(published)],
                   env=environment, timeout=60, check=True)
    for output in (log, _text(published)):
        # No part of a token survives, even where it contains a configured value.
        for value in ("private", "xyz", "token123", "abc", "def456", "acct.blob", "c2lnbmF0dXJl"):
            assert value not in output, output
        assert output.count("payload {\"vault\": \"<secret>\"}") == 2
        assert "repr '<secret>'" in output and "html <secret>" in output
        assert "Authorization: <secret>" in output and "bearer <token>" in output

@pytest.mark.parametrize("document", [
    f"<testsuites><testcase name='{TENANT}'>",
    f"<?xml version='1.0' encoding='x-unknown'?><testcase name='{TENANT}'/>",
    f"<?xml version='1.0' encoding='cp932'?><testcase name='{TENANT}'/>",
], ids=["truncated", "unknown-encoding", "multi-byte-encoding"])
def test_a_report_that_cannot_be_masked_publishes_nothing(tmp_path, document):
    raw, published = tmp_path / "raw.xml", tmp_path / "published.xml"
    raw.write_text(document, encoding="utf-8")
    published.write_text(f"<stale name='{TENANT}'/>", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "junit", str(raw), str(published)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 1 and "Traceback" not in result.stderr
    assert sorted(path.name for path in tmp_path.iterdir()) == ["raw.xml"]
    assert TENANT not in result.stderr + result.stdout


def _junit_main(tmp_path, monkeypatch, failing):
    """Run the junit mode in process, with each removal that `failing` selects raising."""
    module, _ = _masker()
    for name in ("MASK_RESOURCE_GROUPS", "MASK_VALUES", "SITE_OVERRIDES", "INTEGRATION_SELECTOR"):
        monkeypatch.delenv(name, raising=False)
    removals = []
    unlink = Path.unlink

    def faulty(self, missing_ok=False):
        removals.append(self.name)
        if failing(self, removals):
            raise PermissionError("The file is locked.")
        unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", faulty)
    raw, published = tmp_path / "raw.xml", tmp_path / "published.xml"
    return module.main(["junit", str(raw), str(published)]), raw, published


def test_an_earlier_report_that_cannot_be_removed_fails_without_publishing(tmp_path, monkeypatch, capsys):
    (tmp_path / "raw.xml").write_text(f"<testcase name='{TENANT}'/>", encoding="utf-8")
    (tmp_path / "published.xml").write_text("<stale/>", encoding="utf-8")
    code, _, published = _junit_main(tmp_path, monkeypatch, lambda path, _: path.name == "published.xml")
    assert code == 1 and capsys.readouterr().err == "An earlier report could not be removed, so nothing was published.\n"
    # The step fails, so its upload does not run, and nothing new was written.
    assert published.read_text(encoding="utf-8") == "<stale/>"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["published.xml", "raw.xml"]


def test_a_failed_removal_after_a_masking_failure_keeps_that_failure(tmp_path, monkeypatch, capsys):
    (tmp_path / "raw.xml").write_text(f"<testsuites><testcase name='{TENANT}'", encoding="utf-8")
    # The first removal of each path succeeds, and every later one fails.
    code, _, published = _junit_main(tmp_path, monkeypatch, lambda path, removals: removals.count(path.name) > 1)
    captured = capsys.readouterr()
    assert code == 1 and captured.err == "The JUnit report raw.xml could not be masked, so nothing was published.\n"
    assert not published.exists() and TENANT not in captured.out + captured.err


def test_site_overrides_mask_site_names_and_string_values_only():
    module, _ = _masker()
    _, strings = module.configured({"SITE_OVERRIDES": json.dumps(
        {"munich": {"vault": "kv-munich", "port": 8080, "debug": True, "zones": [1, "zone-a"]}})})
    # Numbers and booleans are outside the guarantee, so short digits do not hide counts in the log.
    assert {"munich", "kv-munich", "zone-a"} <= set(strings) and not {"8080", "1", "True", "true"} & set(strings)


@pytest.mark.parametrize(("selector", "masked", "visible"), [
    ("name=e2e-12345678-1-2609-sync-on", {"e2e-12345678-1-2609-sync-on"}, set()),
    ("name=munich, name=sites/berlin.yaml ,environment=prod",
     {"munich", "sites/berlin.yaml", "berlin"}, {"prod", "environment", "sites"}),
    ("name=sites\\hamburg.YML", {"sites\\hamburg.YML", "hamburg"}, {"sites"}),
    ("name=site.v2", {"site.v2"}, {"site"}),
    ("environment=prod", set(), {"prod", "environment"}),
], ids=["one-name", "names-and-a-label", "windows-file", "dotted-name", "label-only"])
def test_a_selector_masks_each_selected_site_name(selector, masked, visible):
    """pytest can print a selected Site's name bare, so the masker reads each `name=` value, and a
    Site file's name without its folder and YAML suffix, but no other key's value."""
    module, _ = _masker()
    _, strings = module.configured({"INTEGRATION_SELECTOR": selector})

    assert masked <= set(strings) and not visible & set(strings)


SITE_NAME = "e2e-99887766-1-2609-sync-on"
# A fixture's repr and an assertion's explanation carry the Site name, whatever the message says.
SITE_SAMPLE = f'''
import dataclasses
import enum

import pytest


class Status(enum.Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclasses.dataclass
class SiteResult:
    target: str
    status: Status


@pytest.fixture
def result():
    return SiteResult(target="{SITE_NAME}", status=Status.FAILED)


def test_a_masked_failure_message(result):
    pytest.fail("Site '<site>' did not succeed.")


def test_an_assertion_explanation(result):
    assert result.status is Status.SUCCEEDED, "Site '<site>' did not succeed."
'''


def test_a_selected_site_name_never_reaches_the_log_or_the_report(tmp_path):
    (tmp_path / "test_site.py").write_text(SITE_SAMPLE, encoding="utf-8")
    report = tmp_path / "report.xml"
    raw = subprocess.run(
        [sys.executable, "-m", "pytest", "-v", "--tb=long", "-p", "no:cacheprovider", f"--junitxml={report}"],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=120, check=False,
    )
    terminal = raw.stdout + raw.stderr
    # Both fixture arguments and the explanation, as the E2E workflow's `--tb=long` prints them.
    assert raw.returncode == 1 and terminal.count(SITE_NAME) >= 3, terminal
    # A cluster name that differs from the Site name, as a dispatch input can set it.
    environment = {**os.environ, "INTEGRATION_SELECTOR": f"name={SITE_NAME}", "MASK_VALUES": "custom-arc-7"}
    masked = subprocess.run(
        [sys.executable, str(SCRIPT), "stream"], input=terminal, env=environment,
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=True,
    ).stdout
    published = tmp_path / "published.xml"
    subprocess.run(
        [sys.executable, str(SCRIPT), "junit", str(report), str(published)], env=environment, timeout=60,
        check=True,
    )

    for output in (masked, _text(published)):
        assert SITE_NAME not in output and "target='<secret>'" in output


def test_the_published_report_is_a_separate_path(tmp_path):
    raw = tmp_path / "report.xml"
    raw.write_text(f"<testcase name='{TENANT}'/>", encoding="utf-8")
    result = subprocess.run([sys.executable, str(SCRIPT), "junit", str(raw), str(raw)],
                            capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 1 and TENANT in raw.read_text(encoding="utf-8")
    missing = subprocess.run([sys.executable, str(SCRIPT), "junit", str(tmp_path / "missing.xml"), str(raw)],
                             capture_output=True, text=True, timeout=60, check=False)
    assert missing.returncode == 0 and not raw.exists()


@pytest.mark.parametrize("overrides", ["{not json", "[]", "[" * 10_000 + "]" * 10_000],
                         ids=["invalid-json", "not-a-mapping", "too-deep"])
def test_a_configuration_failure_publishes_nothing_and_removes_an_earlier_report(tmp_path, overrides):
    raw, published = tmp_path / "raw.xml", tmp_path / "published.xml"
    raw.write_text(f"<testcase name='{TENANT}'/>", encoding="utf-8")
    published.write_text(f"<stale name='{TENANT}'/>", encoding="utf-8")
    (tmp_path / "published.xml.partial").write_text(f"<stale name='{TENANT}'/>", encoding="utf-8")
    environment = {**os.environ, "SITE_OVERRIDES": overrides}
    result = subprocess.run([sys.executable, str(SCRIPT), "junit", str(raw), str(published)], env=environment,
                            capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 1 and "nothing was published" in result.stderr
    assert sorted(path.name for path in tmp_path.iterdir()) == ["raw.xml"]
    stream = subprocess.run([sys.executable, str(SCRIPT), "stream"], input=f"tenant {TENANT}\n", env=environment,
                            capture_output=True, text=True, timeout=60, check=False)
    assert stream.returncode == 1 and stream.stdout == "" and TENANT not in stream.stderr


def test_values_that_the_tests_add_to_the_values_file_are_masked_in_the_report_and_the_log(tmp_path):
    """The live role tests learn private names, such as a storage account's, only as they run, and add each to
    the file that MASK_VALUES_FILE names before any output that can hold it."""
    values = tmp_path / "mask-values"
    values.write_text("plantedaccount\n", encoding="utf-8")
    environment = {**os.environ, "MASK_VALUES_FILE": str(values)}
    raw, published = tmp_path / "raw.xml", tmp_path / "published.xml"
    raw.write_text("<testcase name='storageAccounts/plantedaccount'/>", encoding="utf-8")
    subprocess.run([sys.executable, str(SCRIPT), "junit", str(raw), str(published)], env=environment,
                   timeout=60, check=True)
    log = subprocess.run([sys.executable, str(SCRIPT), "stream"], input="account plantedaccount\n", env=environment,
                         capture_output=True, text=True, encoding="utf-8", timeout=60, check=True).stdout
    for output in (_text(published), log):
        assert "plantedaccount" not in output and "<secret>" in output


def test_the_stream_masks_a_value_from_the_line_after_it_is_added(tmp_path):
    module, _ = _masker()
    values = tmp_path / "mask-values"

    class Source:
        """Adds a value to the file once the first line is read, as a test reads a name after a deployment."""

        def __init__(self):
            self.lines = [f"before {TENANT}\n", "account latevault\n", f"after {TENANT} latevault\n", ""]

        def readline(self):
            if len(self.lines) == 3:
                with values.open("a", encoding="utf-8") as handle:
                    handle.write("latevault\npartial")
            return self.lines.pop(0)

    log, mask = io.StringIO(), module.Masker()
    module.mask_stream(Source(), log, mask, values)
    assert log.getvalue().splitlines() == ["before <guid-1>", "account <secret>", "after <guid-1> <secret>"]
    # A line without its newline yet is not a value.
    assert "latevault" in mask.secrets and "partial" not in mask.secrets


def test_an_unreadable_values_file_publishes_nothing(tmp_path):
    raw, published = tmp_path / "raw.xml", tmp_path / "published.xml"
    raw.write_text(f"<testcase name='{TENANT}'/>", encoding="utf-8")
    environment = {**os.environ, "MASK_VALUES_FILE": str(tmp_path)}
    result = subprocess.run([sys.executable, str(SCRIPT), "junit", str(raw), str(published)], env=environment,
                            capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 1 and "nothing was published" in result.stderr and not published.exists()


# Adversarial cases for the masker. Each case must not leave any listed value, compared without case, in
# the log or the report. A report holds each case in a name, an attribute and text, with every escape
# written as `#x1B`, as pytest writes it. Masking is line based: a value that output wraps across lines
# is not matched as a whole, so a multi-line value is masked line by line instead.
VAULT = "kv-private-munich"
CORPUS_ENVIRONMENT = {
    # Group names may hold parentheses and letters that URL encoding escapes.
    "MASK_RESOURCE_GROUPS": " , rg-pool-alpha,, rg-private(1),rg-m\u00fcnchen",
    "SITE_OVERRIDES": json.dumps({"site": {
        "vault": VAULT, "sas": SAS, "escaped": ESCAPED, "html": HTML, "lines": "line-one-alpha\nline-two-beta",
        # Short values that are also parts of a GUID, and values that are empty or only spaces.
        "segment": "4b6c", "short": "2f3a", "blank": "", "space": "   ",
        # Two values that overlap in the output.
        "first": "alpha-bravo", "second": "bravo-charlie",
        # Values that a form encodes with a plus sign, and that Python escapes with a backslash.
        "spaced": "spaced vault name", "apostrophe": "don't-share-this", "quotes": 'say "hello" now',
        # A non-ASCII letter encodes to other bytes or escapes in another case.
        "umlaut": "kv-m\u00fcnchen-private",
        # A credential pattern can start inside this value.
        "vault-url": "https://kv-private-munich.vault.azure.net/",
        # Values whose case folding changes length, and a value the output can write with a ligature.
        "street": "Stra\u00dfe-in-Wei\u00df", "ligature": "file-share-key",
        # Values next to combining marks that belong to the text around them, and a value that only simple
        # case folding equates with the output.
        "accent": "g\u00f3", "mark-first": "\u0323go", "mark-last": "a\u0323", "dotted-i": "istanbul-key",
    }}),
    "INTEGRATION_SELECTOR": "name=selected-site-private,environment=e2e",
    # The second value folds to the shape of a GUID.
    "MASK_VALUES": " arc-private-cluster , caf\ufb00ace-0000-0000-0000-000000000000 ",
}
UPPER_HTML = str.maketrans({"<": "\\u003C", ">": "\\u003E", "&": "\\u0026", "'": "\\u0027"})
CORPUS = [
    ("ansi-inside-guid", f"id {TENANT[:13]}\x1b[31m{TENANT[13:]}\x1b[0m done", [TENANT[:8], TENANT[-12:]], []),
    ("ansi-around-guid", f"\x1b[1;31m{TENANT}\x1b[0m done", [TENANT[:8], TENANT[-12:]], ["<guid-1> done"]),
    ("ansi-inside-bearer", "retry with bearer abcdef\x1b[31m123456ghij done", ["abcdef", "123456ghij"],
     ["bearer <token> done"]),
    ("ansi-inside-jwt", f"{TOKEN[:12]}\x1b[0m{TOKEN[12:]} done", [TOKEN[:12], TOKEN[-12:]], ["<token> done"]),
    ("ansi-inside-group", "/resourceGroups/rg-pool-\x1b[33mALPHA\x1b[0m/providers", ["pool-alpha"],
     ["/resourceGroups/<resource-group-1>/providers"]),
    ("ansi-inside-override", "vault kv-private-\x1b[0mmunich done", ["kv-private", "munich"], ["vault <secret> done"]),
    ("osc-hyperlink-and-title", "\x1b]8;;https://kv-private-munich.vault.azure.net\x1b\\link\x1b]8;;\x1b\\ "
     "title \x1b]0;rg-pool-alpha\x07 done", ["kv-private", "pool-alpha"], ["link title  done"]),
    ("json-escaped", "payload " + json.dumps({"v": ESCAPED}), ["private"], []),
    ("python-repr", f"value {ESCAPED!r}", ["private"], []),
    ("unicode-escaped", json.dumps(ESCAPED) + " " + json.dumps(HTML)[1:-1].translate(UPPER_HTML), ["private"], []),
    ("url-and-query", f"https://portal.example/#@x/resource/subscriptions/{TENANT}/resourceGroups/RG-Pool-Alpha"
     f"/overview?vault={VAULT}&sig=c2lnbmF0dXJl&AccountKey=a2V5LXZhbHVl", [TENANT[:8], "pool-alpha", "kv-private",
                                                                          "c2lnbmF0dXJl", "a2V5LXZhbHVl"], []),
    ("percent-encoded-url", "https://app.example/next?url=" + quote(SAS, safe=""), ["acct", "c2lnbmF0dXJl"], []),
    ("mixed-case-group", "rg-POOL-alpha and Rg-Pool-Alpha and RG-POOL-ALPHA", ["pool-alpha"],
     ["<resource-group-1> and <resource-group-1> and <resource-group-1>"]),
    ("value-inside-guid", f"{TENANT} {CLUSTER}", [TENANT[:8], TENANT[-12:], CLUSTER[:8], CLUSTER[-12:]],
     ["<guid-1> <guid-2>"]),
    ("multi-line-value", "first line-one-alpha\nsecond line-two-beta\n", ["line-one", "line-two"],
     ["first <secret>\nsecond <secret>"]),
    ("very-long-line", "x" * 300_000 + f" {TENANT} {VAULT} bearer abcdefgh123456 " + "y" * 300_000,
     [TENANT[:8], "kv-private", "abcdefgh123456"], [" <guid-1> <secret> bearer <token> "]),
    ("empty-and-whitespace-values", f"keep   spacing and {VAULT}", ["kv-private"], ["keep   spacing and <secret>"]),
    ("overlapping-values", "call alpha-bravo-charlie now", ["alpha", "charlie"], ["call <secret> now"]),
    ("cluster-in-extension-id", f"/subscriptions/{TENANT}/resourceGroups/rg-pool-alpha/providers/Microsoft.Kubernetes"
     "/connectedClusters/ARC-Private-Cluster/providers/Microsoft.KubernetesConfiguration/extensions/aio",
     ["private-cluster", TENANT[:8], "pool-alpha"],
     ["/resourceGroups/<resource-group-1>/providers/Microsoft.Kubernetes/connectedClusters/<secret>/providers/"]),
    ("form-encoded-value", "search?q=spaced+vault+name&page=2", ["spaced"], ["search?q=<secret>&page=2"]),
    ("backslash-quoted-values", "print('don\\'t-share-this') said \"say \\\"hello\\\" now\"", ["share-this", "hello"],
     ["print('<secret>') said \"<secret>\""]),
    ("encoded-group-path", "/resourceGroups/rg-private%281%29/providers then /resourcegroups/RG-PRIVATE(1)/x and "
     "/resourceGroups/rg-m%c3%bcnchen/y with /resourceGroups/RG-M\u00dcNCHEN/z", ["rg-private", "%281%29", "nchen"],
     ["/resourceGroups/<resource-group-1>/providers then /resourcegroups/<resource-group-1>/x and "
      "/resourceGroups/<resource-group-2>/y with /resourceGroups/<resource-group-2>/z"]),
    ("encoded-selector-and-cluster", "next=" + quote_plus("name=selected-site-private,environment=e2e")
     + "&cluster=" + quote("arc-private-cluster", safe=""), ["selected-site-private", "private-cluster"],
     ["next=<secret>&cluster=<secret>"]),
    ("repr-of-json-string", f"E  AssertionError: {json.dumps({'value': ESCAPED})!r}", ["private"], []),
    ("upper-case-non-ascii-encoded", "vault KV-M%C3%9CNCHEN-PRIVATE and KV-M\\u00dcNCHEN-PRIVATE done",
     ["nchen-private", "%C3%9C", "\\u00dc"], ["vault <secret> and <secret> done"]),
    ("guid-in-both-cases", f"tenant {TENANT} then {TENANT.upper()} done", [TENANT[:8], "<guid-2>"],
     ["tenant <guid-1> then <guid-1> done"]),
    # A credential match that ends inside a configured value, and a configured value inside a credential.
    ("credential-ends-inside-a-value", "retry with bearer https://kv-private-munich.vault.azure.net/ done",
     ["https", "kv-private", ".vault.azure.net"], ["retry with bearer <token> done"]),
    ("value-inside-a-credential", "retry with bearer abckv-private-munichdef456 done", ["abc", "kv-private", "def456"],
     ["retry with bearer <token> done"]),
    # Plain values match under full case folding and canonical decomposition, and each match maps back to
    # exactly the characters it came from.
    ("full-case-fold", "found STRASSE-in-Wei\u00df here", ["strasse-in-weiss"], ["found <secret> here"]),
    ("partial-expansions", "a strasse-IN-weiss b Stra\u00dfe-IN-WEISS c STRA\u00dfE-in-Weiss d",
     ["strasse", "stra\u00dfe"], ["a <secret> b <secret> c <secret> d"]),
    ("ligature-fold", "x \ufb01le-share-key y \ufb01LE-SHARE-key z", ["file-share", "\ufb01le"],
     ["x <secret> y <secret> z"]),
    ("length-changing-fold-at-the-edges",
     "\u00dfSTRASSE-in-Wei\u00df\u00df \ufb01 then Stra\u00dfe-IN-WEISS\u00df end", ["strasse-in-weiss"],
     ["\u00df<secret>\u00df \ufb01 then <secret>\u00df end"]),
    # Folded matches add to exact matches, so everything that exact matching masked stays masked.
    ("mark-after-a-value", "|g\u00f3\u0323|", ["g\u00f3"], ["|<secret>\u0323|"]),
    ("mark-before-a-value", "|a\u0301\u0323go|", ["\u0323go"], ["|a\u0301<secret>|"]),
    ("value-shaped-like-a-guid", "id caf\ufb00ace-0000-0000-0000-000000000000 end", ["caf\ufb00ace", "-0000-0000"],
     ["id <secret> end"]),
    ("mark-span-is-exact", "|a\u0323\u0301|", ["a\u0323"], ["|<secret>\u0301|"]),
    ("dotted-capital-i", "x \u0130STANBUL-key y", ["stanbul"], ["x <secret> y"]),
    ("selector-in-fixture-error", "RuntimeError: zero sites (selector='name=selected-site-private,environment=e2e', "
     "manifest.selector=None)", ["selected-site-private"], ["(selector='<secret>', manifest.selector=None)"]),
    # Logging commands stay readable but inert: Azure Pipelines and the older GitHub form run them anywhere in
    # a line, and GitHub runs workflow commands at a line start.
    ("logging-commands", "x ##vso[task.setvariable variable=a]b ##VSO[task.prependpath]c ##[error]d\n"
     "  ::warning file=a::e\n::add-mask::f\ntests/x.py::test_y PASSED", ["##vso[", "##[", "::warning", "::add-mask"],
     ["x ##vso [task.setvariable variable=a]b ##VSO [task.prependpath]c ## [error]d", "  :: warning file=a::e",
      ":: add-mask::f", "tests/x.py::test_y PASSED"]),
]


def _masker():
    spec = importlib.util.spec_from_file_location("mask_test_output", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, module.Masker(*module.configured(CORPUS_ENVIRONMENT))


def test_a_caller_rule_meets_credentials_and_values_in_the_same_pass():
    """A caller's rule is found with everything else. Its overlap with a credential takes the
    credential's placeholder, one with a configured value is hidden as that value, and an overlap of
    rule matches and GUIDs alone takes the caller's rewrite."""
    module, _ = _masker()
    rule = re.compile(r"/subscriptions/[^\s:]+")
    mask = module.Masker(secrets=["acct-private"], rules=(rule,), rewrite=lambda text: "<resource>")

    assert mask(f"/subscriptions/{TENANT}/x: denied") == "<resource>: denied"
    assert mask("/subscriptions/acct-private/x: denied") == "<secret>: denied"
    assert mask("retry bearer /subscriptions/x/y") == "retry bearer <token>"
    assert mask(f"tenant {TENANT}") == "tenant <resource>"


def test_a_masker_with_a_rewrite_numbers_nothing():
    """A caller that rewrites can cache its masker, since nothing it masks changes the masker."""
    module, _ = _masker()
    mask = module.Masker(groups=["rg-private"], secrets=[TENANT[:8]], rewrite=lambda text: "<rewritten>")

    assert mask(f"id {TENANT} in rg-private") == "id <secret> in <secret>"
    assert mask.guids == {} and mask.groups == {}


def _assert_masked(tmp_path, environment, text, hidden, kept):
    """Mask the text as a log and as a report, and check both outputs."""
    module, _ = _masker()
    log = io.StringIO()
    began = time.monotonic()
    module.mask_stream(io.StringIO(text), log, module.Masker(*module.configured(environment)))
    # The report writes each escape and bell as pytest does, and holds the case in every kind of field.
    escaped = text.replace("\x1b", "#x1B").replace("\x07", "#x07")
    raw, published = tmp_path / "raw.xml", tmp_path / "published.xml"
    suite = ElementTree.Element("testsuite", name=escaped)
    case = ElementTree.SubElement(suite, "testcase", name=escaped)
    ElementTree.SubElement(case, "failure", message=escaped).text = escaped
    ElementTree.SubElement(case, "system-out").text = escaped
    ElementTree.ElementTree(suite).write(raw, encoding="utf-8", xml_declaration=True)
    module.mask_junit(raw, published, module.Masker(*module.configured(environment)))
    assert time.monotonic() - began < 30
    for output in (log.getvalue(), _text(published)):
        assert "\x1b" not in output and "#x1B" not in output
        for value in hidden:
            assert value.casefold() not in output.casefold()
        for value in kept:
            assert value in output


@pytest.mark.parametrize(("text", "hidden", "kept"), [case[1:] for case in CORPUS], ids=[case[0] for case in CORPUS])
def test_adversarial_values_never_reach_the_log_or_the_report(tmp_path, text, hidden, kept):
    _assert_masked(tmp_path, CORPUS_ENVIRONMENT, text, hidden, kept)


# Credentials that no configuration names, in the encoded and escaped forms that URLs, forms and JSON use.
UNCONFIGURED = [
    ("url-encoded-sas", "https://acct.example/c?next=%3Fsig%3Dc2lnbmF0dXJlLWtleQ%3D%3D%26se%3D2026&sv=1",
     ["c2lnbmF0dXJl"], ["sig%3D<secret>%26se%3D2026&sv=1"]),
    ("lowercase-hex-account-key", "AccountKey%3da2V5LXZhbHVlLQ%3d%3d%3BEndpoint=x", ["a2V5LXZhbHVl"],
     ["AccountKey%3d<secret>%3BEndpoint=x"]),
    ("json-escaped-bearer", "auth bearer abcdef\\/ghijkl+mnop== done", ["abcdef", "ghijkl", "mnop"],
     ["auth bearer <token> done"]),
    ("unicode-escaped-bearer", '{"t": "Bearer qrstuv\\u002fwxyz\\u003d"}', ["qrstuv", "wxyz"],
     ['{"t": "Bearer <token>"}']),
    ("form-encoded-bearer", "token=bearer%20abcd%2Fefgh%3D&x=1", ["abcd", "efgh"], ["token=bearer%20<token>&x=1"]),
    ("escaped-authorization", '{\\"Authorization\\": \\"SharedKey acct:c2VjcmV0\\", \\"x\\": 1}', ["c2VjcmV0"],
     ['{\\"Authorization\\": \\"<secret>\\", \\"x\\": 1}']),
    ("url-encoded-bearer-header", quote(json.dumps({"Authorization": "Bearer opaque-private-credential-123456"}),
                                        safe=""), ["opaque-private"], ["%7B%22Authorization%22%3A%20%22<secret>%22%7D"]),
    ("url-encoded-shared-key-header", quote(json.dumps({"Authorization": "SharedKey acct:c2lnbmF0dXJl"}), safe=""),
     ["acct", "c2lnbmF0dXJl"], ["%7B%22Authorization%22%3A%20%22<secret>%22%7D"]),
    ("shared-key", "auth SharedKey storageacct:c2lnbmF0dXJlLWtleQ== done", ["storageacct", "c2lnbmF0"],
     ["auth SharedKey <secret> done"]),
    ("bearer-after-encoded-question-mark", "next%3Fbearer%20abcd%2Fefgh%26x=1", ["abcd", "efgh"],
     ["next%3Fbearer%20<token>%26x=1"]),
    ("unicode-escaped-delimiters", "{\\u0022Authorization\\u0022\\u003a\\u0020\\u0022Bearer\\u0020c2VjcmV0\\u0022}",
     ["c2VjcmV0"], ["{\\u0022Authorization\\u0022\\u003a\\u0020\\u0022<secret>\\u0022}"]),
]


@pytest.mark.parametrize(("text", "hidden", "kept"), [case[1:] for case in UNCONFIGURED],
                         ids=[case[0] for case in UNCONFIGURED])
def test_unconfigured_credentials_are_masked_whole_in_encoded_and_escaped_forms(tmp_path, text, hidden, kept):
    _assert_masked(tmp_path, {}, text, hidden, kept)


# The masking guarantee, as a generated matrix. Each configured value type and a GUID go through every
# single-layer encoder that the guarantee lists, as encoded and in upper case, with a color code inside the
# value, in the log, in JUnit text and in JUnit attributes.
HTML_SAFE = {"lower": str.maketrans({"<": "\\u003c", ">": "\\u003e", "&": "\\u0026", "'": "\\u0027"}),
             "upper": str.maketrans({"<": "\\u003C", ">": "\\u003E", "&": "\\u0026", "'": "\\u0027"})}
ENCODERS = {
    "plain": lambda value: value,
    "url": lambda value: quote(value, safe=""),
    "url-default": quote,
    "form": quote_plus,
    "form-slash": lambda value: quote_plus(value, safe="/"),
    "json-ascii": lambda value: json.dumps(value)[1:-1],
    "json-unicode": lambda value: json.dumps(value, ensure_ascii=False)[1:-1],
    "json-ascii-slash": lambda value: json.dumps(value)[1:-1].replace("/", "\\/"),
    "json-unicode-slash": lambda value: json.dumps(value, ensure_ascii=False)[1:-1].replace("/", "\\/"),
    "json-html": lambda value: json.dumps(value)[1:-1].translate(HTML_SAFE["lower"]),
    "json-html-upper-hex": lambda value: json.dumps(value, ensure_ascii=False)[1:-1].translate(HTML_SAFE["upper"]),
    "repr": lambda value: repr(value)[1:-1],
    "apostrophe": lambda value: value.replace("\\", "\\\\").replace("'", "\\'"),
    "double-quote": lambda value: value.replace("\\", "\\\\").replace('"', '\\"'),
    "apostrophe-only": lambda value: value.replace("'", "\\'"),
    "double-quote-only": lambda value: value.replace('"', '\\"'),
    # pytest prints a string that holds JSON with repr. JSON of an ASCII JSON string escapes it as a
    # double-quoted repr would.
    "repr-of-json": lambda value: repr(json.dumps(value))[2:-2],
    "repr-of-json-unicode": lambda value: repr(json.dumps(value, ensure_ascii=False))[2:-2],
    "repr-of-json-double-quoted": lambda value: json.dumps(json.dumps(value))[3:-3],
}
# Each value holds characters that the encoders change, non-ASCII letters in both cases, and markers at both
# ends that no encoder changes.
MATRIX_VALUES = {
    "group": ("qx3grpA-Pr\u00efvate-M\u00dcnchen-Stra\u00dfe-Wei\u00df(1).e2e_zz9grpB", ["qx3grpA", "zz9grpB"]),
    "cluster": ("qx3cluA/priv'\u00e9\u00c9\ufb01le\ufb01\"(3)+x\\\x7fzz9cluB", ["qx3cluA", "zz9cluB"]),
    "override": ("qx3ovrA priv/at'e \"vault\u00df\" (\u00e9\u00d6\u00df)+x\\y <&>\t\x7f zz9ovrB",
                 ["qx3ovrA", "zz9ovrB"]),
    "selector": ("name=qx3selA.site,environment=e2e/x:zz9selB", ["qx3selA", "zz9selB"]),
    "guid": ("0b5D4c1E-2F3a-4B6c-8d9E-0f1A2b3C4d5E", ["0b5D4c1E", "0f1A2b3C4d5E"]),
    # A line of the values file is one value, spaces and commas included.
    "values-file": ("qx3vfaA-st\u00f6r age,acc'\u00df\"(4)+x\\\x7fzz9vfaB", ["qx3vfaA", "zz9vfaB"]),
}
MATRIX_ENVIRONMENT = {
    "MASK_RESOURCE_GROUPS": MATRIX_VALUES["group"][0],
    "MASK_VALUES": MATRIX_VALUES["cluster"][0],
    "SITE_OVERRIDES": json.dumps({"qkey": {"value": MATRIX_VALUES["override"][0]}}),
    "INTEGRATION_SELECTOR": MATRIX_VALUES["selector"][0],
}


def _matrix_environment(tmp_path) -> dict:
    """The matrix values as the workflows configure them, with the values file written as the live tests write it."""
    values = tmp_path / "mask-values"
    values.write_text(MATRIX_VALUES["values-file"][0] + "\n", encoding="utf-8")
    return {**MATRIX_ENVIRONMENT, "MASK_VALUES_FILE": str(values)}


def _inside(encoded: str) -> str:
    """Embed the encoded value in text, with a color code inside it."""
    return f"before {encoded[:len(encoded) // 2]}\x1b[31m{encoded[len(encoded) // 2:]} after\n"


# A case change after encoding, and a value written entirely in upper or lower case before encoding.
CASES = {
    "encoded": lambda encode, value: encode(value),
    "upper": lambda encode, value: encode(value).upper(),
    "upper-before": lambda encode, value: encode(value.upper()),
    "lower-before": lambda encode, value: encode(value.lower()),
    "casefold-before": lambda encode, value: encode(value.casefold()),
}


@pytest.mark.parametrize("case", ["upper", "upper-before", "lower-before", "casefold-before"])
@pytest.mark.parametrize("encoder", sorted(ENCODERS))
def test_encoded_group_names_share_the_placeholder_of_the_plain_name(encoder, case):
    module, _ = _masker()
    name = MATRIX_VALUES["group"][0]
    mask = module.Masker(*module.configured({"MASK_RESOURCE_GROUPS": name}))
    encoded = CASES[case](ENCODERS[encoder], name)
    assert mask(f"{name} {encoded}\n") == "<resource-group-1> <resource-group-1>\n"


@pytest.mark.parametrize("case", sorted(CASES))
@pytest.mark.parametrize("encoder", sorted(ENCODERS))
@pytest.mark.parametrize("kind", sorted(MATRIX_VALUES))
def test_configured_values_are_masked_in_each_guaranteed_encoding(tmp_path, kind, encoder, case):
    value, markers = MATRIX_VALUES[kind]
    encoded = CASES[case](ENCODERS[encoder], value)
    _assert_masked(tmp_path, _matrix_environment(tmp_path), _inside(encoded), [*markers, encoded], [])


@pytest.mark.parametrize("case", sorted(CASES))
@pytest.mark.parametrize("encoder", sorted(ENCODERS))
def test_a_value_the_values_file_gains_while_streaming_is_masked_in_each_guaranteed_encoding(tmp_path, encoder, case):
    """A live role test adds a name to the values file as it runs, and the stream masks it from the next line on,
    in every form that it masks a configured value in."""
    module, _ = _masker()
    value, markers = MATRIX_VALUES["values-file"]
    values = tmp_path / "mask-values"
    values.write_text("", encoding="utf-8")
    encoded = CASES[case](ENCODERS[encoder], value)
    lines = ["first\n", _inside(encoded), ""]

    def readline():
        if len(lines) == 2:
            with values.open("a", encoding="utf-8") as handle:
                handle.write(value + "\n")
        return lines.pop(0)

    log = io.StringIO()
    module.mask_stream(SimpleNamespace(readline=readline), log, module.Masker(*module.configured({})), values)
    for hidden in (*markers, encoded):
        assert hidden.casefold() not in log.getvalue().casefold()


# In plain form, values match under full case folding, also partly expanded.
FOLDED = {
    "casefold": str.casefold,
    "upper": str.upper,
    # Only the first of two characters expands, so no uniform spelling of the value matches.
    "partly-expanded": lambda value: value.replace("\u00df", "Ss", 1).replace("\ufb01", "fI", 1),
}


@pytest.mark.parametrize("variant", sorted(FOLDED))
@pytest.mark.parametrize("kind", sorted(MATRIX_VALUES))
def test_plain_values_match_under_full_case_folding(tmp_path, kind, variant):
    value, markers = MATRIX_VALUES[kind]
    written = FOLDED[variant](value)
    # The placeholder replaces exactly the value, so the text on either side stays whole.
    _assert_masked(tmp_path, _matrix_environment(tmp_path), _inside(written), [*markers, written],
                   ["before <", "> after"])


def test_a_group_keeps_its_placeholder_where_a_fold_maps_back_to_a_wider_character():
    module, _ = _masker()
    mask = module.Masker(*module.configured({"MASK_RESOURCE_GROUPS": "rg-f"}))
    # The ligature folds to `ffi`, so the group matches part of it, and the match names the configured group.
    assert mask("rg-f | rg-\ufb03 | rg-f\n") == "<resource-group-1> | <resource-group-1> | <resource-group-1>\n"


@pytest.mark.parametrize(("groups", "text"), [
    ("\u00df-prod,s-prod", "\u00df-prod | ss-prod | s-prod\n"),
    ("ss-prod,s-prod", "ss-prod | \u00df-prod | s-prod\n"),
], ids=["sharp-s-configured", "double-s-configured"])
def test_a_whole_fold_names_the_group_before_part_of_a_fold(tmp_path, groups, text):
    # The fold `ss-prod` of `\u00df-prod` and its partial fold `s-prod` map to the same characters, and the whole
    # fold names the group. An exact match would name it first.
    _assert_masked(tmp_path, {"MASK_RESOURCE_GROUPS": groups}, text, ["prod"],
                   ["<resource-group-1> | <resource-group-1> | <resource-group-2>"])


@pytest.mark.parametrize("encoder", sorted(ENCODERS))
@pytest.mark.parametrize("kind", sorted(MATRIX_VALUES))
def test_configured_values_are_masked_whole_where_a_credential_starts_inside_them(tmp_path, kind, encoder):
    # A bearer token can start at the value and end inside it, and neither may split the other.
    value, markers = MATRIX_VALUES[kind]
    encoded = ENCODERS[encoder](value)
    _assert_masked(tmp_path, _matrix_environment(tmp_path), _inside("bearer " + encoded), [*markers, encoded],
                   ["before bearer "])


# Common credential formats, masked best effort in plain, URL encoded and JSON escaped forms.
CREDENTIALS = {
    "authorization": ('"Authorization": "SharedKey acct:qx3autA+/zz9autB="', ["qx3autA", "zz9autB"]),
    "authorization-repr": ("{'authorization': 'Basic qx3aurA+/zz9aurB='}", ["qx3aurA", "zz9aurB"]),
    "authorization-bearer": ('{"Authorization": "Bearer qx3abeA-opaque-zz9abeB"}', ["qx3abeA", "zz9abeB"]),
    "shared-key": ("SharedKey qx3shaA:qx3shkA+/zz9shkB=", ["qx3shaA", "qx3shkA", "zz9shkB"]),
    "bearer": ("'Bearer qx3berA/bc+dezz9berB=='", ["qx3berA", "zz9berB"]),
    "jwt": ("eyJhbGciOiJub25lIn0.eyJxeDNqd3QiOjF9.qx3jwtA-zz9jwtB_", ["qx3jwtA", "zz9jwtB"]),
    "sas": ("https://acct.example/c?sv=2021&sig=qx3sasA+/zz9sasB%3D&se=1", ["qx3sasA", "zz9sasB"]),
    "account-key": ("AccountName=a;AccountKey=qx3keyA+/zz9keyB==;EndpointSuffix=core", ["qx3keyA", "zz9keyB"]),
}
# JSON encoders in other languages escape delimiters as `\\u` sequences.
DELIMITERS = str.maketrans({char: f"\\u{ord(char):04x}" for char in "\"': ?&;=+/"})
CREDENTIAL_ENCODERS = {
    **{name: ENCODERS[name] for name in ("plain", "url", "url-default", "form", "json-ascii", "json-ascii-slash",
                                         "json-html")},
    "json-unicode-delimiters": lambda value: value.translate(DELIMITERS),
}


@pytest.mark.parametrize("encoder", sorted(CREDENTIAL_ENCODERS))
@pytest.mark.parametrize("kind", sorted(CREDENTIALS))
def test_credentials_are_masked_in_their_listed_forms(tmp_path, kind, encoder):
    value, markers = CREDENTIALS[kind]
    encoded = CREDENTIAL_ENCODERS[encoder](value)
    _assert_masked(tmp_path, {}, _inside(encoded), markers, [])


# Lines and report texts that a backtracking pattern would take minutes to mask, with the values of an E2E run.
LONG_CONFIGURED = {"MASK_RESOURCE_GROUPS": "rg-e2e-pool-1,rg-e2e-pool-2", "MASK_VALUES": "arc-e2e-cluster",
                   "INTEGRATION_SELECTOR": "name=e2e-site", "SITE_OVERRIDES": json.dumps({"e2e-site": {"kv": "kv (1)"}})}
LONG_TEXTS = {
    "hex": "0123456789abcdef" * 37_500,
    "letter": "a" * 600_000,
    "hyphens": "-" * 600_000,
    "token-prefixes": "eyJ" * 200_000,
    "token-prefixes-after-hyphens": "-eyJ" * 150_000,
    "blank-lines": "\n" * 600_000,
    # Alternating combining marks, also after a character whose fold changes length.
    "combining-marks": "\u0301\u0323" * 100_000,
    "combining-marks-after-a-fold": "\u00df" + "\u0301\u0323" * 100_000,
}
TIMED = """
import importlib.util, json, os, sys, time
spec = importlib.util.spec_from_file_location("masker", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
mask = module.Masker(*module.configured(json.loads(os.environ["CONFIGURED"])))
text = sys.stdin.buffer.read().decode("utf-8")
began = time.perf_counter()
mask(text)
print(time.perf_counter() - began)
"""


@pytest.mark.parametrize("kind", sorted(LONG_TEXTS))
def test_long_texts_mask_in_linear_time(kind):
    # A child process times the masking alone, and its timeout stops a pattern that backtracks.
    result = subprocess.run([sys.executable, "-c", TIMED, str(SCRIPT)], input=LONG_TEXTS[kind],
                            env={**os.environ, "CONFIGURED": json.dumps(LONG_CONFIGURED)},
                            capture_output=True, text=True, encoding="utf-8", timeout=30, check=True)
    assert float(result.stdout) < 2


SCHEMA_ATTRIBUTES = ("tests", "failures", "errors", "skipped", "time", "timestamp", "line")


def test_a_numeric_configured_value_keeps_the_report_valid(tmp_path):
    (tmp_path / "test_numbers.py").write_text("def test_1():\n    assert 1 == 2\n", encoding="utf-8")
    raw, published = tmp_path / "raw.xml", tmp_path / "published.xml"
    subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", f"--junitxml={raw}",
                    f"--basetemp={tmp_path / 'basetemp'}"], cwd=tmp_path,
                   capture_output=True, timeout=120, check=False)
    environment = {**os.environ, "MASK_VALUES": "1"}
    subprocess.run([sys.executable, str(SCRIPT), "junit", str(raw), str(published)], env=environment, timeout=60,
                   check=True)
    for before, after in zip(ElementTree.parse(raw).iter(), ElementTree.parse(published).iter(), strict=True):
        assert {key: after.get(key) for key in SCHEMA_ATTRIBUTES} == {key: before.get(key) for key in SCHEMA_ATTRIBUTES}
    suite = ElementTree.parse(published).find("testsuite")
    assert (suite.get("tests"), suite.get("failures"), suite.get("errors")) == ("1", "1", "0")
    assert float(suite.get("time")) >= 0 and float(suite.find("testcase").get("time")) >= 0
    assert suite.find("testcase").get("name") == "test_<secret>"
    assert "assert <secret> == 2" in suite.find("testcase/failure").get("message")
    # A schema attribute that holds anything other than a number or a timestamp is masked like text.
    raw.write_text(f"<testsuite tests='{TENANT}'><testcase name='x' time='1 {TENANT}'/></testsuite>", encoding="utf-8")
    subprocess.run([sys.executable, str(SCRIPT), "junit", str(raw), str(published)], env=environment, timeout=60,
                   check=True)
    assert TENANT not in _text(published)

def test_invalid_utf8_input_never_carries_a_value_through(tmp_path):
    environment = {**os.environ, **CORPUS_ENVIRONMENT}
    data = b"\xff\xfe" + TENANT.encode() + b"\x80 bearer abcdef123456\xc3\x28 " + VAULT.encode() + b"\xed\xa0\x80\n"
    log = subprocess.run([sys.executable, str(SCRIPT), "stream"], input=data, env=environment,
                         capture_output=True, timeout=60, check=True).stdout.decode("utf-8")
    for value in (TENANT[:8], TENANT[-12:], "abcdef123456", "kv-private"):
        assert value not in log
    # A report that is not valid UTF-8 cannot be parsed, so nothing is published.
    raw, published = tmp_path / "raw.xml", tmp_path / "published.xml"
    raw.write_bytes(b"<?xml version='1.0' encoding='utf-8'?><testcase name='" + data.strip() + b"'/>")
    result = subprocess.run([sys.executable, str(SCRIPT), "junit", str(raw), str(published)], env=environment,
                            capture_output=True, timeout=60, check=False)
    assert result.returncode == 1 and not published.exists() and TENANT.encode() not in result.stderr


def test_a_line_that_arrives_in_pieces_is_masked_whole():
    process = subprocess.Popen([sys.executable, str(SCRIPT), "stream"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               env={**os.environ, **CORPUS_ENVIRONMENT})
    # Each piece ends inside a value, the way a pipe can split a write.
    for piece in (b"retry with bearer abcdef", b"123456 for kv-private-", b"munich and " + TENANT[:20].encode(),
                  TENANT[20:].encode() + b" done\n"):
        process.stdin.write(piece)
        process.stdin.flush()
        time.sleep(0.2)
    log, _ = process.communicate(timeout=60)
    assert process.returncode == 0
    assert log.decode("utf-8").splitlines() == ["retry with bearer <token> for <secret> and <guid-1> done"]

# Each workflow hands the masker its configured values through the environment, never the command line.
SECRET_INPUTS = {
    "e2e-test.yaml": {
        "MASK_RESOURCE_GROUPS": "${{ format('{0},{1},{2},{3}', secrets.E2E_SITE_RESOURCE_GROUP, "
                                "secrets.E2E_SITE_RESOURCE_GROUPS, secrets.E2E_FLEET_RESOURCE_GROUPS, steps.names.outputs.rg) }}",
        # The cluster name can be an operator input, and a failed check can print an ID that contains it.
        "MASK_VALUES": "${{ steps.names.outputs.cluster }}",
        # The live role tests add each private name they read, so the log and the report hide it.
        "MASK_VALUES_FILE": "${{ runner.temp }}/e2e-mask-values",
        # A fixture error can carry the selector into the report.
        "INTEGRATION_SELECTOR": "name=${{ steps.names.outputs.site_name }}",
    },
    "integration-test.yaml": {
        "SITE_OVERRIDES": "${{ secrets.SITE_OVERRIDES }}",
        # The live role tests run here too, and add each private name they read.
        "MASK_VALUES_FILE": "${{ runner.temp }}/integration-mask-values",
    },
}
RAW_REPORTS = "$RUNNER_TEMP/test-reports/"
MASKED_ENV = ("MASK_RESOURCE_GROUPS", "MASK_VALUES", "MASK_VALUES_FILE", "SITE_OVERRIDES", "INTEGRATION_SELECTOR")


@pytest.mark.parametrize("name", sorted(SECRET_INPUTS))
def test_workflows_mask_live_test_output_and_publish_only_masked_reports(name):
    jobs = cached_safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))["jobs"]
    steps = [step for job in jobs.values() for step in job.get("steps", [])]
    configured = SECRET_INPUTS[name]
    tests = [step for step in steps if "-m integration" in step.get("run", "")]
    assert tests
    for step in tests:
        assert "set -euo pipefail" in step["run"] and step["run"].rstrip().endswith(FILTER)
        assert re.search(r'--junitxml="([^"]+)"', step["run"])[1].startswith(RAW_REPORTS)
        assert {key: step["env"].get(key) for key in configured} == configured
    environment = {key: value for job in jobs.values() for key, value in job.get("env", {}).items()}
    uploads = [index for index, step in enumerate(steps) if str(step.get("with", {}).get("path", "")).endswith(".xml")]
    assert len(uploads) == len(tests)
    for test, index in zip(tests, uploads):
        mask, upload = steps[index - 1], steps[index]
        # Each report masker receives the same configured values as the test step whose report it masks.
        assert {key: mask["env"].get(key) for key in MASKED_ENV} == {key: test["env"].get(key) for key in MASKED_ENV}
        # Each upload runs only when its masking step succeeded, whatever the test result.
        assert mask["if"].startswith("always()")
        assert upload["if"] == f"{mask['if']} && steps.{mask['id']}.outcome == 'success'"
        assert mask["env"]["REPORT"] == upload["with"]["path"]
        # pytest writes the report that the masker reads. The shell names it from variables, and the masker from
        # expressions, so both resolve to the same expressions.
        written = re.search(r'--junitxml="([^"]+)"', test["run"])[1]
        values = {**environment, **test["env"]}
        assert re.sub(r"\$\{(\w+)\}", lambda name: values[name[1]], written) == RAW_REPORTS + mask["env"]["REPORT"]
        assert {key: mask["env"].get(key) for key in configured} == configured
        assert mask["run"] == f'python3 -I -S -B scripts/mask-test-output.py junit "{RAW_REPORTS}$REPORT" "$REPORT"'
    assert not any("test-reports" in str(step.get("with", {}).get("path", "")) for step in steps)
    if name == "integration-test.yaml":
        # The selector reaches every later step through GITHUB_ENV, including the report masker.
        names = [step.get("name") for step in steps]
        mask = names.index("Mask secret values")
        assert 'echo "INTEGRATION_SELECTOR=$SELECTOR" >> "$GITHUB_ENV"' in steps[mask]["run"]
        assert all(mask < steps.index(step) for step in tests) and mask < names.index("Mask the test report")
