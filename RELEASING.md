# Releasing

Maintainer steps for building, checking and publishing releases. For development
setup and tests, see [CONTRIBUTING](CONTRIBUTING.md).

## Release assets

Each release carries two ZIPs with different layouts. They must not be interchanged:

| Asset | Layout | Used by |
|---|---|---|
| `canadian_smoke_forecast.zip` | files at the archive root | Marketplace and HACS (named in `hacs.json`) |
| `canadian_smoke_forecast-manual.zip` | files under `custom_components/canadian_smoke_forecast/` | manual installation |

Marketplace and HACS extract the release asset into
`custom_components/canadian_smoke_forecast/`, so a manual-layout ZIP under the
release name would install a nested, unloadable copy.

Two tools build and check them. Neither creates tags or publishes anything:

- `tools/verify_release.py --output DIR` builds the root-layout ZIP twice from a
  clean, committed checkout and checks that both builds are identical. It also
  checks layout, CRC, inventory and byte-for-byte parity with the checkout, that
  the ZIP is named as in `hacs.json` and that `manifest.json` is at the archive
  root.
- `tools/verify_release.py --check ZIP` checks an existing ZIP the same way. It
  rejects any other name, a ZIP without a root `manifest.json` (such as a renamed
  manual ZIP) and any byte mismatch with the checkout.
- `tools/build_integration.py --output DIR --require-clean` builds the manual ZIP
  and an extracted copy.

Each build writes a `provenance.json` next to its ZIP, recording the source commit,
whether the checkout was clean, the integration version, the release tag, the
ZIP's SHA-256 and the inventory. The `--release-tag` argument of
`build_integration.py` must exactly match `version` in `manifest.json`, or the
build fails; it is recorded in `provenance.json` and creates no tag.
`verify_release.py` passes the manifest version itself. Output directories must not
already exist.

To build from a source export rather than a clone, initialize a disposable Git
repository, add the exported files and commit locally first. The provenance commit
then identifies that disposable snapshot, not the original source commit.

## Versions

The integration and the library are versioned separately:

- The integration's version is `version` in
  `custom_components/canadian_smoke_forecast/manifest.json`, in the form
  `MAJOR.MINOR.PATCH`, optionally followed by a beta suffix such as `b1`. Each
  release raises it, and the release tag must match it exactly, with no `v`
  prefix.
- The library (`canadian-smoke`) has its own version in
  `src/canadian_smoke/_version.py`. Raise it only when the library itself changes,
  not with every integration release. The standalone client's default User-Agent
  includes it.

## Release steps

In the commands below, replace `VERSION` with the new integration version.

1. Raise `version` in `manifest.json` (see [Versions](#versions)), and the library
   version if the library changed.
2. In [CHANGELOG](CHANGELOG.md), rename the `Unreleased` heading to the version and
   the release date, for example `## VERSION - YYYY-MM-DD`, and check that the
   entries describe the changes for users upgrading.
3. Commit, push, and wait for both workflows (`quality.yml` and `validate.yml`) to
   pass on GitHub for that commit. Local results do not establish hosted success.
   If the release changes request behaviour, also check that the request figures
   in the README and the developer reference still match `CollectionPolicy`,
   `MAX_LOCATIONS` and `tests_ha/test_traffic.py`.
4. From a clean checkout of that commit, build both assets and check the
   Marketplace/HACS ZIP:

   ```sh
   python tools/verify_release.py --output dist/release
   python tools/build_integration.py --output dist/manual --require-clean --release-tag VERSION
   python tools/verify_release.py --check dist/release/canadian_smoke_forecast.zip
   ```

5. In both `provenance.json` files, check that `source_commit` is the commit from
   step 3, `source_dirty` is `false`, `integration_version` and `release_tag` are
   `VERSION`, `zip_sha256` matches the ZIP you will attach, and the inventory holds
   only runtime files: the integration, its `_vendor` library and `LICENSE`.
6. Tag that commit and push the tag:

   ```sh
   git tag -a VERSION -m VERSION
   git push origin VERSION
   ```

7. Create a GitHub release from the tag, titled `VERSION`, with that version's
   CHANGELOG entries as its notes. Attach both
   `dist/release/canadian_smoke_forecast.zip` and
   `dist/manual/canadian_smoke_forecast-manual.zip`. Mark a beta version as a
   pre-release. Keep each ZIP's `provenance.json` with your release records.
8. Check the published release (see [After publishing](#after-publishing)).
9. Add a new `Unreleased` heading to the CHANGELOG with the next change.

## After publishing

On Home Assistant 2026.11 or newer, add the repository through **Settings →
Marketplace → Add from link**, install the release, then select another version
and update. Confirm that only released versions are offered
(`hide_default_branch` in `hacs.json`).

On the minimum supported Home Assistant version, if it is older than 2026.11,
repeat the install and update once through a HACS custom repository of type
Integration. Install the manual ZIP once by extraction.

Check that the README's Marketplace, HACS and add-integration buttons open the
right pages on those versions, and recheck in the Home Assistant UI any behaviour
the release changed.

## Compatibility maintenance

Keep the Home Assistant minimum consistent everywhere it appears: `MIN_HA_VERSION`
in `custom_components/canadian_smoke_forecast/const.py`, `homeassistant` in
`hacs.json`, `requirements/ha-minimum.txt` and the README. Resolve the current
stable Home Assistant from official release or package metadata, then pin and test
a compatible fixture pair. Review direct dependency pins and action SHAs regularly.
The weekly validation workflow tracks upstream tooling but does not update
compatibility pins. Direct pins are retained; transitive packages are not fully
locked. Runtime dependencies remain in `pyproject.toml` and the integration
manifest; the Home Assistant pins reproduce tests only.

Do not change storage schema, unique IDs, forecast schema, request limits, the
location limit (`MAX_LOCATIONS`) or discovery cadence as part of routine tooling
upgrades. Discuss changes to request defaults with ECCC before releasing them (see
the [developer reference](docs/developer-reference.md#responsible-request-policy)).

## Default-catalog submission

Submit the repository to the Marketplace and HACS default catalog (`hacs/default`)
only after:

1. Both workflows, including Hassfest and the HACS action, pass on GitHub for the
   release being submitted.
2. A real install, and an update to a later release, have succeeded through the
   Marketplace on Home Assistant 2026.11 or newer and, while older versions are
   supported, through HACS (see [After publishing](#after-publishing)).

Once the submission is accepted, the README's install buttons keep working as they
are. Its steps for adding the repository by hand (**Add from link** in the
Marketplace, **Custom repositories** in HACS) are then only a fallback and can be
removed.
