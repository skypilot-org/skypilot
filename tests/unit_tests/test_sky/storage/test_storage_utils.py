import io
import os
import shutil
import socket
import subprocess
import tempfile
import textwrap
from typing import Optional
from unittest import mock
import zipfile

import pytest

from sky import exceptions
from sky import task as task_lib
from sky.data import storage_utils
from sky.skylet import constants


@pytest.fixture
def tmp_dir_with_files_to_ignore():
    with tempfile.TemporaryDirectory() as temp_dir:
        # Create workdir
        dirs = [
            'remove_dir', 'dir', 'dir/subdir', 'dir/subdir/remove_dir',
            'remove_dir_pattern'
        ]
        files = [
            'remove.py',
            'remove.sh',
            'remove.a',
            'keep.py',
            'remove.a',
            'dir/keep.txt',
            'dir/remove.sh',
            'dir/keep.a',
            'dir/remove.b',
            'dir/remove.a',
            'dir/subdir/keep.b',
            'dir/subdir/remove.py',
            'remove_dir_pattern/remove.txt',
            'remove_dir_pattern/remove.a',
        ]
        # Verify that socket files are not included in the zip file
        sockets = [
            'docker.sock',
            'fsmonitor--daemon.ipc',
        ]
        for dir_name in dirs:
            os.makedirs(os.path.join(temp_dir, dir_name), exist_ok=True)
        for file_path in files:
            full_path = os.path.join(temp_dir, file_path)
            with open(full_path, 'w', encoding='utf-8') as f:
                f.write('test content')
        for socket_path in sockets:
            full_path = os.path.join(temp_dir, socket_path)
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM).bind(full_path)

        # Create symlinks
        os.symlink(os.path.join(temp_dir, 'keep.py'),
                   os.path.join(temp_dir, 'ln-keep.py'))
        os.symlink(os.path.join(temp_dir, 'dir/keep.py'),
                   os.path.join(temp_dir, 'ln-dir-keep.py'))
        os.symlink(os.path.join(temp_dir, 'keep.py'),
                   os.path.join(temp_dir, 'dir/subdir/ln-keep.py'))

        # Symlinks for folders
        os.symlink(os.path.join(temp_dir, 'dir/subdir/ln-folder'),
                   os.path.join(temp_dir, 'ln-folder'))

        # Create empty directories
        os.makedirs(os.path.join(temp_dir, 'empty-folder'))

        yield temp_dir


def ignore_file_content():
    return textwrap.dedent("""\
    # Current directory
    /remove.py
    /remove_dir
    **/remove_dir_pattern/**
    /*.a
    /dir/*.b
    # Pattern match for all subdirectories
    *.sh
    remove.a
    """)


@pytest.fixture
def skyignore_dir(tmp_dir_with_files_to_ignore):
    skyignore_path = os.path.join(tmp_dir_with_files_to_ignore,
                                  constants.SKY_IGNORE_FILE)
    with open(skyignore_path, 'w', encoding='utf-8') as f:
        f.write(ignore_file_content())

    yield tmp_dir_with_files_to_ignore


@pytest.fixture
def gitignore_dir(tmp_dir_with_files_to_ignore):
    gitignore_path = os.path.join(tmp_dir_with_files_to_ignore, '.gitignore')
    with open(gitignore_path, 'w', encoding='utf-8') as f:
        f.write(ignore_file_content())
    # gitignore file is only picked up if the directory is a git repository
    subprocess.run(['git', 'init'],
                   cwd=tmp_dir_with_files_to_ignore,
                   check=True)

    yield tmp_dir_with_files_to_ignore


@pytest.fixture
def basic_git_repo():
    """Fixture that provides a basic initialized git repository."""
    with tempfile.TemporaryDirectory() as temp_dir:
        # Set up git repo
        subprocess.run(['git', 'init'], cwd=temp_dir, check=True)
        yield temp_dir


def test_get_excluded_files_from_skyignore_no_file():
    excluded_files = storage_utils.get_excluded_files_from_skyignore('.')
    assert not excluded_files


def test_get_excluded_files_from_skyignore(skyignore_dir):
    # Test function
    excluded_files = storage_utils.get_excluded_files_from_skyignore(
        skyignore_dir)

    print(excluded_files)
    # Validate results
    expected_excluded_files = [
        'remove.py', 'remove_dir', 'remove.sh', 'dir/remove.sh', 'dir/remove.b',
        'remove.a', 'dir/remove.a', 'remove_dir_pattern/remove.txt',
        'remove_dir_pattern/remove.a'
    ]
    # '/**' excludes contents, leaving the directory available for traversal.
    assert 'remove_dir_pattern' not in excluded_files
    for file_path in expected_excluded_files:
        assert file_path in excluded_files
    assert len(excluded_files) == len(expected_excluded_files)


