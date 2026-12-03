"""Utils for building pip wheels.

This module is used for building the wheel for SkyPilot under `~/.sky/wheels`
(anchored at SKY_RUNTIME_DIR when set), and the wheel will be used for
installing the SkyPilot on the cluster nodes.

The generated folder is like:
    ~/.sky/wheels/<hash_of_wheel>/sky-<version>-py3-none-any.whl
    ~/.sky/wheels/<hash_of_wheel>/.source_path  (source dir it was built from)

Whenever a new wheel is built, the old ones will be removed.

The ray up yaml templates under sky/templates depend on the naming of the wheel.
"""
import hashlib
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Optional, Tuple

import colorama
import filelock
from packaging import version

import sky
from sky import sky_logging
from sky.server import common
from sky.skylet import runtime_utils
from sky.utils import directory_utils

logger = sky_logging.init_logger(__name__)

# Per runtime dir, so isolated API servers sharing a HOME do not reuse or
# delete each other's wheels.
WHEEL_DIR = pathlib.Path(runtime_utils.get_runtime_dir_path('.sky/wheels'))
# MANIFEST.in entries for files that only the API server serves: the dashboard
# and the API reference page. The wheel for clusters leaves them out.
_SERVER_ONLY_PATHS = ('sky/dashboard/out',
                      'sky/server/api_reference/swagger_ui')
_WHEEL_LOCK_PATH = WHEEL_DIR.parent / '.wheels_lock'
SKY_PACKAGE_PATH = pathlib.Path(directory_utils.get_sky_dir())

# NOTE: keep the same as setup.py's setuptools.setup(name=..., ...).
_PACKAGE_WHEEL_NAME = 'skypilot'
_WHEEL_PATTERN = (f'{_PACKAGE_WHEEL_NAME}-'
                  f'{version.parse(sky.__version__)}-*.whl')


def _source_path_file(wheel_dir: pathlib.Path) -> pathlib.Path:
    # Records which source dir the wheel next to it was built from. mtimes
    # alone cannot tell two checkouts apart, as every dev build has the same
    # version. Kept beside the wheel so it never outlives it, even when a
    # SkyPilot version without it replaces the wheel.
    return wheel_dir / '.source_path'


def _source_id() -> str:
    # Resolved, so retargeting a symlinked checkout counts as a new source.
    return str(SKY_PACKAGE_PATH.resolve())


def _built_from_current_source() -> bool:
    try:
        marker = _source_path_file(_get_latest_wheel().parent)
        return marker.read_text(encoding='utf-8') == _source_id()
    except OSError:
        return False


def _remove_stale_wheels(latest_wheel_dir: pathlib.Path) -> None:
    """Remove all wheels except the latest one."""
    for f in WHEEL_DIR.iterdir():
        if f != latest_wheel_dir:
            if f.is_dir() and not f.is_symlink():
                shutil.rmtree(f, ignore_errors=True)


def _get_latest_wheel() -> pathlib.Path:
    wheel_name = f'**/{_WHEEL_PATTERN}'
    try:
        latest_wheel = max(WHEEL_DIR.glob(wheel_name), key=os.path.getctime)
    except ValueError:
        raise FileNotFoundError(
            'Could not find built SkyPilot wheels with glob pattern '
            f'{wheel_name} under {WHEEL_DIR!r}') from None
    return latest_wheel


