"""Set the adapter release version everywhere a release records it.

The package, runtime and lockfile versions must each change exactly once; a
mismatch stops the release. Installation snippets in the guides are updated
where present, with a warning when one is missing. With --driver, the
installation guide's tested driver release is updated too.
"""
import argparse
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
VERSION = r'[0-9]+\.[0-9]+\.[0-9]+'

# (file, pattern, replacement template). Each pattern must match exactly once.
PACKAGE = [
    ('v1/adapter/pyproject.toml', rf'(?m)^version = "{VERSION}"$', 'version = "{version}"'),
    ('v1/adapter/dbt/adapters/redis_adbc/__version__.py',
     rf'(?m)^version = "{VERSION}"$', 'version = "{version}"'),
    ('v1/uv.lock',
     rf'(?m)^(name = "dbt-redis-adbc"\n)version = "{VERSION}"(\nsource = {{ editable = "adapter" }})$',
     r'\g<1>version = "{version}"\g<2>'),
]

# Documentation snippets; every match is updated.
DOCS = [
    ('README.md', rf'dbt-redis-adbc=={VERSION}', 'dbt-redis-adbc=={version}'),
    ('docs/INSTALLATION.md', rf'dbt-redis-adbc=={VERSION}', 'dbt-redis-adbc=={version}'),
    ('docs/INSTALLATION.md', rf'`redis_adbc: {VERSION}`', '`redis_adbc: {version}`'),
    ('docs/INSTALLATION.md', rf'\*\*dbt-redis-adbc {VERSION}\*\*', '**dbt-redis-adbc {version}**'),
    ('v1/adapter/README.md', rf'dbt-redis-adbc=={VERSION}', 'dbt-redis-adbc=={version}'),
]

DRIVER_DOCS = [
    ('docs/INSTALLATION.md', rf'(?m)^DRIVER_VERSION=v{VERSION}$', 'DRIVER_VERSION={driver}'),
    ('docs/INSTALLATION.md', rf'redis-adbc-driver/releases/tag/v{VERSION}',
     'redis-adbc-driver/releases/tag/{driver}'),
    # The guide's tested-combination sentence spells the driver without the v.
    ('docs/INSTALLATION.md', rf'\*\*Redis ADBC driver {VERSION}\*\*',
     '**Redis ADBC driver {driver_number}**'),
]


def set_version(version, driver=None, root=ROOT, *, skip_install_docs=False):
    """Rewrite the version-bearing files under root; return the changed paths."""
    if not re.fullmatch(VERSION, version):
        raise ValueError(f'Expected a stable version such as 0.0.32, not {version!r}')
    if driver is not None and not re.fullmatch(rf'v{VERSION}', driver):
        raise ValueError(f'Expected a stable driver release such as v0.0.32, not {driver!r}')
    values = {'version': version, 'driver': driver, 'driver_number': driver and driver[1:]}
    contents = {}

    def apply(path, pattern, template, strict):
        text = contents.get(path)
        if text is None:
            file = root / path
            if not file.exists():
                if strict:
                    raise ValueError(f'{path} is missing')
                print(f'::warning::{path} is missing; not updated', file=sys.stderr)
                return
            text = contents[path] = file.read_text()
        replacement = template.format(**values)
        updated, count = re.subn(pattern, replacement, text)
        if strict and count != 1:
            raise ValueError(f'Expected exactly one version in {path}, found {count}')
        if count == 0:
            print(f'::warning::No {pattern!r} in {path}; not updated', file=sys.stderr)
        contents[path] = updated

    for path, pattern, template in PACKAGE:
        apply(path, pattern, template, strict=True)
    if not skip_install_docs:
        for path, pattern, template in DOCS + (DRIVER_DOCS if driver else []):
            apply(path, pattern, template, strict=False)

    changed = []
    for path, text in contents.items():
        file = root / path
        if file.read_text() != text:
            file.write_text(text)
            changed.append(path)
    return changed


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('version', help='Adapter version, such as 0.0.32')
    parser.add_argument('--driver', help='Tested Redis ADBC driver release, such as v0.0.32')
    parser.add_argument('--skip-install-docs', action='store_true',
                        help='Keep the existing PyPI installation instructions for GitHub-only releases')
    parser.add_argument('--root', type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        changed = set_version(args.version, args.driver, args.root, skip_install_docs=args.skip_install_docs)
    except ValueError as error:
        parser.exit(1, f'error: {error}\n')
    for path in changed:
        print(f'Updated {path}')