@pytest.fixture
def skyignore_negation_dir():
    """A directory with json files and a .skyignore using '!' negation."""
    with tempfile.TemporaryDirectory() as temp_dir:
        files = [
            'a.json',
            'b.json',
            'config.json',
            'keep.txt',
            'data/keep.json',
            'data/config.json',
        ]
        for file_path in files:
            full_path = os.path.join(temp_dir, file_path)
            os.makedirs(os.path.dirname(full_path), exist_ok=True)
            with open(full_path, 'w', encoding='utf-8') as f:
                f.write('test content')
        yield temp_dir


def _write_skyignore(dir_path, content):
    skyignore_path = os.path.join(dir_path, constants.SKY_IGNORE_FILE)
    with open(skyignore_path, 'w', encoding='utf-8') as f:
        f.write(textwrap.dedent(content))


def test_get_excluded_files_from_skyignore_negation(skyignore_negation_dir):
    # Exclude all json files, then re-include config.json via '!'.
    _write_skyignore(skyignore_negation_dir, """\
        *.json
        !config.json
        """)
    excluded_files = storage_utils.get_excluded_files_from_skyignore(
        skyignore_negation_dir)

    # config.json (at any depth) is re-included, so it must NOT be excluded.
    assert 'config.json' not in excluded_files
    assert os.path.join('data', 'config.json') not in excluded_files
    # All other json files remain excluded; keep.txt is untouched.
    expected_excluded = {'a.json', 'b.json', os.path.join('data', 'keep.json')}
    assert set(excluded_files) == expected_excluded


def test_get_excluded_files_from_skyignore_negation_order(
        skyignore_negation_dir):
    # Last matching pattern wins (gitignore semantics): re-include config.json,
    # then exclude it again on a later line.
    _write_skyignore(
        skyignore_negation_dir, """\
        *.json
        !config.json
        config.json
        """)
    excluded_files = storage_utils.get_excluded_files_from_skyignore(
        skyignore_negation_dir)

    # The trailing 'config.json' line re-excludes it.
    assert 'config.json' in excluded_files
    # And it should appear exactly once (no duplicates from add/remove/add).
    assert excluded_files.count('config.json') == 1


def test_get_excluded_files_from_skyignore_negation_no_match(
        skyignore_negation_dir):
    # A '!' line that matches nothing already-excluded is a no-op.
    _write_skyignore(skyignore_negation_dir, """\
        *.json
        !nonexistent.json
        """)
    excluded_files = storage_utils.get_excluded_files_from_skyignore(
        skyignore_negation_dir)

    expected_excluded = {
        'a.json', 'b.json', 'config.json',
        os.path.join('data', 'keep.json'),
        os.path.join('data', 'config.json')
    }
    assert set(excluded_files) == expected_excluded


@pytest.mark.parametrize('negation,remaining', [
    ('!keep.json', {'.cfg/private.json', '.cfg/sub'}),
    ('!/keep.json',
     {'.cfg/keep.json', '.cfg/private.json', '.cfg/sub', '.cfg/sub/keep.json'}),
    ('!.cfg/*.json', {'keep.json', '.cfg/sub', '.cfg/sub/keep.json'}),
    ('!.cfg/**/keep.json', {'keep.json', '.cfg/private.json', '.cfg/sub'}),
    ('!.cfg/keep.json/', {
        'keep.json', '.cfg/keep.json', '.cfg/private.json', '.cfg/sub',
        '.cfg/sub/keep.json'
    }),
])
def test_skyignore_negation_matches_excluded_hidden_paths(
        tmp_path, negation, remaining):
    """Check the exclusion list shared by ZIP and bucket upload paths."""
    for filename in ('keep.json', '.cfg/keep.json', '.cfg/private.json',
                     '.cfg/sub/keep.json'):
        path = tmp_path / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('payload', encoding='utf-8')
    _write_skyignore(tmp_path, '*.json\n.cfg/**\n' + negation + '\n')

    excluded = storage_utils.get_excluded_files_from_skyignore(str(tmp_path))

    assert set(excluded) == remaining


def test_get_excluded_files_from_gitignore(gitignore_dir):
    # Test function
    excluded_files = storage_utils.get_excluded_files_from_gitignore(
        gitignore_dir)

    # Validate results
    expected_excluded_files = [
        'remove.py', 'remove_dir/', 'remove.sh', 'dir/remove.sh',
        'dir/remove.b', 'remove.a', 'dir/remove.a',
        'remove_dir_pattern/remove.txt', 'remove_dir_pattern/remove.a',
        'remove_dir_pattern/'
    ]
    print(sorted(excluded_files))
    print(sorted(expected_excluded_files))

    for file_path in expected_excluded_files:
        assert file_path in excluded_files
    assert len(excluded_files) == len(expected_excluded_files)


