"""Build complete manual or HACS installations from the canonical library (offline)."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = 'canadian_smoke_forecast'
STAMP = (1980, 1, 1, 0, 0, 0)
# Marketplace/HACS download the asset named in hacs.json and extract it into
# custom_components/<domain>/, so its members sit at the archive root. The
# manual ZIP carries that path itself and must never use the release name.
RELEASE_ASSET = f'{DOMAIN}.zip'
MANUAL_ASSET = f'{DOMAIN}-manual.zip'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def git(*args):
    return subprocess.check_output(['git', '-C', str(ROOT), *args], text=True).strip()


def safe_name(name):
    path = PurePosixPath(name)
    if (not name or path.is_absolute() or '\\' in name or ':' in name
            or any(p in ('', '.', '..') for p in name.split('/'))):
        raise ValueError(f'Unsafe archive path: {name}')


def read_source(relative):
    safe_name(relative)
    path = ROOT
    for part in PurePosixPath(relative).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f'Symlink source forbidden: {relative}')
    return path.read_bytes()


def payload():
    """Only tracked runtime sources; unknown tracked files fail closed."""
    files = {}
    component = f'custom_components/{DOMAIN}/'
    library = 'src/canadian_smoke/'
    for source in git('ls-files', '--', component, library).splitlines():
        if source.startswith(component):
            name = source[len(component):]
            allowed = (re.fullmatch(r'[a-z_]+\.py', name)
                       or name in ('manifest.json', 'strings.json', 'icons.json', 'services.yaml')
                       or re.fullmatch(r'translations/[a-zA-Z_-]+\.json', name)
                       or re.fullmatch(r'brand/(dark_)?icon(@2x)?\.png', name))
        else:
            suffix = source[len(library):]
            name = '_vendor/canadian_smoke/' + suffix
            allowed = re.fullmatch(r'(?:[a-z_]+/)*[a-z_]+\.py', suffix)
        if not allowed:
            raise ValueError(f'Unapproved runtime source: {source}')
        files[name] = read_source(source)
    files['_vendor/__init__.py'] = b'"""Generated library bundle; edit src/canadian_smoke instead."""\n'
    files['LICENSE'] = read_source('LICENSE')
    required = {'manifest.json', '__init__.py', 'config_flow.py', 'sensor.py',
                'coordinator.py', 'services.yaml', 'icons.json', 'translations/en.json',
                '_vendor/canadian_smoke/__init__.py', '_vendor/canadian_smoke/collector.py'}
    if not required <= files.keys():
        raise ValueError(f'Missing runtime files: {required - files.keys()}')
    return files


def validate_archive(archive, files, prefix=''):
    with zipfile.ZipFile(archive) as handle:
        names = handle.namelist()
        if len(names) != len(set(names)) or set(names) != {prefix + n for n in files}:
            raise ValueError('Archive inventory mismatch or duplicate members')
        for info in handle.infolist():
            safe_name(info.filename)
            if (info.date_time != STAMP or info.create_system != 3
                    or info.external_attr >> 16 != stat.S_IFREG | 0o644):
                raise ValueError('Archive metadata or file type mismatch')
            if handle.read(info) != files[info.filename[len(prefix):]]:
                raise ValueError(f'Source parity mismatch: {info.filename}')
        if handle.testzip() is not None:
            raise ValueError('ZIP integrity failure')


def check_release_archive(archive: Path) -> None:
    """Reject anything but a root-layout ZIP of this checkout under the hacs.json name."""
    expected = json.loads(read_source('hacs.json'))['filename']
    if expected != RELEASE_ASSET or archive.name != expected:
        raise ValueError(f'Release asset must be named {RELEASE_ASSET}')
    with zipfile.ZipFile(archive) as handle:
        names = handle.namelist()
    if 'manifest.json' not in names:
        raise ValueError('Release ZIP needs manifest.json at the archive root; '
                         f'is this the manual ZIP ({MANUAL_ASSET})?')
    validate_archive(archive, payload())


def build(destination: Path, *, format='manual', release_tag=None, require_clean=False) -> Path:
    if format not in ('manual', 'hacs'):
        raise ValueError('Unknown artifact format')
    dirty = bool(git('status', '--porcelain', '--untracked-files=normal'))
    if require_clean and dirty:
        raise ValueError('Release build requires a clean source checkout')
    files = payload()
    manifest = json.loads(files['manifest.json'])
    version = manifest.get('version')
    if not isinstance(version, str) or not re.fullmatch(r'\d+\.\d+\.\d+(?:b\d+)?', version):
        raise ValueError('Missing or invalid manifest version')
    if manifest.get('domain') != DOMAIN:
        raise ValueError('Manifest domain mismatch')
    if format == 'hacs' and release_tag is None:
        raise ValueError('HACS build requires --release-tag (intended identity; no tag created)')
    if release_tag is not None and release_tag != version:
        raise ValueError('Release tag must exactly match manifest version')
    hacs = json.loads(read_source('hacs.json'))
    if hacs != {'name': 'Canadian Smoke Forecast', 'zip_release': True,
                'filename': RELEASE_ASSET, 'hide_default_branch': True,
                'homeassistant': '2026.10.4'}:
        raise ValueError('Unexpected HACS configuration; review release contract')
    prefix = f'custom_components/{DOMAIN}/' if format == 'manual' else ''
    destination.mkdir(parents=True, exist_ok=False)
    archive = destination / (MANUAL_ASSET if format == 'manual' else RELEASE_ASSET)
    # STORE avoids compressor-version differences, at a modest size cost.
    with zipfile.ZipFile(archive, 'x', compression=zipfile.ZIP_STORED) as handle:
        for name, data in sorted(files.items()):
            safe_name(prefix + name)
            info = zipfile.ZipInfo(prefix + name, STAMP)
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            handle.writestr(info, data)
    validate_archive(archive, files, prefix)
    if format == 'manual':
        with zipfile.ZipFile(archive) as handle:
            handle.extractall(destination)
    report = {'source_commit': git('rev-parse', 'HEAD'), 'source_dirty': dirty,
              'integration_version': version, 'release_tag': release_tag,
              'format': format, 'builder_sha256': digest(Path(__file__).read_bytes()),
              'hacs_json_sha256': digest(read_source('hacs.json')),
              'zip_sha256': digest(archive.read_bytes()),
              'inventory': {prefix + n: {'sha256': digest(d), 'size': len(d)}
                            for n, d in sorted(files.items())}}
    (destination / 'provenance.json').write_text(json.dumps(report, indent=2) + '\n')
    return archive


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'dist' / 'local')
    parser.add_argument('--format', choices=('manual', 'hacs'), default='manual')
    parser.add_argument('--release-tag')
    parser.add_argument('--require-clean', action='store_true')
    args = parser.parse_args()
    try:
        print(build(args.output, format=args.format, release_tag=args.release_tag,
                    require_clean=args.require_clean))
    except (ValueError, FileExistsError) as error:
        parser.exit(2, f'Build failed: {error}\n')
