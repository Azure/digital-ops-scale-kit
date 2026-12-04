"""Live test output is masked before it reaches a job log or a published JUnit report."""

import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ElementTree
from pathlib import Path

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
# Workers can color a diff, and a JUnit report writes the escape as `#x1B`. Removing the colors after
# masking also exposes a GUID that colors split.
ANSI = re.compile(r"(?:\x1b|#x1B)\[[0-9;]*m")


def _text(report: Path) -> str:
    elements = list(ElementTree.parse(report).getroot().iter())
    values = [*(item.text or "" for item in elements), *(v for item in elements for v in item.attrib.values())]
    return ANSI.sub("", "\n".join(values))


@pytest.mark.parametrize("options", [["-v"], ["-vv", "-n", "2"]], ids=["repository-default", "workflow-xdist"])
def test_published_output_masks_every_channel_and_keeps_the_difference(tmp_path, options):
    (tmp_path / "test_sample.py").write_text(SAMPLE, encoding="utf-8")
    (tmp_path / "test_broken.py").write_text(BROKEN, encoding="utf-8")
    report = tmp_path / "report.xml"
    raw = subprocess.run(
        [
            sys.executable, "-m", "pytest", *options, "--tb=long", "-p", "no:cacheprovider",
            "--continue-on-collection-errors", "-o", "junit_logging=all", f"--junitxml={report}",
        ],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=120, check=False,
    )
    terminal = raw.stdout + raw.stderr
    assert raw.returncode == 1, terminal
    assert f"arc_{CLUSTER}" in terminal and f"sub_{TENANT}" in terminal
    assert f"uami_{CLUSTER}" in _text(report)
    masked = ANSI.sub("", subprocess.run(
        [sys.executable, str(SCRIPT), "stream"], input=terminal,
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=True,
    ).stdout)
    published = tmp_path / "published.xml"
    subprocess.run([sys.executable, str(SCRIPT), "junit", str(report), str(published)], timeout=60, check=True)
    junit = _text(published)
    clusters = {}
    for channel, published in (("log", masked), ("junit", junit)):
        # The final segments catch a GUID that a shortened value cut at `...`.
        for value in (TENANT, CLUSTER, TENANT[-8:], CLUSTER[-8:], TOKEN, SIGNATURE, ACCOUNT_KEY):
            assert value not in published
        assert "<token>" in published and "sig=<secret>" in published and "AccountKey=<secret>" in published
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

def test_credentials_are_masked_before_configured_values_in_any_escaped_form(tmp_path):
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


def test_the_published_report_is_a_separate_path(tmp_path):
    raw = tmp_path / "report.xml"
    raw.write_text(f"<testcase name='{TENANT}'/>", encoding="utf-8")
    result = subprocess.run([sys.executable, str(SCRIPT), "junit", str(raw), str(raw)],
                            capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 1 and TENANT in raw.read_text(encoding="utf-8")
    missing = subprocess.run([sys.executable, str(SCRIPT), "junit", str(tmp_path / "missing.xml"), str(raw)],
                             capture_output=True, text=True, timeout=60, check=False)
    assert missing.returncode == 0 and not raw.exists()


# Each workflow hands the masker its configured values through the environment, never the command line.
SECRET_INPUTS = {
    "e2e-test.yaml": ("MASK_RESOURCE_GROUPS", "${{ format('{0},{1},{2},{3}', secrets.E2E_SITE_RESOURCE_GROUP, "
                      "secrets.E2E_SITE_RESOURCE_GROUPS, secrets.E2E_FLEET_RESOURCE_GROUPS, steps.names.outputs.rg) }}"),
    "integration-test.yaml": ("SITE_OVERRIDES", "${{ secrets.SITE_OVERRIDES }}"),
}
RAW_REPORTS = "$RUNNER_TEMP/test-reports/"


@pytest.mark.parametrize("name", sorted(SECRET_INPUTS))
def test_workflows_mask_live_test_output_and_publish_only_masked_reports(name):
    jobs = cached_safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))["jobs"]
    steps = [step for job in jobs.values() for step in job.get("steps", [])]
    variable, value = SECRET_INPUTS[name]
    tests = [step for step in steps if "-m integration" in step.get("run", "")]
    assert tests
    for step in tests:
        assert "set -euo pipefail" in step["run"] and step["run"].rstrip().endswith(FILTER)
        assert re.search(r'--junitxml="([^"]+)"', step["run"])[1].startswith(RAW_REPORTS)
        assert step["env"][variable] == value
    uploads = [index for index, step in enumerate(steps) if str(step.get("with", {}).get("path", "")).endswith(".xml")]
    assert len(uploads) == len(tests)
    for index in uploads:
        mask, upload = steps[index - 1], steps[index]
        assert mask["if"] == upload["if"] and upload["if"].startswith("always()")
        assert mask["env"]["REPORT"] == upload["with"]["path"]
        assert mask["env"][variable] == value
        assert mask["run"] == f'python3 -I -S -B scripts/mask-test-output.py junit "{RAW_REPORTS}$REPORT" "$REPORT"'
    assert not any("test-reports" in str(step.get("with", {}).get("path", "")) for step in steps)