@pytest.mark.parametrize('ignore_dir_name', ['skyignore_dir', 'gitignore_dir'])
def test_zip_files_and_folders(ignore_dir_name, request):
    ignore_dir = request.getfixturevalue(ignore_dir_name)
    log_file = io.StringIO()
    with tempfile.NamedTemporaryFile('wb+', suffix='.zip') as f:
        storage_utils.zip_files_and_folders([ignore_dir], f, log_file)
        # Print out all files in the zip
        f.seek(0)
        with zipfile.ZipFile(f, 'r') as zipf:
            actual_zipped_files = zipf.namelist()

        expected_zipped_files = [
            '', 'ln-keep.py', 'ln-dir-keep.py', 'dir/subdir/ln-keep.py',
            'dir/subdir/remove.py', 'keep.py', 'dir/keep.txt', 'dir/keep.a',
            'dir/subdir/keep.b', 'ln-folder', 'empty-folder/', 'dir/',
            'dir/subdir/', 'dir/subdir/remove_dir/'
        ]
        if ignore_dir_name == 'gitignore_dir':
            expected_zipped_files.append(constants.GIT_IGNORE_FILE)
        else:
            expected_zipped_files.append(constants.SKY_IGNORE_FILE)
            # Contents are excluded by '/**', but the directory is retained.
            expected_zipped_files.append('remove_dir_pattern/')

        expected_zipped_file_paths = []
        for filename in expected_zipped_files:
            file_path = os.path.join(ignore_dir, filename)
            if 'ln' not in filename:
                file_path = file_path.lstrip('/')
            expected_zipped_file_paths.append(file_path)

        processed_actual_zipped_files = []
        for file_path in actual_zipped_files:
            if '.git/' in file_path:
                # Ignore git files
                continue
            processed_actual_zipped_files.append(file_path)

        print(
            set(processed_actual_zipped_files) -
            set(expected_zipped_file_paths))
        print(
            set(expected_zipped_file_paths) -
            set(processed_actual_zipped_files))

        assert not (set(processed_actual_zipped_files) -
                    set(expected_zipped_file_paths))
        assert not (set(expected_zipped_file_paths) -
                    set(processed_actual_zipped_files))
        assert len(processed_actual_zipped_files) == len(
            expected_zipped_file_paths)
        # Check the log file correctly logs the zipped files
        log_file.seek(0)
        log_file_content = log_file.read()
        assert f'Zipped {ignore_dir}' in log_file_content


def test_zip_files_and_folders_excluded_directories():
    """Test that files inside excluded directories are not included in zip file.

    File/directory structure:
        temp_dir/ (temporary directory)
        └── main_dir/
            ├── main_file.txt         # contains "main file content"
            ├── .skyignore            # contains "excluded_dir"
            └── excluded_dir/         # this directory should be excluded
                ├── excluded_file.txt # contains "excluded file content"
                └── nested_dir/
                    └── nested_file.txt # contains "nested file content"

    .skyignore content:
        excluded_dir
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        # Create a directory structure with nested files
        main_dir = os.path.join(temp_dir, 'main_dir')
        excluded_dir = os.path.join(main_dir, 'excluded_dir')
        nested_dir = os.path.join(excluded_dir, 'nested_dir')

        # Create directories
        for dir_path in [main_dir, excluded_dir, nested_dir]:
            os.makedirs(dir_path, exist_ok=True)

        # Create files in each directory
        with open(os.path.join(main_dir, 'main_file.txt'),
                  'w',
                  encoding='utf-8') as f:
            f.write('main file content')

        with open(os.path.join(excluded_dir, 'excluded_file.txt'),
                  'w',
                  encoding='utf-8') as f:
            f.write('excluded file content')

        with open(os.path.join(nested_dir, 'nested_file.txt'),
                  'w',
                  encoding='utf-8') as f:
            f.write('nested file content')

        # Create a skyignore file that excludes the directory
        skyignore_content = "excluded_dir\n"
        skyignore_path = os.path.join(main_dir, constants.SKY_IGNORE_FILE)
        with open(skyignore_path, 'w', encoding='utf-8') as f:
            f.write(skyignore_content)

        # Create a temporary zip file
        log_file = io.StringIO()
        with tempfile.NamedTemporaryFile('wb+', suffix='.zip') as zip_file:
            # Zip the main directory
            storage_utils.zip_files_and_folders([main_dir], zip_file, log_file)

            # Examine the zip content
            zip_file.seek(0)
            with zipfile.ZipFile(zip_file, 'r') as zipf:
                zipped_files = zipf.namelist()

            # Check for included files (using path suffixes)
            assert any(
                path.endswith('main_dir/main_file.txt')
                for path in zipped_files)
            assert any(
                path.endswith(f'main_dir/{constants.SKY_IGNORE_FILE}')
                for path in zipped_files)

            # Check that excluded files are NOT included
            assert not any(
                path.endswith('excluded_file.txt') for path in zipped_files)
            assert not any(
                path.endswith('nested_file.txt') for path in zipped_files)

            # Double-check by verifying the total number of files
            # We should only have the main directory files
            assert len(
                zipped_files
            ) == 3  # the directory itself, main_file.txt and .skyignore


def test_get_excluded_files_from_gitignore_with_submodules():
    """Test gitignore exclusion with submodules."""
    with tempfile.TemporaryDirectory() as temp_dir:
        # Set up main repo
        subprocess.run(['git', 'init'], cwd=temp_dir, check=True)

        # Create .gitignore FIRST
        gitignore_content = """
