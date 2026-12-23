"""Write the Site files that the Site admission and content interface tests read."""

from pathlib import Path

import yaml


def _site(name: str = "plant-a", /, **fields) -> dict:
    return {
        "apiVersion": "siteops/v1", "kind": "Site", "name": name,
        "subscription": "00000000-0000-0000-0000-000000000001", "resourceGroup": f"rg-{name}",
        "location": "eastus", "labels": {"environment": "dev"}, **fields,
    }


def _write(path: Path, document: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path
