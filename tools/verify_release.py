"""Build the release ZIP twice and verify it, or check a ZIP nominated for release.

--output DIR   build the Marketplace/HACS ZIP twice independently, compare the
               bytes and retain the verified ZIP and provenance in DIR.
--check ZIP    inspect an existing ZIP before attaching it to a release: it must
               be named as in hacs.json, have manifest.json at the archive root
               and match this checkout byte for byte.
"""
import argparse
import json
from pathlib import Path
import sys
import tempfile

from build_integration import ROOT, build, check_release_archive


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--output', type=Path)
    mode.add_argument('--check', type=Path)
    args = parser.parse_args()
    if args.check:
        try:
            check_release_archive(args.check)
        except (ValueError, OSError) as error:
            sys.exit(f'Release check failed: {error}')
        print(f'{args.check}: release layout and source parity verified')
        return
    version = json.loads((ROOT / 'custom_components/canadian_smoke_forecast/manifest.json').read_text())['version']
    first = build(args.output, format='hacs', release_tag=version, require_clean=True)
    with tempfile.TemporaryDirectory() as directory:
        second = build(Path(directory) / 'independent', format='hacs', release_tag=version, require_clean=True)
        if first.read_bytes() != second.read_bytes():
            raise ValueError('Independent builds differ')
    check_release_archive(first)
    print((first.parent / 'provenance.json').read_text())


if __name__ == '__main__':
    main()