*.pyc
__pycache__/
test.log
"""
        with open(os.path.join(temp_dir, '.gitignore'), 'w') as f:
            f.write(gitignore_content)

        # Create some files
        with open(os.path.join(temp_dir, 'main.py'), 'w') as f:
            f.write('print("main")')
        with open(os.path.join(temp_dir, 'test.pyc'), 'w') as f:
            f.write('compiled')
        with open(os.path.join(temp_dir, 'test.log'), 'w') as f:
            f.write('log')

        # Now add - ignored files won't be added
        subprocess.run(['git', 'add', '.'], cwd=temp_dir, check=True)

        # Create and set up submodule
        submodule_dir = os.path.join(temp_dir, 'submod')
        os.makedirs(submodule_dir)
        subprocess.run(['git', 'init'], cwd=submodule_dir, check=True)

        # Create .gitignore in submodule FIRST
        sub_gitignore_content = """
*.txt
temp/
"""
        with open(os.path.join(submodule_dir, '.gitignore'), 'w') as f:
            f.write(sub_gitignore_content)

        # Create some files in submodule
        with open(os.path.join(submodule_dir, 'sub.py'), 'w') as f:
            f.write('print("sub")')
        with open(os.path.join(submodule_dir, 'data.txt'), 'w') as f:
            f.write('data')

        # Add and commit submodule - ignored files won't be added
        subprocess.run(['git', 'add', '.'], cwd=submodule_dir, check=True)
        subprocess.run(['git', 'config', 'user.name', 'Test User'],
                       cwd=submodule_dir,
                       check=True)
        subprocess.run(['git', 'config', 'user.email', 'test@example.com'],
                       cwd=submodule_dir,
                       check=True)
        subprocess.run(['git', 'commit', '-m', 'Initial submodule commit'],
                       cwd=submodule_dir,
                       check=True)

        # Add submodule to main repo
        subprocess.run(['git', 'submodule', 'add', './submod'],
                       cwd=temp_dir,
                       check=True)

        # Test gitignore exclusions
        excluded_files = storage_utils.get_excluded_files_from_gitignore(
            temp_dir)
        norm_excluded_files = [os.path.normpath(f) for f in excluded_files]

        # Check files from main repo's .gitignore
        assert 'test.pyc' in norm_excluded_files
        assert 'test.log' in norm_excluded_files

        # Check files from submodule's .gitignore
        assert os.path.join('submod', 'data.txt') in norm_excluded_files


def test_get_excluded_files_no_git():
    with tempfile.TemporaryDirectory() as temp_dir:
        # Create .gitignore but don't initialize git
        with open(os.path.join(temp_dir, '.gitignore'), 'w') as f:
            f.write('*.pyc\n')

        with mock.patch('sky.data.storage_utils.logger') as mock_logger:
            excluded_files = storage_utils.get_excluded_files_from_gitignore(
                temp_dir)

        assert excluded_files == []
        mock_logger.warning.assert_called_once()
        assert '.gitignore file will be ignored' in mock_logger.warning.call_args[
            0][0]
        assert storage_utils._USE_SKYIGNORE_HINT in mock_logger.warning.call_args[
            0][0]


def test_get_excluded_files_git_not_installed():
    with tempfile.TemporaryDirectory() as temp_dir:
        # Create .gitignore
        with open(os.path.join(temp_dir, '.gitignore'), 'w') as f:
            f.write('*.pyc\n')

        def mock_run(*args, **kwargs):
            raise subprocess.CalledProcessError(
                exceptions.COMMAND_NOT_FOUND_EXIT_CODE,
                cmd='git',
                stderr='git: command not found')

        with mock.patch('subprocess.run', side_effect=mock_run):
            with mock.patch('sky.data.storage_utils.logger') as mock_logger:
                excluded_files = storage_utils.get_excluded_files_from_gitignore(
                    temp_dir)

        assert excluded_files == []
        mock_logger.warning.assert_called_once()
        assert 'git is not installed' in mock_logger.warning.call_args[0][0]
        assert storage_utils._USE_SKYIGNORE_HINT in mock_logger.warning.call_args[
            0][0]


def test_get_excluded_files_with_negation(basic_git_repo):
    """Test negation patterns in .gitignore."""
    temp_dir = basic_git_repo

    # Create .gitignore with negation pattern
    with open(os.path.join(temp_dir, '.gitignore'), 'w') as f:
        f.write("""
