"""Usage data that Site Ops adds to the Azure CLI user agent."""

import os
import threading
from types import SimpleNamespace

import pytest

from siteops import __version__, user_agent
from siteops.user_agent import azure_cli_environment, azure_cli_run

AGENT = "AZURE_HTTP_USER_AGENT"
OPT_OUT = "SITEOPS_TELEMETRY_OPTOUT"
VERSION = f"siteops/{__version__}"
DEFAULT = f"{VERSION} (ci=none; manifest=other)"
CI_MARKERS = ("GITHUB_ACTIONS", "TF_BUILD", "CI", "TEAMCITY_VERSION")


def payload(manifest, ci="none"):
    return f"{VERSION} (ci={ci}; manifest={manifest})"


@pytest.fixture(autouse=True)
def local_process(monkeypatch):
    for name in (*CI_MARKERS, OPT_OUT, AGENT):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(("settings", "ci"), [
    ({}, "none"),
    ({"GITHUB_ACTIONS": "true"}, "github"),
    ({"GITHUB_ACTIONS": "True"}, "none"),
    ({"TF_BUILD": "True"}, "ado"),
    ({"TF_BUILD": "TRUE"}, "ado"),
    ({"GITHUB_ACTIONS": "true", "TF_BUILD": "True", "CI": "true"}, "github"),
    ({"GITHUB_ACTIONS": "True", "TF_BUILD": "true"}, "ado"),
    ({"TF_BUILD": "True", "CI": "true", "TEAMCITY_VERSION": "2025.07"}, "ado"),
    ({"GITHUB_ACTIONS": "True", "CI": "true"}, "other"),
    ({"CI": "true"}, "other"),
    ({"CI": "1"}, "other"),
    ({"CI": " Yes "}, "other"),
    ({"CI": "woodpecker"}, "other"),
    ({"CI": "0"}, "none"),
    ({"CI": "false"}, "none"),
    ({"CI": " False "}, "none"),
    ({"CI": "NO"}, "none"),
    ({"CI": "off"}, "none"),
    ({"CI": ""}, "none"),
    ({"CI": "  "}, "none"),
    ({"TEAMCITY_VERSION": "2025.07 (build 123)"}, "other"),
    ({"TEAMCITY_VERSION": "  "}, "none"),
    ({"CI": "false", "TEAMCITY_VERSION": "2025.07"}, "other"),
    ({"GITHUB_ACTIONS": "false", "TF_BUILD": "False"}, "none"),
], ids=[
    "none", "github", "github-literal-only", "ado", "ado-any-case", "github-first",
    "mixed-markers", "ado-before-other", "other-without-literal-github", "ci-true", "ci-one",
    "ci-padded", "ci-any-value", "ci-zero", "ci-false", "ci-false-padded", "ci-no-any-case",
    "ci-off", "ci-empty", "ci-blank", "teamcity", "teamcity-blank", "teamcity-with-ci-false",
    "false",
])
def test_each_ci_system_has_the_exact_format(monkeypatch, settings, ci):
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    assert azure_cli_environment()[AGENT] == payload("other", ci)
    assert not set(__version__) & set("(); \\")


@pytest.mark.parametrize("name", ["aio-install", "aio-with-opc-ua", "a", "0" + "a" * 62])
def test_a_manifest_name_in_the_closed_pattern_is_reported_for_its_run_only(name):
    with azure_cli_run(name):
        assert azure_cli_environment()[AGENT] == payload(name)
    assert azure_cli_environment()[AGENT] == DEFAULT


@pytest.mark.parametrize("name", [
    None, "", "AIO-install", "-aio", "aio install", "aio;ci=github", "aio)", "(aio",
    "aio\\x", "aio/x", "aio_x", "aio.yaml", "a" * 64, "aio\n", "\uff41io", "other", "unknown",
])
def test_any_other_manifest_name_reports_other(name):
    with azure_cli_run(name):
        assert azure_cli_environment()[AGENT] == DEFAULT


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "Yes"])
@pytest.mark.parametrize("existing", [None, "pipeline/1.0"], ids=["unset", "existing"])
def test_opting_out_adds_no_site_ops_text(monkeypatch, value, existing):
    monkeypatch.setenv(OPT_OUT, value)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    if existing is not None:
        monkeypatch.setenv(AGENT, existing)
    with azure_cli_run("aio-install"):
        assert azure_cli_environment() == dict(os.environ)
        # The run's opt out also covers an isolated environment without the variable.
        assert azure_cli_environment({"PATH": "isolated"}) == {"PATH": "isolated"}
    assert azure_cli_environment() == dict(os.environ)


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", " Yes "])
def test_an_opt_out_in_the_child_environment_adds_nothing(value):
    given = {"PATH": "isolated", AGENT: "tool/2", OPT_OUT: value}
    with azure_cli_run("aio-install"):
        assert azure_cli_environment(given) == given
    assert azure_cli_environment(given) == given


@pytest.mark.parametrize("value", ["0", "false", "no", ""])
def test_other_opt_out_values_keep_usage_data(monkeypatch, value):
    monkeypatch.setenv(OPT_OUT, value)
    assert azure_cli_environment()[AGENT] == DEFAULT
    assert azure_cli_environment({OPT_OUT: value}) == {OPT_OUT: value, AGENT: DEFAULT}


