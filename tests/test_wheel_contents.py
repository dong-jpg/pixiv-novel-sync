from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('verify_wheel', ROOT / 'scripts' / 'verify_wheel.py')
verifier = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verifier)


def test_wheel_path_resolves_one_unexpanded_pattern_and_rejects_ambiguity(tmp_path):
    pattern = str(tmp_path / 'pixiv_novel_sync-*.whl')
    with pytest.raises(argparse.ArgumentTypeError, match='found 0'):
        verifier.wheel_path(pattern)
    current = tmp_path / 'pixiv_novel_sync-0.1.0.whl'
    current.touch()
    assert verifier.wheel_path(pattern) == current
    (tmp_path / 'pixiv_novel_sync-0.2.0.whl').touch()
    with pytest.raises(argparse.ArgumentTypeError, match='found 2'):
        verifier.wheel_path(pattern)
    assert verifier.wheel_path(str(current)) == current


def test_setuptools_uses_a_new_build_tree_for_each_build(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    old = tmp_path / 'build/lib/pixiv_novel_sync/templates/old.html'
    old.parent.mkdir(parents=True)
    old.write_text('unrelated branch', encoding='utf-8')
    paths = []

    def setup(*, options):
        build = Path(options['build']['build_base'])
        assert build.is_dir() and not list(build.iterdir())
        paths.append(build)

    monkeypatch.setitem(sys.modules, 'setuptools', SimpleNamespace(setup=setup))
    runpy.run_path(str(ROOT / 'setup.py'))
    runpy.run_path(str(ROOT / 'setup.py'))
    assert len(set(paths)) == 2 and not any(path.exists() for path in paths)
    assert old.read_text(encoding='utf-8') == 'unrelated branch'


@pytest.mark.parametrize('case', ['matching', 'extra', 'missing', 'outdated', 'duplicate'])
def test_wheel_matches_source_before_import(tmp_path, case):
    source = tmp_path / 'src'
    package = source / 'pixiv_novel_sync'
    (package / 'templates').mkdir(parents=True)
    (package / '__init__.py').write_bytes(b'')
    template = 'pixiv_novel_sync/templates/page.html'
    (source / template).write_bytes(b'current template')
    wheel = tmp_path / 'test.whl'
    with zipfile.ZipFile(wheel, 'w') as archive:
        archive.writestr('pixiv_novel_sync/__init__.py', b'')
        archive.writestr('pixiv_novel_sync-0.1.0.dist-info/METADATA', b'')
        if case != 'missing':
            archive.writestr(template, b'stale' if case == 'outdated' else b'current template')
        if case == 'extra':
            archive.writestr('pixiv_novel_sync/ai/services/wizard.py', b'')
        if case == 'duplicate':
            with pytest.warns(UserWarning, match='Duplicate'):
                archive.writestr(template, b'current template')
    with zipfile.ZipFile(wheel) as archive:
        if case == 'matching':
            assert verifier.verify_contents(archive, source) == 2
        else:
            with pytest.raises(ValueError, match='extra=1|missing=1|contents differ|Duplicate'):
                verifier.verify_contents(archive, source)