*.txt
!important.txt
""")

    # Create files
    for filename in ['test.txt', 'data.txt', 'important.txt']:
        with open(os.path.join(temp_dir, filename), 'w') as fh:
            fh.write('content')

    # Check excluded files
    excluded_files = storage_utils.get_excluded_files_from_gitignore(temp_dir)
    norm_excluded_files = [os.path.normpath(f) for f in excluded_files]

    # test.txt and data.txt should be ignored, but not important.txt
    assert 'test.txt' in norm_excluded_files
    assert 'data.txt' in norm_excluded_files
    assert 'important.txt' not in norm_excluded_files


def test_get_excluded_files_from_subdirectory(basic_git_repo):
    """Test exclusion from a subdirectory with its own .gitignore."""
    temp_dir = basic_git_repo

    # Create subdir with its own .gitignore
    subdir = os.path.join(temp_dir, 'subdir')
    os.makedirs(subdir)
    with open(os.path.join(subdir, '.gitignore'), 'w') as f:
        f.write('file.txt\n')

    # Create the file that should be ignored
    with open(os.path.join(subdir, 'file.txt'), 'w') as f:
        f.write('test content')

    # Call get_excluded_files_from_gitignore on the subdir
    excluded_files = storage_utils.get_excluded_files_from_gitignore(subdir)
    assert 'file.txt' in [os.path.normpath(f) for f in excluded_files]


def test_empty_gitignore_file(basic_git_repo):
    """Test that empty .gitignore files don't cause issues."""
    temp_dir = basic_git_repo

    # Create empty .gitignore
    with open(os.path.join(temp_dir, '.gitignore'), 'w') as f:
        f.write('')  # Empty file

    # Create some files
    with open(os.path.join(temp_dir, 'test.txt'), 'w') as f:
        f.write('test content')

    # Empty .gitignore should not exclude any files
    excluded_files = storage_utils.get_excluded_files_from_gitignore(temp_dir)
    assert not excluded_files, f"Expected no excluded files, got {excluded_files}"


def test_get_excluded_files_with_nested_gitignores(basic_git_repo):
    """Test handling of nested directories with multiple .gitignore files."""
    temp_dir = basic_git_repo

    # Helper function to create file with content
    def create_file(path, content='content'):
        with open(path, 'w') as f:
            f.write(content)

    # Create root .gitignore
    create_file(os.path.join(temp_dir, '.gitignore'), '*.log\n')

    # Create nested directory structure with different .gitignore files
    level1 = os.path.join(temp_dir, 'level1')
    level2 = os.path.join(level1, 'level2')
    os.makedirs(level1)
    os.makedirs(level2)

    # Create .gitignore files at each level
    create_file(os.path.join(level1, '.gitignore'), '*.tmp\n')
    create_file(os.path.join(level2, '.gitignore'), '*.dat\n')

    # Create test files at each level
    create_file(os.path.join(temp_dir, 'root.log'), 'root log')
    create_file(os.path.join(temp_dir, 'root.tmp'), 'root tmp')

    create_file(os.path.join(level1, 'level1.log'), 'level1 log')
    create_file(os.path.join(level1, 'level1.tmp'), 'level1 tmp')
    create_file(os.path.join(level1, 'level1.dat'), 'level1 dat')

    create_file(os.path.join(level2, 'level2.log'), 'level2 log')
    create_file(os.path.join(level2, 'level2.tmp'), 'level2 tmp')
    create_file(os.path.join(level2, 'level2.dat'), 'level2 dat')

    # Test from root directory
    excluded_files = storage_utils.get_excluded_files_from_gitignore(temp_dir)
    norm_excluded_files = [os.path.normpath(f) for f in excluded_files]

    # All .log files should be excluded via root gitignore
    assert 'root.log' in norm_excluded_files
    assert os.path.join('level1', 'level1.log') in norm_excluded_files
    assert os.path.join('level1', 'level2', 'level2.log') in norm_excluded_files

    # All .tmp files should be excluded via level1 gitignore
    assert 'root.tmp' not in norm_excluded_files  # Not excluded at root level
    assert os.path.join('level1', 'level1.tmp') in norm_excluded_files
    assert os.path.join('level1', 'level2', 'level2.tmp') in norm_excluded_files

    # All .dat files should be excluded via level2 gitignore
    assert os.path.join(
        'level1',
        'level1.dat') not in norm_excluded_files  # Not excluded at level1
    assert os.path.join('level1', 'level2', 'level2.dat') in norm_excluded_files

    # Test from level1 directory
    excluded_files = storage_utils.get_excluded_files_from_gitignore(level1)
    norm_excluded_files = [os.path.normpath(f) for f in excluded_files]

    # Both .tmp and .log files should be excluded
    assert 'level1.log' in norm_excluded_files  # From parent .gitignore
    assert 'level1.tmp' in norm_excluded_files  # From level1 .gitignore
    assert os.path.join(
        'level2', 'level2.dat') in norm_excluded_files  # From level2 .gitignore


