# Contributing

This project welcomes contributions and suggestions.

## Development setup

Use Python 3.10 or newer. Clone the repository and create a virtual environment:

```bash
git clone https://github.com/Azure/digital-ops-scale-kit.git
cd digital-ops-scale-kit
python -m venv .venv
```

Activate it with `source .venv/bin/activate` on Linux or
`.\.venv\Scripts\Activate.ps1` in PowerShell, then install the development
dependencies:

```bash
python -m pip install -e ".[dev]"
```

Run the local validation used for ordinary changes:

```bash
pytest -m "not integration" -n auto
ruff check .
```

`-n auto` runs the tests in one worker process per CPU, as CI does. Leave it
out to run them in a single process, for example under a debugger.

The editable install is a contributor workflow. Operators installing an
identified build should use the [Site Ops installation guide](docs/install-siteops.md).

## Choose the right layer

Site Ops is the generic orchestration engine under `siteops/`. Azure IoT
Operations behavior belongs under `workspaces/iot-operations/`.

- Put reusable workspace loading, targeting, preparation, execution, and
  result behavior in the engine.
- Put AIO release policy, templates, manifests, parameters, Sites, and samples
  in the IoT Operations workspace.
- Keep GitHub Actions and Azure Pipelines behavior aligned when a feature is
  shared by both delivery surfaces.

See the [repository and workspace guide](docs/repository-guide.md) for the
architecture and directory responsibilities.

## Code and tests

- Add type hints to functions and docstrings to public methods.
- Follow the patterns already used in the surrounding code.
- Add focused tests for changed behavior.
- Use fixtures from `conftest.py` for workspace setup.
- Inject command runners in planning and executor tests. Guard
  `subprocess.Popen` when a real process would cross the test boundary.
- Keep live Azure tests opt-in. See [end-to-end testing](docs/e2e-testing.md)
  before running an integration scenario.
- Run each test that skips on Linux in a Windows test step of
  `.github/workflows/ci.yaml`. The Skipped Tests job compares the JUnit
  results of the Linux and Windows jobs and fails for a test that Linux skips
  and Windows does not run. A test that no CI job can run belongs in
  `ALLOWED` in `scripts/check-skipped-tests.py`, with the reason. Mark an
  expected failure with `@pytest.mark.xfail` rather than `pytest.xfail()`,
  which the check would count as run. A test in `tests/test_ci_summary.py`
  refuses any `xfail` attribute of the pytest module, under any import name,
  and any import of `xfail` from pytest.

Packaging tests require the development dependencies because they build a
wheel with package index access disabled.

Native installation tests use uv in isolated temporary directories. On
Windows, select a short owned `pytest --basetemp` path so generated executable
paths remain within the platform limit. Offline build qualification can use
`SITEOPS_TEST_BACKEND_WHEELHOUSE` with the pip wheel pinned in
`scripts/siteops-build-requirements.txt`.

Loopback HTTPS tests generate temporary certificates and private keys with
OpenSSL, then remove them after use. Linux needs `openssl` on PATH. Windows
uses the OpenSSL included with Git for Windows. Do not commit private keys
as test fixtures or disable certificate verification to avoid this dependency.

The bootstrap harness under `tests/fixtures/` uses controlled tools and
no cloud credentials. `Dockerfile.bootstrap-ubuntu` pins the Ubuntu Noble
base from `ubuntu.azurecr.io/ubuntu` and installs only Python and venv for
testing. Keep both the Ubuntu 24.04 target and the immutable image digest
when updating this fixture. Run the harness without network access as an
unprivileged user, with a read-only root and the platform script, harness
and shared installer source mounted read only. Passing doubles does not qualify a signed
published asset or a fresh Windows installation.

The engine ZIP carries its shared installer helper as `siteops-install.py`,
copied from `scripts/siteops_distribution.py` in the frozen source.
Platform scripts verify the ZIP's provenance before extracting that helper
to fresh protected storage and executing it. Keep helper extraction separate
from authority selection and never execute a retained helper before checking
its bytes against the authenticated archive.

Native uv tests accept `SITEOPS_TEST_UV` as the path to the qualified
uv 0.12.20 executable. Acquire the native tool through an approved channel.
The tests use local fixture wheels and isolated tool, runtime and cache
directories rather than changing the user's installation.
Platform bootstrap tests also require `SITEOPS_TEST_UV_ARCHIVE` for the
matching platform. They also need two managed CPython runtimes: the one the
bootstraps pin, and the one the v1.0.0b7 bootstrap installed, which existing
installations keep. Windows uses `SITEOPS_TEST_UV_PYTHON_DIR` for an
admitted managed Python directory holding both. Linux uses
`SITEOPS_TEST_UV_PYTHON_ARCHIVE` and `SITEOPS_TEST_UV_PREVIOUS_PYTHON_ARCHIVE`,
with OpenSSL to serve those runtimes from a local HTTPS mirror.
`tests/fixtures/prepare-native-uv.sh` downloads the Linux archives, and the
Windows CI job installs both runtimes with the pinned uv. CI requires these
fixtures rather than silently skipping the native installation cases.