def _build_sky_wheel() -> pathlib.Path:
    """Build a wheel for SkyPilot and return the path to the wheel."""
    # Double check that the installed code is actually the same version as the
    # running code. If not, the wheel we build will not match _WHEEL_PATTERN.
    # See https://github.com/skypilot-org/skypilot/issues/5311.
    version_on_disk = common.get_skypilot_version_on_disk()
    if version_on_disk != sky.__version__:
        logger.warning(
            'Wheel build: The installed SkyPilot version is different from the '
            'running code.\n'
            f'{colorama.Style.DIM}'
            f'running version: {sky.__version__}\n'
            f'installed version: {version_on_disk}\n'
            f'{colorama.Style.RESET_ALL}'
            # The following message only applies to local API server. We have no
            # way to tell from here if this is a remote or local API server. But
            # we expect this to happen much more commonly to a local API server,
            # so just print the hint regardless.
            f'{colorama.Fore.YELLOW}'
            'Please restart the local API server by running:\n'
            f'{colorama.Style.BRIGHT}sky api stop; sky api start'
            f'{colorama.Style.RESET_ALL}')
        raise RuntimeError('The installed SkyPilot version is different from '
                           'the running code. Please restart the SkyPilot API '
                           'server with: sky api stop; sky api start')

    with tempfile.TemporaryDirectory() as tmp_dir_str:
        # prepare files
        tmp_dir = pathlib.Path(tmp_dir_str)
        sky_tmp_dir = tmp_dir / 'sky'
        sky_tmp_dir.mkdir()
        for item in SKY_PACKAGE_PATH.iterdir():
            target = sky_tmp_dir / item.name
            if item.name != '__init__.py':
                # We do not symlink `sky/__init__.py` as we need to
                # modify the commit hash in the file later.
                # Symlink other files/folders.
                target.symlink_to(item, target_is_directory=item.is_dir())

        # Symlink sky_templates directory from repo root
        sky_templates_src = SKY_PACKAGE_PATH.parent / 'sky_templates'
        if sky_templates_src.exists():
            sky_templates_target = tmp_dir / 'sky_templates'
            sky_templates_target.symlink_to(sky_templates_src,
                                            target_is_directory=True)
        setup_files_dir = SKY_PACKAGE_PATH / 'setup_files'

        setup_content = (setup_files_dir / 'setup.py').read_text()
        # Replace the package name with skypilot. This is important as the
        # package could be installed with pip install skypilot-nightly.
        setup_content = re.sub(r'\bname=[\'"](.*?)[\'"],',
                               f'name=\'{_PACKAGE_WHEEL_NAME}\',',
                               setup_content)
        (tmp_dir / 'setup.py').write_text(setup_content)

        for f in setup_files_dir.iterdir():
            if f.is_file() and f.name != 'setup.py':
                shutil.copy(str(f), str(tmp_dir))
                if f.name == 'MANIFEST.in':
                    # Leave out the files only the API server serves.
                    import fileinput  # pylint: disable=import-outside-toplevel
                    with fileinput.input(tmp_dir / f.name,
                                         inplace=True) as file:
                        for line in file:
                            if not any(path in line
                                       for path in _SERVER_ONLY_PATHS):
                                print(line, end='')

        init_file_path = SKY_PACKAGE_PATH / '__init__.py'
        init_file_content = init_file_path.read_text()
        # Replace the commit hash with the current commit hash.
        init_file_content = re.sub(
            r'_SKYPILOT_COMMIT_SHA = [\'"](.*?)[\'"]',
            f'_SKYPILOT_COMMIT_SHA = \'{sky.__commit__}\'', init_file_content)
        (tmp_dir / 'sky' / '__init__.py').write_text(init_file_content)

        # It is important to normalize the path, otherwise 'pip wheel' would
        # treat the directory as a file and generate an empty wheel.
        norm_path = str(tmp_dir) + os.sep
        # TODO(#5046): Consider adding native UV support for building wheels.
        # Use `python -m pip` instead of `pip3` for better compatibility across
        # different environments (conda, venv, UV, system Python, etc.)
        #
        # Ensure reproducible wheel builds across processes and machines:
        # Without these, different API server processes or hosts produce
        # wheels with different hashes for identical source, which may cause
        # unnecessary wheel reinstallations on sky clusters, as
        # SKYPILOT_WHEEL_INSTALLATION_COMMANDS check for the wheel hash.
        env = os.environ.copy()
        # SOURCE_DATE_EPOCH is a standardized env var for reproducible builds
        # (https://reproducible-builds.org/docs/source-date-epoch/). Forces
        # pip to use a fixed timestamp in zip entries instead of file mtimes.
        env['SOURCE_DATE_EPOCH'] = '0'
        # PYTHONHASHSEED=0 makes pip emit Requires-Dist metadata in
        # deterministic order (dict/set iteration depends on hash seed).
        env['PYTHONHASHSEED'] = '0'
        try:
            subprocess.run([
                sys.executable, '-m', 'pip', 'wheel', '--no-deps', norm_path,
                '--wheel-dir',
                str(tmp_dir)
            ],
                           capture_output=True,
                           check=True,
                           text=True,
                           env=env)
        except subprocess.CalledProcessError as e:
            error_msg = e.stderr
            if 'No module named pip' in error_msg:
                # pip module not found - provide helpful suggestions based on
                # the available package managers
                if shutil.which('uv'):
                    msg = ('pip module not found. Since you have UV installed, '
                           'you can install pip by running:\n'
                           '  uv pip install pip')
                elif shutil.which('conda'):
                    msg = (
                        'pip module not found. Since you have conda installed, '
                        'you can install pip by running:\n'
                        '  conda install pip')
                else:
                    msg = ('pip module not found. Please install pip for your '
                           f'Python environment ({sys.executable}).')
            else:
                # Other pip errors
                msg = f'pip wheel command failed. Error: {error_msg}'
            raise RuntimeError('Failed to build pip wheel for SkyPilot.\n' +
                               msg) from e
        except FileNotFoundError as e:
            # Python executable not found (extremely rare)
            raise RuntimeError(
                f'Failed to build pip wheel for SkyPilot. '
                f'Python executable not found: {sys.executable}') from e

        try:
            wheel_path = next(tmp_dir.glob(_WHEEL_PATTERN))
        except StopIteration:
            raise RuntimeError(
                f'Failed to find pip wheel for SkyPilot under {tmp_dir} with '
                f'glob pattern {_WHEEL_PATTERN!r}. '
                f'Found: {list(map(str, tmp_dir.glob("*")))}. '
                'No wheel file is generated.') from None

        # Use a unique temporary dir per wheel hash, because there may be many
        # concurrent 'sky launch' happening.  The path should be stable if the
        # wheel content hash doesn't change.
        with open(wheel_path, 'rb') as f:
            contents = f.read()
        hash_of_latest_wheel = hashlib.md5(contents,
                                           usedforsecurity=False).hexdigest()

        wheel_dir = WHEEL_DIR / hash_of_latest_wheel
        wheel_dir.mkdir(parents=True, exist_ok=True)
        latest_wheel = wheel_dir / wheel_path.name
        if latest_wheel.exists():
            # Builds are reproducible, so a rebuild of unchanged source lands
            # on the cached wheel. Refresh its mtime so build_sky_wheel() sees
            # the cache as newer than the source and stops rebuilding.
            latest_wheel.touch()
        else:
            # shutil.move will fail when the file already exists and is being
            # moved across filesystems.
            shutil.move(str(wheel_path), wheel_dir)
        return latest_wheel