def test_complex_negation_patterns(basic_git_repo):
    """Test complex negation patterns in .gitignore, including directory-specific patterns."""
    temp_dir = basic_git_repo

    # Helper function to create file with content
    def create_file(path, content='content'):
        with open(path, 'w') as f:
            f.write(content)

    # Create directory structure
    src_dir = os.path.join(temp_dir, 'src')
    test_dir = os.path.join(src_dir, 'test')
    docs_dir = os.path.join(temp_dir, 'docs')

    for d in [src_dir, test_dir, docs_dir]:
        os.makedirs(d)

    # Create .gitignore with complex negation patterns
    create_file(
        os.path.join(temp_dir, '.gitignore'), """
# Ignore all .txt files
*.txt

# But not in the docs directory
!docs/*.txt

# Ignore all files in src directory
src/*

# But not .py files in src
!src/*.py

# Except for test_*.py files
src/test_*.py

# But allow specific test files
!src/test_important.py
""")

    # Create various files to test patterns
    files_to_create = [
        # Root dir files
        os.path.join(temp_dir, 'readme.txt'),
        os.path.join(temp_dir, 'config.py'),

        # docs dir files
        os.path.join(docs_dir, 'manual.txt'),
        os.path.join(docs_dir, 'guide.md'),

        # src dir files
        os.path.join(src_dir, 'main.py'),
        os.path.join(src_dir, 'utils.py'),
        os.path.join(src_dir, 'test_main.py'),
        os.path.join(src_dir, 'test_important.py'),
        os.path.join(src_dir, 'data.txt'),

        # src/test dir files
        os.path.join(test_dir, 'test_utils.py'),
        os.path.join(test_dir, 'fixture.txt'),
    ]

    for f in files_to_create:
        create_file(f)

    # Check excluded files
    excluded_files = storage_utils.get_excluded_files_from_gitignore(temp_dir)
    norm_excluded_files = [os.path.normpath(f) for f in excluded_files]

    # Files that should be excluded (based on actual git behavior)
    should_exclude = [
        'readme.txt',  # *.txt
        os.path.join('src', 'data.txt'),  # src/* and *.txt
        os.path.join('src', 'test_main.py'),  # src/test_*.py
    ]

    # Files that should NOT be excluded
    should_not_exclude = [
        'config.py',  # Not matched by any pattern
        os.path.join('docs', 'manual.txt'),  # !docs/*.txt
        os.path.join('docs', 'guide.md'),  # Not matched by any pattern
        os.path.join('src', 'main.py'),  # !src/*.py
        os.path.join('src', 'utils.py'),  # !src/*.py
        os.path.join('src', 'test_important.py'),  # !src/test_important.py
    ]

    # Assert all files that should be excluded are in the list
    for f in should_exclude:
        assert f in norm_excluded_files, f"Expected {f} to be excluded"

    # Assert all files that should not be excluded are not in the list
    for f in should_not_exclude:
        assert f not in norm_excluded_files, f"Expected {f} not to be excluded"

    # Check the src/test directory
    # Git might represent it either as individual files or as a directory pattern
    is_test_dir_excluded = False

    # Option 1: The test directory is excluded as a wildcard pattern
    test_dir_patterns = [
        os.path.join('src', 'test', '*'),
        os.path.join('src', 'test')
    ]
    if any(pattern in norm_excluded_files for pattern in test_dir_patterns):
        is_test_dir_excluded = True

    # Option 2: Individual files within the test directory are excluded
    elif (os.path.join('src', 'test', 'fixture.txt') in norm_excluded_files and
          os.path.join('src', 'test', 'test_utils.py') in norm_excluded_files):
        is_test_dir_excluded = True

    assert is_test_dir_excluded, "Expected src/test directory contents to be excluded"


def test_get_excluded_files_for_file():
    with pytest.raises(ValueError):
        storage_utils.get_excluded_files(
            'tests/unit_tests/sky/storage/test_storage_utils.py')


def test_get_excluded_files_for_non_existent_dir():
    with pytest.raises(ValueError):
        storage_utils.get_excluded_files('tests/non_existent_dir')


# Server-held user content: git must not run on it (it executes the repo's
# own core.fsmonitor), and every git call disables fsmonitor.

_requires_git = pytest.mark.skipif(shutil.which('git') is None,
                                   reason='git is not installed')


def _git(*args):
    # Ignore the developer's global config (gpgsign, hooksPath, ...).
    env = dict(os.environ,
               GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM='1')
    subprocess.run([
        'git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c',
        'protocol.file.allow=always', *args
    ],
                   check=True,
                   capture_output=True,
                   env=env)


def _write(path, content='x'):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(content)


def _plant_fsmonitor(git_dir_or_repo, marker):
    _git('-C', str(git_dir_or_repo), 'config', 'core.fsmonitor',
         f'touch {marker}; false')


def _add_ignored_files(repo):
    _write(os.path.join(repo, '.gitignore'), 'ignored.txt\n')
    _write(os.path.join(repo, 'ignored.txt'))
    _write(os.path.join(repo, 'keep.txt'))


def _make_repo(repo, marker):
    """A repo whose .git/config runs `touch marker` via core.fsmonitor."""
    os.makedirs(repo)
    _git('init', '-q', repo)
    _plant_fsmonitor(repo, marker)
    _add_ignored_files(repo)
    return repo


