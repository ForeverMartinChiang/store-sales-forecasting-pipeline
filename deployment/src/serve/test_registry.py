"""Registry checks: the deployed manifest loads, and every kind of mismatch is refused.

Run from pal_code/:  python -m src.serve.test_registry
Tampering is done on temporary copies of the manifest (and a temporary folder of symlinks), never
on the model files themselves.
"""
from __future__ import annotations

import copy
import json
import tempfile
from pathlib import Path

from src.common import PAL_ROOT, load_config
from src.serve.registry import RegistryError, load_deployed, load_fallback, read_manifest

MANIFEST = "models/xgb_20261016_214216/manifest.json"


def _write(tmp: Path, manifest: dict) -> Path:
    p = tmp / "manifest.json"
    p.write_text(json.dumps(manifest), encoding="utf-8")
    return p


def _refused(manifest_path, cfg, expect: str) -> None:
    try:
        load_deployed(manifest_path, cfg)
    except RegistryError as e:
        assert expect in str(e), f"refused for the wrong reason: {e}"
        return
    raise AssertionError(f"mismatch ({expect}) was not refused")


def test_deployed_loads():
    d = load_deployed(MANIFEST, load_config("full"))
    assert d.run_id == "xgb_20261016_214216" and d.model_name == "xgb"
    assert set(d.model.estimator) == {"point", "quantile"}
    assert len(d.model.feature_names) == d.manifest["feature_names"]["count"] == 62


def test_fallback_loads():
    man, _ = read_manifest(MANIFEST)
    fb = load_fallback(man, load_config("full"))
    assert fb.run_id == "seasonal_naive_20261016_214156" and fb.manifest["quantiles"] is False


def test_refuses_feature_set_version():
    cfg = load_config("full")
    cfg["features"]["version"] = "fs_v3"
    _refused(MANIFEST, cfg, "feature_set_version")


def test_refuses_md5():
    man, _ = read_manifest(MANIFEST)
    bad = copy.deepcopy(man)
    bad["files"]["meta.json"]["md5"] = "0" * 32
    with tempfile.TemporaryDirectory() as tmp:
        _refused(_write(Path(tmp), bad), load_config("full"), "md5 of meta.json")


def test_refuses_feature_names():
    man, _ = read_manifest(MANIFEST)
    bad = copy.deepcopy(man)
    bad["feature_names"]["sha256"] = "f" * 64
    with tempfile.TemporaryDirectory() as tmp:
        _refused(_write(Path(tmp), bad), load_config("full"), "feature names")


def test_refuses_unlisted_file():
    man, _ = read_manifest(MANIFEST)
    real = PAL_ROOT / man["model_dir"]
    with tempfile.TemporaryDirectory() as tmp:
        fake = Path(tmp) / "fold_4"
        fake.mkdir()
        for name in man["files"]:
            (fake / name).symlink_to(real / name)
        (fake / "booster_extra.json").write_text("{}", encoding="utf-8")
        bad = copy.deepcopy(man)
        bad["model_dir"] = str(fake)
        _refused(_write(Path(tmp), bad), load_config("full"), "unexpected ['booster_extra.json']")


def test_refuses_missing_manifest():
    _refused("models/no_such_run/manifest.json", load_config("full"), "manifest not found")


TESTS = [test_refuses_missing_manifest, test_refuses_feature_set_version, test_refuses_md5,
         test_refuses_unlisted_file, test_refuses_feature_names, test_deployed_loads, test_fallback_loads]

if __name__ == "__main__":
    for t in TESTS:
        t()
        print(f"ok  {t.__name__}")
    print(f"all {len(TESTS)} registry checks passed")
