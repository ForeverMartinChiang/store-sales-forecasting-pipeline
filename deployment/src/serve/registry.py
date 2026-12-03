"""Minimal model registry (rubric 7.2): load a model only through its manifest.json.

The batch job and the API never pick "the newest file"; they name a manifest, and the model is
loaded only if every check passes, otherwise RegistryError is raised and nothing runs:

    1. cfg["features"]["version"] == manifest["feature_set_version"]
    2. the model folder holds exactly the files listed in the manifest (xgb.load reads every
       booster_*.json it finds, so an extra file would be loaded silently)
    3. every file's md5 matches (checked before loading; model.joblib is a pickle)
    4. after loading, the feature names match the manifest's count and sha256 (when listed)

Manifests are written by jj_make_manifest.py.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.common import PAL_ROOT
from src.models import get_module


class RegistryError(RuntimeError):
    """A manifest check failed; the model must not be used."""


@dataclass
class Deployed:
    manifest: dict
    manifest_path: Path
    model_dir: Path
    module: Any            # the team's model module (fit / predict / save / load)
    model: Any             # FittedModel

    @property
    def run_id(self) -> str:
        return self.manifest["run_id"]

    @property
    def model_name(self) -> str:
        return self.manifest["model_name"]


def _md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def feature_names_hash(names: list[str]) -> str:
    """Same rule as jj_make_manifest.py: sha256 of the ordered list as compact JSON."""
    return hashlib.sha256(json.dumps(list(names), separators=(",", ":")).encode("utf-8")).hexdigest()


def _resolve(p: str | Path) -> Path:
    p = Path(p)
    return p if p.is_absolute() else PAL_ROOT / p


def read_manifest(manifest_path: str | Path) -> tuple[dict, Path]:
    path = _resolve(manifest_path)
    if not path.is_file():
        raise RegistryError(f"manifest not found: {path}")
    return json.loads(path.read_text(encoding="utf-8")), path


def check_files(manifest: dict, model_dir: Path) -> None:
    if not model_dir.is_dir():
        raise RegistryError(f"{manifest['run_id']}: model folder not found: {model_dir}")
    listed = set(manifest["files"])
    present = {p.name for p in model_dir.iterdir() if p.is_file() and not p.name.startswith(".")}
    if listed != present:
        raise RegistryError(f"{manifest['run_id']}: files in {model_dir} differ from the manifest "
                            f"(missing {sorted(listed - present)}, unexpected {sorted(present - listed)})")
    for name, spec in manifest["files"].items():
        got = _md5(model_dir / name)
        if got != spec["md5"]:
            raise RegistryError(f"{manifest['run_id']}: md5 of {name} is {got}, manifest says {spec['md5']}")


def check_feature_names(manifest: dict, model) -> None:
    spec = manifest.get("feature_names")
    if not spec:
        return
    names = list(model.feature_names)
    if len(names) != spec["count"] or feature_names_hash(names) != spec["sha256"]:
        raise RegistryError(f"{manifest['run_id']}: feature names differ from the manifest "
                            f"({len(names)} names, expected {spec['count']}; hash mismatch)")


def load_deployed(manifest_path: str | Path, cfg: dict) -> Deployed:
    """Load the model a manifest names, after checks 1-4; raise RegistryError on any mismatch."""
    manifest, path = read_manifest(manifest_path)
    want, have = manifest["feature_set_version"], cfg["features"]["version"]
    if want != have:
        raise RegistryError(f"{manifest['run_id']}: manifest feature_set_version {want!r} != config features.version {have!r}")
    model_dir = _resolve(manifest["model_dir"])
    check_files(manifest, model_dir)
    module = get_module(manifest["model_name"])
    model = module.load(model_dir)
    check_feature_names(manifest, model)
    return Deployed(manifest, path, model_dir, module, model)


def load_fallback(deployed_manifest: dict, cfg: dict) -> Deployed:
    """Load the fallback the deployed manifest registers, through its own manifest (same checks)."""
    fb = deployed_manifest.get("fallback")
    if not fb:
        raise RegistryError(f"{deployed_manifest['run_id']}: manifest names no fallback")
    return load_deployed(fb["manifest"], cfg)