Installed engine command coverage builds the real wheel, installs it into an
isolated environment and invokes its commands from an unrelated directory.
For a fully offline run, set `SITEOPS_TEST_RUNTIME_WHEELHOUSE` to a directory
containing the compatible wheels pinned in `scripts/siteops-runtime-requirements.txt`.
Without that setting, dependency provisioning downloads those locked wheels
through the configured package feed before isolated command execution.
The command environment excludes ambient credentials and uses closed local
tool doubles. These tests cover installation and command contracts rather
than cryptographic trust in the unsigned fixture or live provider behavior.

## Files copied from other repositories

Keep a file from another repository as a recorded copy, so packages carry it
and its content stays fixed. `upstream-files.yaml` records each copy: the
source repository, the full commit and path, the SHA-256 of the upstream file
and of the copy, the SPDX license and copyright line, and the local changes,
such as container images pinned by digest.

To add or refresh a copy, edit its entry and run:

```bash
python scripts/refresh-upstream-file.py <path>
```

The script fetches the file at the recorded commit, checks its SHA-256,
applies the recorded changes, writes the copy with a header that names its
source, commit and license, and records the copy's SHA-256. An image change
whose target has a tag and no digest is pinned to the digest that the registry
serves for that tag. `--commit <sha>` updates the copy to another upstream
commit and prints the upstream diff for review. `--check` reports drift
without writing.

A copy that needs changes beyond its images, such as renamed objects, describes
them in `modifications.edits`. The script then keeps the file as you edited it,
updates only its header and pinned images, and records its SHA-256. After
`--commit`, apply the printed upstream diff to the file yourself.

`tests/test_upstream_files.py` checks every entry offline, and requires an
entry for every file under `workspaces/` whose header says it was copied or
adapted from another repository. Every image in a copy needs a digest or a
version tag, so a `latest` tag needs a digest. A copy under a license or
copyright other than this repository's `LICENSE` also needs its notice in
`ThirdPartyNotices.txt`.

## Documentation

Update the nearest operator guide when a command, field, output, prerequisite,
or side effect changes. Examples should state what must be edited before they
run and distinguish:

- validation without compilation
- executable planning without Azure or Kubernetes mutation
- deployment that creates or updates provider resources
- readiness or functional verification after deployment

Keep workspace trust, permissions, cost, private output, and cleanup
boundaries visible where they affect an operator decision.

## Pull requests

Before opening a pull request:

1. Run the smallest focused tests for the change.
2. Run `pytest -m "not integration" -n auto` and `ruff check .` when the
   change affects the engine or shared workspace behavior.
3. Update documentation and samples that exercise the changed contract.
4. Describe any live validation separately from local or hosted test results.

The pull request description starts from
[the template](.github/pull_request_template.md): a summary, the changes,
compatibility, testing and optional review notes.

## Versioning

The repository has independent version streams:

| Stream | Tags | Covers |
|---|---|---|
| Scale Kit content | `v*` | Workspace content, delivery workflows, and documentation |
| Site Ops engine | `siteops/v*` | The `siteops` Python package and CLI |

Content release declarations select an exact published Site Ops version or
request an identified engine build during preview. A content release can move
without an engine release, and an engine fix can move without a content
release. The Scale Kit version cannot be more stable than the Site Ops version
it requires.

Use conventional commit scopes that identify the changed layer:

- `feat(workspace):` for new content
- `feat(siteops):` for engine features
- `fix(siteops):` for engine fixes
- `docs:` for documentation

Follow [Prepare and publish a release](docs/releasing.md) for version updates,
candidate review, and publication. Use
[Install Site Ops from a release](docs/install-siteops.md) to verify the
installation path that operators use.

## Build local distribution artifacts

For complete workspace content ZIPs, use the
[workspace package producer](docs/workspace-packages.md). The instructions
below build the separate Site Ops engine installation bundle.

Use a clean checkout and an isolated Python 3.11 or newer build environment.
Install `scripts/siteops-build-requirements.txt` with pip's
`--require-hashes` and `--only-binary=:all:` options through your approved
package feed.

```text
python scripts/build-siteops-bundle.py
  --repository <owner/repository>
  --source-ref <full Git ref>
  --expected-source-sha <full source commit>
  --build-number <positive integer>
  --build-attempt <positive integer>
  --output <absolute output directory>/siteops-install.zip
  --download-dependencies
```

Join the lines for your shell. `--download-dependencies` permits downloads
of runtime wheels pinned by hash from the configured feed. Use
`--wheelhouse <directory>` instead when you already have the complete locked
wheel set. Exactly one of these options is required.

The output directory receives `siteops-install.zip` and the standalone Site
Ops wheel. Both contain identical application wheel bytes, and existing
artifacts are not overwritten. `--version-mode build` is the default and adds
the build identity suffix. `--version-mode source` retains the source package
version for an independently versioned engine release.

Local generation creates no GitHub attestations and is not an official
release. When runtime dependencies change, update the runtime lock, target
wheel coverage, and notices together. Build tooling is pinned separately and
is not redistributed in the archive. The runtime lock accepts unconditional
exact dependencies with a compatible wheel for every declared target.

## Microsoft Open Source

Most contributions require a Contributor License Agreement (CLA) confirming
that you have the right to grant us permission to use your contribution. See
<https://cla.opensource.microsoft.com>.

This project follows the
[Microsoft Open Source Code of Conduct](https://opensource.microsoft.com/codeofconduct/).
See the
[Code of Conduct FAQ](https://opensource.microsoft.com/codeofconduct/faq/)
for more information.
