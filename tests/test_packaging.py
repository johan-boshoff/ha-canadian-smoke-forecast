"""Exercise the actual distributable bytes, including hostile source inputs."""
import importlib.util
import json
from pathlib import Path
import shutil
import stat
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('builder', ROOT / 'tools/build_integration.py')
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)
VERSION = json.loads((ROOT / "custom_components" / builder.DOMAIN / "manifest.json").read_text())["version"]


@pytest.mark.parametrize('format', ['manual', 'hacs'])
def test_payload_and_reproducibility(tmp_path, format):
    first = builder.build(tmp_path / 'a', format=format, release_tag=VERSION)
    second = builder.build(tmp_path / 'b', format=format, release_tag=VERSION)
    assert first.read_bytes() == second.read_bytes()
    prefix = 'custom_components/canadian_smoke_forecast/' if format == 'manual' else ''
    with zipfile.ZipFile(first) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        assert len(names) == len(set(names))
        assert prefix + 'manifest.json' in names
        assert prefix + 'brand/icon.png' in names
        for source in (ROOT / 'src/canadian_smoke').glob('*.py'):
            assert archive.read(prefix + '_vendor/canadian_smoke/' + source.name) == source.read_bytes()
        for info in archive.infolist():
            builder.safe_name(info.filename)
            assert info.date_time == builder.STAMP
            assert info.external_attr >> 16 == stat.S_IFREG | 0o644
            assert not any(p.startswith('.') or p == '__pycache__' for p in Path(info.filename).parts)
    report = json.loads((first.parent / 'provenance.json').read_text())
    assert report['source_commit'] == builder.git('rev-parse', 'HEAD')
    assert report['zip_sha256'] == builder.digest(first.read_bytes())
    assert report['integration_version'] == report['release_tag'] == VERSION
    assert set(report['inventory']) == set(names)
    with pytest.raises(FileExistsError):
        builder.build(first.parent)


@pytest.mark.parametrize('name', ['../bad', '/bad', 'x/../bad', 'x\\bad', 'C:/bad', 'x//bad', './bad'])
def test_unsafe_names(name):
    with pytest.raises(ValueError):
        builder.safe_name(name)


@pytest.mark.parametrize('tag', [None, VERSION + '.1', 'v' + VERSION])
def test_release_identity_required(tmp_path, tag):
    with pytest.raises(ValueError, match='release-tag|exactly match'):
        builder.build(tmp_path / 'out', format='hacs', release_tag=tag)


def test_changes_exclusions_and_symlinks(tmp_path, monkeypatch):
    clone = tmp_path / 'source'
    # An isolated Git checkout preserves the tracked-files boundary.
    import subprocess
    subprocess.run(['git', 'clone', '--quiet', '--no-hardlinks', str(ROOT), str(clone)], check=True)
    shutil.copyfile(ROOT / 'hacs.json', clone / 'hacs.json')
    monkeypatch.setattr(builder, 'ROOT', clone)
    source = clone / 'src/canadian_smoke/models.py'
    source.write_bytes(source.read_bytes() + b'\n# parity mutation\n')
    (clone / 'custom_components/canadian_smoke_forecast/secrets.yaml').write_text('private')
    archive = builder.build(tmp_path / 'out', format='hacs', release_tag=VERSION)
    with zipfile.ZipFile(archive) as handle:
        assert handle.read('_vendor/canadian_smoke/models.py') == source.read_bytes()
        assert 'secrets.yaml' not in handle.namelist()
    with pytest.raises(ValueError, match='clean'):
        builder.build(tmp_path / 'dirty', require_clean=True)
    source.unlink()
    source.symlink_to(ROOT / 'src/canadian_smoke/models.py')
    with pytest.raises(ValueError, match='Symlink'):
        builder.build(tmp_path / 'linked')


def test_archive_tampering(tmp_path):
    archive = builder.build(tmp_path / 'out', format='hacs', release_tag=VERSION)
    with zipfile.ZipFile(archive, 'a') as handle:
        handle.writestr('../private', b'bad')
    with pytest.raises(ValueError, match='inventory'):
        builder.validate_archive(archive, builder.payload())


def test_missing_manifest_version(tmp_path, monkeypatch):
    original = builder.payload()
    manifest = json.loads(original['manifest.json'])
    del manifest['version']
    original['manifest.json'] = json.dumps(manifest).encode()
    monkeypatch.setattr(builder, 'payload', lambda: original)
    with pytest.raises(ValueError, match='manifest version'):
        builder.build(tmp_path / 'out', format='hacs', release_tag=VERSION)


def test_distinct_names_and_release_check(tmp_path):
    """Only the root-layout ZIP may carry the hacs.json release name."""
    import subprocess
    import sys
    hacs = json.loads((ROOT / 'hacs.json').read_text())
    release = builder.build(tmp_path / 'hacs', format='hacs', release_tag=VERSION)
    manual = builder.build(tmp_path / 'manual', format='manual')
    assert release.name == hacs['filename'] == 'canadian_smoke_forecast.zip'
    assert manual.name == 'canadian_smoke_forecast-manual.zip'
    assert (tmp_path / 'manual/custom_components/canadian_smoke_forecast/manifest.json').is_file()
    builder.check_release_archive(release)
    renamed = tmp_path / 'mistake' / hacs['filename']
    renamed.parent.mkdir()
    shutil.copyfile(manual, renamed)
    with pytest.raises(ValueError, match='manifest.json at the archive root'):
        builder.check_release_archive(renamed)
    with pytest.raises(ValueError, match='must be named'):
        builder.check_release_archive(manual)
    def check(path):
        return subprocess.run([sys.executable, str(ROOT / 'tools/verify_release.py'), '--check', str(path)],
                              capture_output=True, text=True)
    assert check(release).returncode == 0
    rejected = check(renamed)
    assert rejected.returncode != 0 and 'manifest.json at the archive root' in rejected.stderr
