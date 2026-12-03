# Contributing

This guide covers reporting problems, proposing changes, and setting up a
development environment to run the tests. To understand how the code works, start
with the [developer reference](docs/developer-reference.md). Release steps for
maintainers are in [RELEASING](RELEASING.md).

## Reporting problems

If something isn't working, please
[open an issue](https://github.com/johan-boshoff/ha-canadian-smoke-forecast/issues)
and include:

- your Home Assistant version and the integration's version;
- what you did, what you expected to happen and what happened instead;
- the state of the location's forecast status sensor and its `cooldown_until` and
  `collection_error` attributes;
- the integration's diagnostics: in **Settings → Devices & services → Canadian
  Smoke Forecast**, open the location's menu (⋮) and choose **Download
  diagnostics**;
- any related messages from the Home Assistant log (**Settings → System → Logs**).

Diagnostics leave out your coordinates, but logs, automation traces and the file
`.storage/canadian_smoke_forecast.json` can contain them. Check anything you attach
and remove your coordinates and any passwords or tokens first. Please don't attach
the `.storage` file itself to a public issue.

To report a security problem, please follow [SECURITY](SECURITY.md) instead of
opening a public issue.

## Proposing changes

Pull requests are welcome, from small documentation fixes to new features. The
maintainers review every pull request before it is merged and may ask for changes.

Open an issue first to discuss changes to anything existing installations depend
on: storage schema, unique IDs, the forecast action's schema, request limits, the
location limit (`MAX_LOCATIONS`) or discovery cadence.

A pull request should:

- describe the change and why it is needed;
- include or update offline tests, and pass the checks below;
- change library code only under `src/canadian_smoke/`, since the integration's
  copy is generated at build time;
- update the README or developer reference when behavior changes.

Contributions are accepted under the project's [Apache-2.0](LICENSE) licence.

## Offline checks

Use isolated virtual environments. All forecast HTTP must be mocked, and tests must
never contact ECCC. Do not run CLI collection examples as tests.

```sh
python3 -m venv .venv-test
.venv-test/bin/python -m pip install . -r requirements/quality.txt
.venv-test/bin/python -m pytest tests -q --disable-socket --allow-unix-socket
.venv-test/bin/python -m ruff check src custom_components tools tests tests_ha
```

Repeat on each Python version tested by the `standalone` job in
`.github/workflows/quality.yml`. Check the installed package with
`python -I -c 'import canadian_smoke'` and `python -m pip check` in each environment.

## Home Assistant tests

The HA tests run against a built integration ZIP, not the source folder, because the
build adds the library under `_vendor`. The build uses Git to list the files to
include and refuses to run while the checkout has uncommitted changes or untracked
files, so commit your changes before running these tests.

The HA tests run against two Home Assistant versions, each pinned with its test
fixtures in its own requirements file:

- `requirements/ha-minimum.txt`: the oldest supported HA version.
- `requirements/ha-current.txt`: a newer tested HA version. The name means the
  pinned newer target, not necessarily the latest HA release.

Create a separate environment for each, with the Python version that the
`home-assistant` job in `.github/workflows/quality.yml` sets up, and install only
that file:

```sh
python3 -m venv .venv-ha-minimum
.venv-ha-minimum/bin/python -m pip install -r requirements/ha-minimum.txt
.venv-ha-minimum/bin/python -m pip check
.venv-ha-minimum/bin/python tools/verify_release.py --output dist/minimum-hacs
SMOKE_TEST_ARCHIVE=dist/minimum-hacs/canadian_smoke_forecast.zip .venv-ha-minimum/bin/python -m pytest tests_ha -q --disable-socket --allow-unix-socket
```

Repeat with a separate environment, `ha-current.txt` and a fresh output directory.
Never mix the two fixture packages, and do not install the standalone quality pins
into either HA environment; the fixture packages supply the test runner and socket
blocker. Output directories must be new.

The HA tests check the ZIP the same way as `tools/verify_release.py --check`, then
import the extracted payload without the standalone package installed.

## Trying a build in Home Assistant

To try a development build in Home Assistant, build the manual-installation ZIP.
A test instance is the safer place to start, since development builds may contain
bugs.

```sh
python tools/build_integration.py --output dist/manual --require-clean
```

It writes `canadian_smoke_forecast-manual.zip` and an extracted copy. Extract the ZIP
into the HA configuration directory and restart. Never copy the source
`custom_components/` folder, which lacks the vendored library. HA installs the
runtime requirement (`defusedxml`) itself.

## Other tools

Optional artwork regeneration uses Pillow (`python -m pip install Pillow`, then
`python tools/render_brand.py`); it is not needed to build or test the shipped PNGs.
Run `actionlint` to check both GitHub workflows after editing CI.