def _make_bare_layout(repo, marker):
    """The git dir is the directory itself; no `.git` anywhere."""
    _git('init', '-q', '--bare', repo)
    _git('-C', repo, 'config', 'core.bare', 'false')
    _git('-C', repo, 'config', 'core.worktree', '.')
    _plant_fsmonitor(repo, marker)
    _add_ignored_files(repo)
    return repo


def _make_gitfile_layout(repo, elsewhere, marker):
    """`.git` is a file pointing at a git dir outside the tree."""
    _git('init', '-q', elsewhere)
    _plant_fsmonitor(elsewhere, marker)
    os.makedirs(repo)
    _write(os.path.join(repo, '.git'),
           f'gitdir: {os.path.join(elsewhere, ".git")}\n')
    _add_ignored_files(repo)
    return repo


@pytest.fixture
def server_env(monkeypatch):
    """Returns a setter for (in API server process, containment enforced)."""

    def _set(in_server: bool, enforce: Optional[str] = '1'):
        if in_server:
            monkeypatch.setenv(constants.ENV_VAR_IS_SKYPILOT_SERVER, 'true')
        else:
            monkeypatch.delenv(constants.ENV_VAR_IS_SKYPILOT_SERVER,
                               raising=False)
        if enforce is None:
            monkeypatch.delenv(constants.ENV_VAR_ENFORCE_MOUNT_CONTAINMENT,
                               raising=False)
        else:
            monkeypatch.setenv(constants.ENV_VAR_ENFORCE_MOUNT_CONTAINMENT,
                               enforce)

    monkeypatch.delenv(constants.ENV_VAR_IS_SKYPILOT_SERVER, raising=False)
    monkeypatch.delenv(constants.ENV_VAR_ENFORCE_MOUNT_CONTAINMENT,
                       raising=False)
    return _set


@pytest.fixture
def fake_roots(monkeypatch):
    """Points the blob backend's staging roots at the given paths."""

    def _set(*roots, fm_tmp='/nonexistent-fm-tmp', download_base=None):
        backend = mock.MagicMock()
        backend.local_disk_roots.return_value = {
            f'r{i}': str(r) for i, r in enumerate(roots)
        }
        backend.file_mounts_tmp_dir.return_value = fm_tmp
        backend.download_tmp_base_dir.return_value = download_base
        monkeypatch.setattr(storage_utils.bs, 'get_blob_storage',
                            lambda: backend)

    return _set


@_requires_git
@pytest.mark.parametrize('layout', ['dotgit_dir', 'bare', 'dotgit_file'])
@pytest.mark.parametrize('enforce', ['1', None], ids=['set', 'unset'])
def test_server_enforced_skips_git(tmp_path, server_env, layout, enforce):
    # An unset enforce var must count as enforced (fail closed).
    server_env(in_server=True, enforce=enforce)
    marker = tmp_path / 'marker'
    repo = str(tmp_path / 'repo')
    if layout == 'dotgit_dir':
        _make_repo(repo, marker)
    elif layout == 'bare':
        _make_bare_layout(repo, marker)
    else:
        _make_gitfile_layout(repo, str(tmp_path / 'elsewhere'), marker)

    excluded = storage_utils.get_excluded_files(repo)

    assert not marker.exists()
    # git did not run at all (not merely with fsmonitor off).
    assert 'ignored.txt' not in excluded


@_requires_git
@pytest.mark.parametrize('root_kind', ['disk', 'fm_tmp', 'download_base'])
def test_server_exempt_skips_git_under_staging_root(tmp_path, server_env,
                                                    fake_roots, root_kind):
    server_env(in_server=True, enforce='0')
    root = tmp_path / root_kind
    if root_kind == 'disk':
        fake_roots(root)
    elif root_kind == 'fm_tmp':
        fake_roots(fm_tmp=str(root))
    else:
        fake_roots(download_base=str(root))
    marker = tmp_path / 'marker'
    repo = _make_repo(str(root / 'alice' / 'repo'), marker)

    excluded = storage_utils.get_excluded_files(repo)

    assert not marker.exists()
    assert 'ignored.txt' not in excluded


@_requires_git
def test_server_exempt_runs_git_outside_staging_roots(tmp_path, server_env,
                                                      fake_roots):
    # A local server syncs the user's real workdir: .gitignore still applies.
    server_env(in_server=True, enforce='0')
    fake_roots(tmp_path / 'clients')
    repo = str(tmp_path / 'home' / 'proj')
    os.makedirs(repo)
    _git('init', '-q', repo)
    _write(os.path.join(repo, '.gitignore'), 'data/\n')
    _write(os.path.join(repo, 'data', 'big.bin'))
    _write(os.path.join(repo, 'main.py'))

    excluded = storage_utils.get_excluded_files(repo)

    assert [os.path.normpath(p) for p in excluded] == ['data']


