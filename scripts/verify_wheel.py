"""Verify installed resources and branch route boundaries from an isolated wheel."""
from __future__ import annotations

import argparse
import glob
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile


SOURCE = Path(__file__).resolve().parents[1] / 'src'


def wheel_path(value: str) -> Path:
    path = Path(value)
    if path.is_file():
        return path
    matches = [Path(name) for name in glob.glob(value) if Path(name).is_file()]
    if len(matches) != 1:
        raise argparse.ArgumentTypeError(f'Expected one wheel, found {len(matches)}. Specify the exact .whl path.')
    return matches[0]


def verify_contents(archive: zipfile.ZipFile, source: Path = SOURCE) -> int:
    package = source / 'pixiv_novel_sync'
    expected = {
        path.relative_to(source).as_posix(): path
        for pattern in ('**/*.py', 'templates/*.html', 'static/css/*.css', 'static/js/*.js',
                        'static/vendor/*.js', 'static/vendor/*.txt')
        for path in package.glob(pattern) if path.is_file()
    }
    if 'pixiv_novel_sync/__init__.py' not in expected:
        raise ValueError('Source package unavailable for wheel verification')
    names = archive.namelist()
    if len(names) != len(set(names)):
        raise ValueError('Duplicate wheel entries')
    actual = {name for name in names if not name.partition('/')[0].endswith('.dist-info')}
    extra = actual - expected.keys()
    missing = expected.keys() - actual
    if extra or missing:
        raise ValueError(f'Wheel file list differs: extra={len(extra)}, missing={len(missing)}')
    for name, path in expected.items():
        if archive.read(name) != path.read_bytes():
            raise ValueError(f'Wheel contents differ from source: {name}')
    return len(expected)


SMOKE = r'''
import base64
import hashlib
import importlib
import os
from pathlib import Path
import sys

root = Path(sys.argv[1]).resolve()
writing = sys.argv[2] == "writing"
sys.path.insert(0, str(root))
package = importlib.import_module("pixiv_novel_sync")
assert Path(package.__file__).resolve().is_relative_to(root)
for module in ("storage.preference_sources", "preference_statistics", "sync.rescan", "container"):
    importlib.import_module("pixiv_novel_sync." + module)

runtime = root / "runtime"
runtime.mkdir()
os.environ.update(PIXIV_DB_PATH=str(runtime / "library.db"),
                  PIXIV_PUBLIC_DIR=str(runtime / "public"),
                  PIXIV_PRIVATE_DIR=str(runtime / "private"))
from pixiv_novel_sync.webapp import create_app
app = create_app(config_path=str(runtime / "missing.yaml"),
                 env_path=str(runtime / "missing.env"), start_scheduler=False)
client = app.test_client()
checks = 0
for path in ("/dashboard", "/dashboard/novels", "/dashboard/preferences",
             "/dashboard/preferences?view=work-analysis", "/dashboard/preferences?view=learning",
             "/dashboard/settings/sync", "/dashboard/settings/models",
             "/dashboard/settings/agents", "/dashboard/settings/system"):
    with client.get(path) as response:
        assert response.status_code == 200, (path, response.status_code)
    checks += 1
for path in ("/dashboard/ai", "/dashboard/wizard", "/dashboard/settings/adult"):
    with client.get(path) as response:
        assert response.status_code == (200 if writing else 404), (path, response.status_code)
    checks += 1
assets = root / "pixiv_novel_sync" / "static"
vue = (assets / "vendor/vue-3.4.38.global.prod.js").read_bytes()
template = client.get("/dashboard").get_data(as_text=True)
integrity = base64.b64encode(hashlib.sha384(vue).digest()).decode()
assert 'integrity="sha384-' + integrity + '"' in template
assert "The MIT License" in (assets / "vendor/vue-LICENSE.txt").read_text(encoding="utf-8")
assert (assets / "css/tailwind.css").stat().st_size > 0
checks += 3
print(f"{checks} installed route/resource checks passed ({sys.argv[2]})")
'''


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=wheel_path)
    parser.add_argument("--writing", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="pixiv-wheel-") as directory:
        with zipfile.ZipFile(args.wheel) as archive:
            names = archive.namelist()
            for name in names:
                if Path(name).is_absolute() or ".." in Path(name).parts:
                    raise ValueError("Unexpected wheel path")
            if any('pixiv_novel_sync/remote/' in name or 'pixiv-remote' in name for name in names):
                parser.exit(1, 'Retired remote components found in wheel\n')
            try:
                count = verify_contents(archive)
            except ValueError as error:
                parser.exit(1, f'{error}\n')
            print(f'{count} packaged files match the working tree', flush=True)
            archive.extractall(directory)
        environment = {
            name: value for name, value in os.environ.items()
            if not name.startswith(("PIXIV_", "DASHBOARD_"))
            and name not in {"ENV_PATH", "PYTHONPATH"}
        }
        result = subprocess.run(
            [sys.executable, "-I", "-c", SMOKE, directory, "writing" if args.writing else "main"],
            cwd=directory, env=environment, timeout=90, check=False,
        )
        return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