def build_sky_wheel() -> Tuple[pathlib.Path, str]:
    """Build a wheel for SkyPilot, or reuse a cached wheel.

    Caller is responsible for removing the wheel.

    Returns:
        A tuple of (wheel path, wheel hash):
        - wheel_path: A temporary path to a directory holding the wheel; path
        is guaranteed unique per wheel content hash.
        - wheel_hash: The wheel content hash.
    """

    def _get_latest_modification_time(path: pathlib.Path) -> Optional[float]:
        max_time = -1.
        if not path.exists():
            return max_time
        for root, dirs, files in os.walk(path):
            # Prune __pycache__ directories to prevent walking into them and
            # exclude them from processing
            if '__pycache__' in dirs:
                dirs.remove('__pycache__')
            # Filter out .pyc files
            filtered_files = [f for f in files if not f.endswith('.pyc')]
            # Process remaining directories and files
            for entry in (*dirs, *filtered_files):
                entry_path = os.path.join(root, entry)
                try:
                    mtime = os.path.getmtime(entry_path)
                    if mtime > max_time:
                        max_time = mtime
                except OSError:
                    # Handle cases where file might have been deleted after
                    # listing
                    return None
        return max_time

    # This lock prevents that the wheel is updated while being copied.
    # Although the current caller already uses a lock, we still lock it here
    # to guarantee inherent consistency.
    with filelock.FileLock(_WHEEL_LOCK_PATH):  # pylint: disable=E0110
        # This implements a classic "compare, update and clone" consistency
        # protocol. "compare, update and clone" has to be atomic to avoid
        # race conditions.
        last_modification_time = _get_latest_modification_time(SKY_PACKAGE_PATH)
        # Also check sky_templates directory modification time
        sky_templates_path = SKY_PACKAGE_PATH.parent / 'sky_templates'
        if sky_templates_path.exists():
            sky_templates_mtime = _get_latest_modification_time(
                sky_templates_path)
            if (last_modification_time is not None and
                    sky_templates_mtime is not None):
                last_modification_time = max(last_modification_time,
                                             sky_templates_mtime)
            elif last_modification_time is None:
                last_modification_time = sky_templates_mtime
        last_wheel_modification_time = _get_latest_modification_time(WHEEL_DIR)

        # Only build wheels if the wheel is outdated, wheel does not exist
        # for the requested version, was built from another source dir, or
        # files were deleted during checking.
        if ((last_modification_time is None or
             last_wheel_modification_time is None) or
            (last_wheel_modification_time < last_modification_time) or
                not any(WHEEL_DIR.glob(f'**/{_WHEEL_PATTERN}')) or
                not _built_from_current_source()):
            if not WHEEL_DIR.exists():
                WHEEL_DIR.mkdir(parents=True, exist_ok=True)
            latest_wheel = _build_sky_wheel()
            _source_path_file(latest_wheel.parent).write_text(_source_id(),
                                                              encoding='utf-8')
        else:
            latest_wheel = _get_latest_wheel()

        # We remove all wheels except the latest one for garbage collection.
        # Otherwise stale wheels will accumulate over time.
        # TODO(romilb): If the user switches versions every alternate launch,
        #  the wheel will be rebuilt every time. At the risk of adding
        #  complexity, we can consider TTL caching wheels by version here.
        _remove_stale_wheels(latest_wheel.parent)

        wheel_hash = latest_wheel.parent.name

        # Use a unique temporary dir per wheel hash, because there may be many
        # concurrent 'sky launch' happening.  The path should be stable if the
        # wheel content hash doesn't change.
        temp_wheel_dir = pathlib.Path(tempfile.gettempdir()) / wheel_hash
        temp_wheel_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(latest_wheel, temp_wheel_dir)

    return temp_wheel_dir.absolute(), wheel_hash