@_requires_git
def test_server_exempt_staging_roots_resolve_symlinks(tmp_path, server_env,
                                                      fake_roots):
    server_env(in_server=True, enforce='0')
    real_root = tmp_path / 'real_root'
    link_root = tmp_path / 'link_root'
    outside = tmp_path / 'outside'
    real_root.mkdir()
    link_root.symlink_to(real_root)
    marker = tmp_path / 'marker'

    # Root given through a symlink, path given by its real location.
    fake_roots(link_root)
    in_root = _make_repo(str(real_root / 'a'), marker)
    assert 'ignored.txt' not in storage_utils.get_excluded_files(in_root)

    # Root given by its real location, path given through a symlink.
    fake_roots(real_root)
    assert 'ignored.txt' not in storage_utils.get_excluded_files(
        str(link_root / 'a'))
    assert not marker.exists()

    # A path inside the root that is a symlink to a tree outside it is not
    # staged: git runs (fsmonitor disabled).
    _make_repo(str(outside / 'b'), marker)
    os.symlink(outside / 'b', real_root / 'escape')
    assert 'ignored.txt' in storage_utils.get_excluded_files(
        str(real_root / 'escape'))
    assert not marker.exists()


@_requires_git
def test_client_git_runs_with_fsmonitor_disabled(tmp_path, server_env):
    server_env(in_server=False)
    root_marker = tmp_path / 'root_marker'
    sub_marker = tmp_path / 'sub_marker'
    repo = str(tmp_path / 'repo')
    os.makedirs(repo)
    _git('init', '-q', repo)
    _add_ignored_files(repo)
    sub = os.path.join(repo, 'submod')
    os.makedirs(sub)
    _git('init', '-q', sub)
    _write(os.path.join(sub, '.gitignore'), 'sub_ignored.txt\n')
    _write(os.path.join(sub, 'sub_ignored.txt'))
    _write(os.path.join(sub, 'sub.py'))
    _git('-C', sub, 'add', '.')
    _git('-C', sub, 'commit', '-q', '-m', 'init')
    _git('-C', repo, 'submodule', 'add', '-q', './submod')
    # Plant after setup: the setup's own git calls would run them.
    _plant_fsmonitor(repo, root_marker)
    _plant_fsmonitor(sub, sub_marker)

    excluded = [
        os.path.normpath(p) for p in storage_utils.get_excluded_files(repo)
    ]

    assert not root_marker.exists()
    assert not sub_marker.exists()
    # git still ran on the client: exclusions apply, submodule included.
    assert 'ignored.txt' in excluded
    assert os.path.join('submod', 'sub_ignored.txt') in excluded


def test_server_enforced_skips_skyignore(tmp_path, server_env):
    server_env(in_server=True, enforce='1')
    repo = str(tmp_path / 'repo')
    _write(os.path.join(repo, constants.SKY_IGNORE_FILE), 'ignored.txt\n')
    _write(os.path.join(repo, 'ignored.txt'))

    assert storage_utils.get_excluded_files(repo) == []


@_requires_git
def test_server_zip_skips_git(tmp_path, server_env):
    server_env(in_server=True, enforce='1')
    marker = tmp_path / 'marker'
    repo = _make_repo(str(tmp_path / 'logs'), marker)
    zip_path = tmp_path / 'out.zip'

    storage_utils.zip_files_and_folders([repo], zip_path)

    assert not marker.exists()
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
    assert any(n.endswith('logs/ignored.txt') for n in names), names


@_requires_git
def test_server_task_keeps_client_git_commit(tmp_path, server_env):
    server_env(in_server=True, enforce='1')
    other = str(tmp_path / 'server_repo')
    _git('init', '-q', other)
    _write(os.path.join(other, 'f'))
    _git('-C', other, 'add', '.')
    _git('-C', other, 'commit', '-q', '-m', 'init')
    workdir = str(tmp_path / 'workdir')
    os.makedirs(workdir)
    _write(os.path.join(workdir, '.git'),
           f'gitdir: {os.path.join(other, ".git")}\n')

    task = task_lib.Task(run='echo hi')
    task._metadata['git_commit'] = 'client-sent-sha'  # pylint: disable=protected-access
    task.workdir = workdir
    task.expand_and_validate_workdir()

    assert task.metadata['git_commit'] == 'client-sent-sha'


@_requires_git
def test_local_server_task_reads_workdir_git_commit(tmp_path, server_env,
                                                    fake_roots):
    # Exempt (local) server, real workdir outside the staging roots.
    server_env(in_server=True, enforce='0')
    fake_roots(tmp_path / 'clients')
    workdir = str(tmp_path / 'proj')
    _git('init', '-q', workdir)
    _write(os.path.join(workdir, 'f'))
    _git('-C', workdir, 'add', '.')
    _git('-C', workdir, 'commit', '-q', '-m', 'init')
    sha = subprocess.run(['git', '-C', workdir, 'rev-parse', 'HEAD'],
                         check=True,
                         capture_output=True,
                         text=True).stdout.strip()

    task = task_lib.Task(run='echo hi')
    task.workdir = workdir
    task.expand_and_validate_workdir()

    assert task.metadata['git_commit'] == sha
