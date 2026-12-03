"""Import every shipped module without repository paths or editable installs."""
import json
import os
from pathlib import Path
import subprocess
import sys


def test_isolated_installed_imports(installed_bundle, tmp_path, release_version):
    component = installed_bundle / 'custom_components/canadian_smoke_forecast'
    modules = ['custom_components.canadian_smoke_forecast.' +
               str(p.relative_to(component).with_suffix('')).replace(os.sep, '.')
               for p in component.rglob('*.py')]
    code = '''
import importlib, importlib.util, json, sys
sys.path.insert(0, sys.argv[1])
assert importlib.util.find_spec('canadian_smoke') is None
for name in json.loads(sys.argv[2]):
    module = importlib.import_module(name)
    assert module.__file__.startswith(sys.argv[1]), module.__file__
from importlib.metadata import version
assert tuple(map(int, version('defusedxml').split('.'))) >= (0, 7, 1)
'''
    # -I removes cwd/PYTHONPATH; source package is not installed in the HA venv.
    subprocess.run([sys.executable, '-I', '-c', code, str(installed_bundle),
                    json.dumps(modules)], cwd=tmp_path, check=True,
                   capture_output=True, text=True)
    manifest = json.loads((component / 'manifest.json').read_text())
    assert manifest['requirements'] == ['defusedxml>=0.7.1']
    assert manifest['version'] == release_version
    from PIL import Image
    for name, size in [('icon.png', 256), ('icon@2x.png', 512)]:
        with Image.open(component / 'brand' / name) as icon:
            assert icon.size == (size, size)
            assert icon.mode == 'RGBA'
