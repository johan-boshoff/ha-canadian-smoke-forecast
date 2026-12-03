"""Test the generated installation, not an editable library dependency."""
import importlib.util
import json
from pathlib import Path
import sys
import os
import zipfile
import pytest

ROOT = Path(__file__).resolve().parents[1]

@pytest.fixture(scope='session')
def release_version():
    return json.loads((ROOT / 'custom_components/canadian_smoke_forecast/manifest.json').read_text())['version']

@pytest.fixture(scope='session', autouse=True)
def installed_bundle(tmp_path_factory, release_version):
    spec = importlib.util.spec_from_file_location('smoke_builder', ROOT/'tools/build_integration.py')
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    directory = tmp_path_factory.mktemp('bundle')
    archive_path = os.environ.get('SMOKE_TEST_ARCHIVE')
    archive = Path(archive_path).resolve() if archive_path else builder.build(
        directory / 'artifact', format='hacs', release_tag=release_version)
    # The exact release asset: hacs.json name, root layout and source parity.
    builder.check_release_archive(archive)
    with zipfile.ZipFile(archive) as handle:
        handle.extractall(directory / 'custom_components' / builder.DOMAIN)
    sys.path.insert(0,str(directory))
    yield directory
    sys.path.remove(str(directory))

@pytest.fixture(autouse=True)
def custom_enabled(installed_bundle, monkeypatch, hass, tmp_path, request):
    if importlib.util.find_spec("pytest_homeassistant_custom_component") is not None:
        request.getfixturevalue("enable_custom_integrations")
    hass.config.config_dir = str(tmp_path)
    import custom_components
    monkeypatch.setattr(custom_components, "__path__", [str(installed_bundle / "custom_components")])
    yield
