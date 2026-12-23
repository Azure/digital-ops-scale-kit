"""Keep the products and Manifests of the shipped content out of the engine, which deploys any content."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# A name can wrap onto the next line, or join two string literals.
PRODUCTS = (
    r"(?<![A-Za-z])(?i:aio)|Aio|(?i:iot[\W_]*op(?:s|eration)|secret[\W_]*sync|aks[\W_]*(?:ee|edge)|opc[\W_]*ua|mqtt|"
    r"dataflow|akri|(?:schema|device)[\W_]*registr)"
)
# Labels for one resource type that move to content metadata.
EXCEPTIONS = [
    ("browse_output.py", '"microsoft.iotoperations/instances": "AIO-instance",'),
    ("guided_inputs.py", '"microsoft.iotoperations/instances": ("instance", "AIO-instance"),'),
]


def _named_lines(engine: Path, manifests: list[str]) -> list[tuple[str, str]]:
    """Each line under `engine`, or file name, where the name of a product or of a shipped Manifest starts."""
    names = re.compile("|".join((PRODUCTS, *(rf"(?<![\w-]){re.escape(name)}(?![\w-])" for name in manifests))))
    found = []
    for path in sorted(engine.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            file = path.relative_to(engine).as_posix()
            text = f"{file}\n{path.read_text(encoding='utf-8')}"
            rows = sorted({text.count("\n", 0, match.start()) for match in names.finditer(text)})
            found += [(file, text.split("\n")[row].strip()) for row in rows]
    return found


def test_the_engine_names_no_product_or_shipped_manifest():
    manifests = [path.parent.name for path in ROOT.glob("workspaces/*/*/*/manifest.yaml")]
    assert {"aio-install", "asset-sample"} <= set(manifests)
    assert _named_lines(ROOT / "siteops", manifests) == EXCEPTIONS, (
        "Engine text, comments and names stay neutral. Move the name to workspace content, or use a neutral example. "
        "Remove an exception whose line is gone."
    )


@pytest.mark.parametrize("line,named", [
    ("# Deploys AIO.", True), ("skipAioSetup = True", True), ("# Azure IoT\n# Operations", True),
    ('"Secret "\n"Sync"', True), ("run widget-install now", True), ("run widget-install-all now", False),
    ("# Browse the schema of a device, then deploy its data flow to an Arc cluster.", False),
])
def test_the_scan_finds_a_name_and_passes_neutral_text(tmp_path, line, named):
    (tmp_path / "module.py").write_text(line, encoding="utf-8")
    assert _named_lines(tmp_path, ["widget-install"]) == ([("module.py", line.split("\n")[0])] if named else [])