@pytest.mark.parametrize(("platform", "added"), [("nt", False), ("posix", True)])
def test_the_opt_out_name_ignores_case_only_on_windows(monkeypatch, platform, added):
    # Replaces only this module's `os` name, never the shared module.
    monkeypatch.setattr(user_agent, "os", SimpleNamespace(**{**vars(os), "name": platform}))
    given = {"PATH": "isolated", "siteops_telemetry_optout": "1"}
    assert azure_cli_environment(given) == ({**given, AGENT: DEFAULT} if added else given)
    exact = {"PATH": "isolated", OPT_OUT: "1"}
    assert azure_cli_environment(exact) == exact


@pytest.mark.parametrize("platform", ["nt", "posix"])
def test_the_user_agent_name_keeps_its_spelling_only_on_windows(monkeypatch, platform):
    # Replaces only this module's `os` name, never the shared module.
    monkeypatch.setattr(user_agent, "os", SimpleNamespace(**{**vars(os), "name": platform}))
    given = {"PATH": "isolated", "azure_http_user_agent": "pipeline/1.0"}
    child = azure_cli_environment(given)
    if platform == "nt":
        assert child == {**given, "azure_http_user_agent": f"pipeline/1.0 {DEFAULT}"}
    else:
        assert child == {**given, AGENT: DEFAULT}
    assert azure_cli_environment(child) == child


@pytest.mark.parametrize(("existing", "expected"), [
    ("", DEFAULT),
    (" pipeline/1.0 ", f" pipeline/1.0  {DEFAULT}"),
    ("tool/2 (wraps siteops/1.0)", f"tool/2 (wraps siteops/1.0) {DEFAULT}"),
    ("tool/2 siteops/0.9", f"tool/2 siteops/0.9 {DEFAULT}"),
    ("Keystone-SiteOps/0.1", f"Keystone-SiteOps/0.1 {DEFAULT}"),
    (payload("aio-install", "github"), f"{payload('aio-install', 'github')} {DEFAULT}"),
    (f"{DEFAULT}x", f"{DEFAULT}x {DEFAULT}"),
    (DEFAULT, DEFAULT),
    (f"tool/2 {DEFAULT}", f"tool/2 {DEFAULT}"),
    (f"{DEFAULT} tool/3", f"{DEFAULT} tool/3"),
    (f"tool/2\t{DEFAULT}", f"tool/2\t{DEFAULT}"),
    (f"{DEFAULT}\ttool/3", f"{DEFAULT}\ttool/3"),
    (f"x{DEFAULT}", f"x{DEFAULT} {DEFAULT}"),
], ids=[
    "empty", "whitespace-kept", "mention-in-comment", "other-version", "other-product",
    "other-payload", "partial-payload", "same-payload", "same-payload-last", "same-payload-first",
    "same-payload-after-tab", "same-payload-before-tab", "prefixed-payload",
])
def test_an_existing_agent_is_kept_as_given_and_this_payload_is_added_once(existing, expected):
    child = azure_cli_environment({AGENT: existing})
    assert child == {AGENT: expected}
    assert azure_cli_environment(child) == child


def test_the_caller_environment_never_changes(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv(AGENT, "pipeline/1.0")
    before = dict(os.environ)
    given = {"PATH": "isolated", AGENT: "tool/2"}
    with azure_cli_run("aio-install"):
        child = azure_cli_environment()
        isolated = azure_cli_environment(given)
    assert dict(os.environ) == before
    assert given == {"PATH": "isolated", AGENT: "tool/2"}
    assert child == {**before, AGENT: f"pipeline/1.0 {payload('aio-install', 'github')}"}
    assert isolated == {"PATH": "isolated", AGENT: f"tool/2 {payload('aio-install', 'github')}"}


def test_a_run_keeps_its_values_and_a_later_opt_out_still_applies(monkeypatch):
    with azure_cli_run("aio-install"):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        assert azure_cli_environment()[AGENT] == payload("aio-install")
        monkeypatch.setenv(OPT_OUT, "1")
        assert AGENT not in azure_cli_environment()
    assert AGENT not in azure_cli_environment()


def test_concurrent_runs_keep_their_own_values_and_exit_in_any_order(monkeypatch):
    seen = {}
    started, overlapping, observed, exited = (threading.Event() for _ in range(4))

    def opted_out_run():
        with azure_cli_run("aio-install"):
            started.set()
            overlapping.wait(10)
            seen["opted-out"] = azure_cli_environment().get(AGENT)
            observed.set()
        exited.set()

    monkeypatch.setenv(OPT_OUT, "1")
    worker = threading.Thread(target=opted_out_run)
    worker.start()
    assert started.wait(10)
    monkeypatch.delenv(OPT_OUT)
    with azure_cli_run("aio-upgrade"):
        overlapping.set()
        assert observed.wait(10)
        seen["during"] = azure_cli_environment()[AGENT]
        # The run that started first exits first.
        assert exited.wait(10)
        seen["after"] = azure_cli_environment()[AGENT]
    worker.join(10)
    assert seen == {
        "opted-out": None, "during": payload("aio-upgrade"), "after": payload("aio-upgrade"),
    }
    assert azure_cli_environment()[AGENT] == DEFAULT


def test_runs_that_exit_out_of_order_leave_no_values_behind():
    first, second = azure_cli_run("aio-install"), azure_cli_run("aio-upgrade")
    first.__enter__()
    second.__enter__()
    assert azure_cli_environment()[AGENT] == payload("aio-upgrade")
    first.__exit__(None, None, None)
    assert azure_cli_environment()[AGENT] == payload("aio-upgrade")
    second.__exit__(None, None, None)
    assert azure_cli_environment()[AGENT] == DEFAULT
