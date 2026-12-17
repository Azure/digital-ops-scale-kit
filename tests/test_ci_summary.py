"""Exercise the CI summary and the skipped test check against JUnit records."""

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import quoteattr

import pytest

from tests.yaml_documents import cached_safe_load

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def render_summary(tmp_path, monkeypatch):
    workflow = cached_safe_load((ROOT / ".github" / "workflows" / "ci.yaml").read_text(encoding="utf-8"))
    program = next(
        step["run"] for step in workflow["jobs"]["test"]["steps"] if step["name"] == "Test Summary"
    )
    summary = tmp_path / "summary.md"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    def render(document):
        if document is not None:
            (tmp_path / "test-results.xml").write_text(document, encoding="utf-8")
        try:
            exec(compile(program, "ci-test-summary", "exec"), {})
        except SystemExit as error:
            assert error.code == 0
        return summary.read_text(encoding="utf-8")

    return render


@pytest.mark.parametrize("kind", ["failure", "error"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_summary_reports_leaf_failure_and_error_elements(render_summary, kind, wrapped):
    document = (
        f'<testsuite tests="1" failures="{int(kind == "failure")}" errors="{int(kind == "error")}" time="1.5">'
        '<testcase classname="tests.example" name="test_case">'
        f'<{kind} message="expected diagnostic" />'
        "</testcase></testsuite>"
    )
    if wrapped:
        document = "<testsuites>" + document + "</testsuites>"
    summary = render_summary(document)
    assert "### Failed Tests" in summary
    assert "`tests.example::test_case`: expected diagnostic" in summary
    assert f'| 0 | {int(kind == "failure")} | {int(kind == "error")} | 0 | 1 | 1.5s |' in summary


def test_summary_preserves_success_and_skip_counts(render_summary):
    summary = render_summary(
        '<testsuites><testsuite tests="2" failures="0" errors="0" skipped="1" time="2">'
        '<testcase name="passed" /><testcase name="skipped"><skipped /></testcase>'
        "</testsuite></testsuites>",
    )
    assert "| 1 | 0 | 0 | 1 | 2 | 2.0s |" in summary
    assert "Failed Tests" not in summary


def test_summary_reports_missing_results(render_summary):
    assert "No test results found." in render_summary(None)


def _guard():
    spec = importlib.util.spec_from_file_location("check_skipped_tests", ROOT / "scripts" / "check-skipped-tests.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _junit(path, *cases):
    """Write JUnit with (classname, name, outcome) cases, where outcome is ran, skipped or xfail."""
    body = []
    for classname, name, outcome in cases:
        child = {
            "ran": "",
            "skipped": '<skipped type="pytest.skip" message="any reason" />',
            "xfail": '<skipped type="pytest.xfail" message="expected" />',
        }[outcome]
        body.append(f"<testcase classname={quoteattr(classname)} name={quoteattr(name)}>{child}</testcase>")
    path.write_text("<testsuites><testsuite>" + "".join(body) + "</testsuite></testsuites>", encoding="utf-8")
    return path


def _check(tmp_path, linux, windows, allowed=None, monkeypatch=None, capsys=None):
    guard = _guard()
    if allowed is not None:
        guard.ALLOWED = allowed
    code = guard.main([
        "--linux", str(_junit(tmp_path / "linux.xml", *linux)),
        "--windows", str(_junit(tmp_path / "windows-a.xml", *windows[:1])), str(_junit(tmp_path / "windows-b.xml", *windows[1:])),
    ])
    return code, capsys.readouterr().out


@pytest.mark.parametrize(("windows", "passes"), [
    pytest.param([("tests.test_a", "test_native[x]", "ran")], True, id="ran"),
    pytest.param([("tests.test_a", "test_native[x]", "xfail")], True, id="expected-failure-ran"),
    pytest.param([("tests.test_a", "test_native[x]", "skipped")], False, id="skipped-on-both"),
    pytest.param([("tests.test_a", "test_other", "ran")], False, id="not-selected"),
    pytest.param([("tests.test_a.TestNative", "test_native[x]", "ran")], False, id="other-class"),
])
def test_every_linux_skip_must_run_on_windows(tmp_path, capsys, monkeypatch, windows, passes):
    linux = [("tests.test_a", "test_native[x]", "skipped"), ("tests.test_a", "test_common", "ran")]
    code, out = _check(tmp_path, linux, [*windows, ("tests.test_b", "test_unrelated", "ran")], {}, capsys=capsys)
    assert (code == 0) is passes
    assert ("  - tests.test_a::test_native[x]" in out) is not passes


def test_a_linux_expected_failure_is_not_a_skip(tmp_path, capsys):
    code, _ = _check(tmp_path, [("tests.test_a", "test_known", "xfail")], [("tests.test_b", "test_b", "ran")], {},
                     capsys=capsys)
    assert code == 0


def _pytest_junit(root, files):
    """Run pytest on test files and return its JUnit results, as a CI job records them."""
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
    for name, source in files.items():
        (root / "tests" / name).write_text(source, encoding="utf-8")
    results = root / "results.xml"
    subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "-q", "-c", "pytest.ini", "--rootdir", ".", "-p", "no:cacheprovider",
         f"--junitxml={results}", f"--basetemp={root / 'basetemp'}"],
        cwd=root, capture_output=True, text=True, timeout=120,
    )
    return results


SKIPPED_TEST = "import pytest\n\n@pytest.mark.skip(reason='Linux')\ndef test_native():\n    pass\n"


@pytest.mark.parametrize(("windows", "passes"), [
    pytest.param("def test_native():\n    pass\n", True, id="ran"),
    pytest.param("import pytest\n\n@pytest.mark.xfail(reason='known')\ndef test_native():\n    assert False\n",
                 True, id="expected-failure-ran"),
    pytest.param("import pytest\n\n@pytest.mark.xfail(run=False, reason='never')\ndef test_native():\n    pass\n",
                 False, id="expected-failure-never-ran"),
])
def test_only_a_windows_test_that_executed_covers_a_linux_skip(tmp_path, capsys, windows, passes):
    guard = _guard()
    guard.ALLOWED = {}
    linux = _pytest_junit(tmp_path / "linux", {"test_native.py": SKIPPED_TEST})
    windows = _pytest_junit(tmp_path / "windows", {"test_native.py": windows})
    assert guard.main(["--linux", str(linux), "--windows", str(windows)]) == (0 if passes else 1)
    assert ("  - tests.test_native::test_native" in capsys.readouterr().out) is not passes


def test_a_module_skipped_at_collection_fails_even_when_windows_runs_its_tests(tmp_path, capsys):
    guard = _guard()
    guard.ALLOWED = {}
    tests = "def test_one():\n    pass\n\ndef test_two():\n    pass\n"
    skipped = "import pytest\npytest.skip('Linux', allow_module_level=True)\n\n" + tests
    linux = _pytest_junit(tmp_path / "linux", {"test_module.py": skipped, "test_other.py": SKIPPED_TEST})
    windows = _pytest_junit(tmp_path / "windows", {"test_module.py": tests, "test_other.py": "def test_native():\n    pass\n"})
    assert guard.main(["--linux", str(linux), "--windows", str(windows)]) == 1
    out = capsys.readouterr().out
    assert "skipped each module below at collection" in out and "  - tests.test_module" in out
    assert "tests.test_other" not in out
    guard.ALLOWED = {"tests.test_module": "Reason."}
    assert guard.main(["--linux", str(linux), "--windows", str(windows)]) == 0


def test_an_allowed_test_passes_until_its_reason_no_longer_holds(tmp_path, capsys):
    test = ("tests.test_a", "test_needs_root", "skipped")
    allowed = {"tests.test_a::test_needs_root": "Needs root."}
    code, out = _check(tmp_path, [test], [("tests.test_b", "test_b", "ran")], allowed, capsys=capsys)
    assert code == 0 and "tests.test_a::test_needs_root: Needs root." in out
    # Linux runs it now, or Windows does, so the entry must go.
    for linux, windows in (
        ([("tests.test_a", "test_needs_root", "ran")], [("tests.test_b", "test_b", "ran")]),
        ([test], [("tests.test_a", "test_needs_root", "ran")]),
    ):
        code, out = _check(tmp_path, linux, windows, allowed, capsys=capsys)
        assert code == 1 and "Remove each entry below from ALLOWED" in out
        assert "  - tests.test_a::test_needs_root" in out


def _imperative_xfails(source: str) -> list[int]:
    """Lines that refer to the imperative `pytest.xfail`, by any module name or import.

    Attribute access on the pytest module, through `import pytest` or an alias,
    and an import of `xfail` from pytest are refused, so no assignment can carry
    it under another name. `pytest.mark.xfail` is a marker and stays allowed.
    """
    tree = ast.parse(source)
    modules = {"pytest"} | {
        alias.asname or alias.name
        for node in ast.walk(tree) if isinstance(node, ast.Import)
        for alias in node.names if alias.name == "pytest"
    }
    return sorted(
        node.lineno for node in ast.walk(tree)
        if (isinstance(node, ast.Attribute) and node.attr == "xfail"
            and isinstance(node.value, ast.Name) and node.value.id in modules)
        or (isinstance(node, ast.ImportFrom) and node.module == "pytest"
            and any(alias.name == "xfail" for alias in node.names))
    )


@pytest.mark.parametrize(("source", "lines"), [
    ("import pytest\n\ndef test_linux():\n    pytest.xfail('Linux')\n", [4]),
    ("import pytest as pt\n\ndef test_linux():\n    pt.xfail('Linux')\n", [4]),
    ("from pytest import xfail as known\n\ndef test_linux():\n    known('Linux')\n", [1]),
    ("import pytest\n\nknown = pytest.xfail\n\ndef test_linux():\n    known('Linux')\n", [3]),
], ids=["module", "module-alias", "imported-name", "assignment-alias"])
def test_imperative_xfail_is_found_in_every_spelling(source, lines):
    assert _imperative_xfails(source) == lines


def test_no_test_refers_to_imperative_xfail():
    # JUnit records such a test as skipped by pytest.xfail without [NOTRUN], which the skipped
    # test check counts as run, so a Linux skip written that way would escape it. The
    # @pytest.mark.xfail marker records run=False as [NOTRUN] and stays allowed.
    references = [
        f"{path.relative_to(ROOT).as_posix()}:{line}"
        for path in sorted((ROOT / "tests").rglob("*.py"))
        for line in _imperative_xfails(path.read_text(encoding="utf-8"))
    ]
    assert references == []
    for marker in (
        "import pytest\n\n@pytest.mark.xfail(reason='known')\ndef test_native():\n    pass\n",
        "from pytest import mark\n\n@mark.xfail(run=False, reason='never')\ndef test_native():\n    pass\n",
    ):
        assert _imperative_xfails(marker) == []


def test_every_allowed_test_names_its_reason():
    assert all(isinstance(reason, str) and reason.endswith(".") for reason in _guard().ALLOWED.values())


@pytest.mark.parametrize("document", ["", "<testsuites />", "<testsuites"], ids=["empty", "no-tests", "malformed"])
def test_missing_or_unreadable_results_fail_closed(tmp_path, capsys, document):
    guard = _guard()
    linux = tmp_path / "linux.xml"
    linux.write_text(document, encoding="utf-8")
    windows = _junit(tmp_path / "windows.xml", ("tests.test_a", "test_a", "ran"))
    assert guard.main(["--linux", str(linux), "--windows", str(windows)]) == 1
    assert capsys.readouterr().out.startswith("::error::")


def test_a_test_name_never_starts_a_workflow_command(tmp_path, capsys):
    for classname in ("", "tests.test_a"):
        code, out = _check(tmp_path, [(classname, "::set-output name=x::y", "skipped")],
                           [("tests.test_b", "test_b", "ran")], {}, capsys=capsys)
        assert code == 1
        commands = [line for line in out.splitlines() if line.startswith("::")]
        assert commands and all(line.startswith("::error::") and "set-output" not in line for line in commands)


def test_ci_compares_the_linux_skips_with_every_windows_test_step():
    jobs = cached_safe_load((ROOT / ".github" / "workflows" / "ci.yaml").read_text(encoding="utf-8"))["jobs"]
    windows = jobs["windows-bootstrap"]["steps"]
    runs = [step for step in windows if "-m pytest" in step.get("run", "")]
    assert len(runs) >= 3
    for step in runs:
        assert '--junitxml="$env:RUNNER_TEMP\\windows-test-results\\' in step["run"], step["name"]
    upload = next(step for step in windows if step.get("name") == "Upload test results")
    assert upload["with"]["path"] == "${{ runner.temp }}/windows-test-results/"
    assert upload["with"]["name"] == "windows-test-results"
    linux = next(step for step in jobs["test"]["steps"] if step.get("name") == "Upload test results")
    assert linux["with"] | {} == {
        "name": "linux-test-results", "path": "test-results.xml", "if-no-files-found": "error", "retention-days": 7,
    }
    assert "--junitxml=test-results.xml" in next(
        step["run"] for step in jobs["test"]["steps"] if step.get("name") == "Run unit tests"
    )
    check = jobs["skipped-tests"]
    assert check["needs"] == ["test", "windows-bootstrap"]
    assert check["if"] == jobs["windows-bootstrap"]["if"]
    assert check["permissions"] == {"contents": "read"}
    script = check["steps"][-1]["run"]
    assert "scripts/check-skipped-tests.py" in script
    assert '--linux "$RUNNER_TEMP/linux-test-results/test-results.xml"' in script
    assert '--windows "${windows[@]}"' in script
    assert "skipped-tests" in jobs["overview"]["needs"]
