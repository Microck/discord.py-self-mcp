"""Tests for the lexical path rules.

These rules are pure string judgements, so they can be evaluated for either
platform from either host. A fixture replaces both the platform flag and the path
module the rules use, because patching only the flag would leave ``isabs`` bound to
the host and the assertions would mean different things on the CI runner than on a
Windows machine.
"""

import ntpath
import os
import pathlib
import posixpath

import pytest

from discord_py_self_mcp import path_rules


def use_platform(monkeypatch, *, windows):
    """Make the rules evaluate paths as one platform would."""
    monkeypatch.setattr(path_rules, "ON_WINDOWS", windows)
    monkeypatch.setattr(path_rules, "_pathmod", ntpath if windows else posixpath)


@pytest.fixture
def as_windows(monkeypatch):
    use_platform(monkeypatch, windows=True)


@pytest.fixture
def as_posix(monkeypatch):
    use_platform(monkeypatch, windows=False)


class TestWindowsQualification:
    @pytest.mark.parametrize(
        "path",
        [
            "\\notes.txt",  # anchored to a drive, but which one?
            "D:notes.txt",  # names a drive, but is not rooted on it
            "/notes.txt",  # rooted, drive unnamed
        ],
    )
    def test_drive_relative_paths_are_refused(self, as_windows, path):
        error = path_rules.path_shape_error(path)
        assert error is not None
        assert "not fully qualified" in error

    @pytest.mark.parametrize(
        "path",
        [
            r"\\?\C:\uploads\f.txt",
            r"\\.\NUL",
            r"//?/C:/uploads/f.txt",  # same namespace, other slash flavour
            r"//./NUL",
            r"\/?\C:\uploads\f.txt",  # mixed leading pair, same namespace
        ],
    )
    def test_file_namespace_prefixes_are_refused(self, as_windows, path):
        error = path_rules.path_shape_error(path)
        assert error is not None
        assert "namespace prefix" in error

    def test_a_plain_windows_path_is_accepted(self, as_windows):
        assert path_rules.path_shape_error(r"C:\uploads\f.txt") is None

    def test_qualification_alone_still_allows_a_relative_path(self, as_windows):
        # the CLI resolves relative paths against its own working directory, so it
        # must not inherit the "must be absolute" rule
        assert path_rules.path_qualification_error("notes.txt") is None

    def test_posix_is_unaffected_by_the_windows_rules(self, as_posix):
        assert path_rules.path_shape_error("/uploads/f.txt") is None
        assert path_rules.path_shape_error("notes.txt").startswith(
            "file_paths must be absolute"
        )

    def test_empty_path_is_reported(self):
        assert path_rules.path_shape_error("") == "file_paths contains an empty path"


class TestNetworkShareRefusal:
    @pytest.mark.parametrize(
        "path",
        [
            r"\\fileserv\reports\f.txt",
            r"//fileserv/reports/f.txt",
            r"\/fileserv\reports\f.txt",
            r"/\fileserv/reports/f.txt",
        ],
    )
    def test_every_windows_share_spelling_is_refused(self, as_windows, path):
        assert "Network share" in path_rules.path_shape_error(path)

    def test_posix_does_not_treat_a_pair_as_unc(self, as_posix):
        assert path_rules.path_shape_error("//fileserv/reports/f.txt") is None


class TestDisplayNames:
    def test_posix_keeps_a_backslash_in_the_name(self, as_posix):
        # backslash is an ordinary character in a POSIX filename
        assert path_rules.display_name("/uploads/notes\\2026") == "notes\\2026"
        assert path_rules.display_name("/uploads/notes.txt/") == "notes.txt"
        # a name that ends in a backslash: trimming it would misreport the bytes
        assert path_rules.display_name("/uploads/notes\\") == "notes\\"

    def test_windows_trims_both_separators(self, as_windows):
        assert path_rules.display_name(r"C:\uploads\notes.txt") == "notes.txt"
        assert path_rules.display_name("C:\\uploads\\notes.txt\\\\") == "notes.txt"
        assert path_rules.display_name("C:/uploads/notes.txt") == "notes.txt"


class TestContainment:
    def test_a_root_that_ends_in_a_separator_still_matches(self, as_posix):
        assert path_rules._is_within("/uploads/a/f.txt", "/uploads/")
        assert path_rules._is_within("/uploads", "/uploads")

    def test_a_sibling_prefix_is_not_inside(self, as_posix):
        assert not path_rules._is_within("/uploads-private/f.txt", "/uploads")

    def test_the_filesystem_root_matches_its_children(self, as_posix):
        assert path_rules._is_within("/etc/passwd", "/")

    def test_windows_case_distinct_directories_are_not_the_same_root(self, as_windows):
        assert path_rules._is_within(r"C:\Uploads\a.txt", r"C:\Uploads")
        assert not path_rules._is_within(r"C:\uploads\a.txt", r"C:\Uploads")


class TestNoThirdPartyImports:
    def test_the_cli_can_use_these_rules_without_discord(self):
        # scripts/dcli.py ships in the npm package separately from the Python one,
        # so importing this module must not pull in discord.py
        import sys

        source = pathlib.Path(path_rules.__file__).read_text(encoding="utf-8")
        imported = {
            line.split()[1]
            for line in source.splitlines()
            if line.startswith("import ") and len(line.split()) > 1
        }
        assert imported <= set(sys.stdlib_module_names), imported

    def test_the_cli_validates_paths_without_importing_discord(self, tmp_path):
        # the real failure mode: a newer CLI script paired with a Python package
        # that cannot import discord.py. Validating a path, and every command that
        # does not send a file, must still work
        import subprocess
        import sys

        blocker = tmp_path / "discord.py"
        blocker.write_text("raise ImportError('discord.py is not installed')\n")
        root = pathlib.Path(path_rules.__file__).resolve().parents[1]

        result = subprocess.run(
            [sys.executable, "-c", (
                "from pathlib import Path\n"
                "from scripts.dcli import absolutise_upload_path\n"
                "assert absolutise_upload_path('report.txt') == str(Path.cwd() / 'report.txt')\n"
            )],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(map(str, (tmp_path, root)))},
        )
        assert result.returncode == 0, result.stderr


class TestWindowsRulesDoNotFollowTheHost:
    """The Windows rules stay Windows-shaped whatever the host module is.

    ``_pathmod`` exists so host-dependent behaviour (``isabs``, ``basename``) can
    be switched. The Windows-only rules must not read it, because on the Linux
    runner they are reached only when something has asked for Windows behaviour,
    and there the host module is the wrong one to consult.
    """

    @pytest.fixture
    def windows_on_posix_module(self, monkeypatch):
        monkeypatch.setattr(path_rules, "ON_WINDOWS", True)
        monkeypatch.setattr(path_rules, "_pathmod", posixpath)

    @pytest.mark.parametrize("path", ["\\notes.txt", "D:notes.txt", "/notes.txt"])
    def test_drive_relative_paths_are_still_refused(
        self, windows_on_posix_module, path
    ):
        error = path_rules.path_shape_error(path)
        assert error is not None
        assert "not fully qualified" in error

    def test_a_qualified_windows_path_passes_the_windows_rules(
        self, windows_on_posix_module
    ):
        # isabs is deliberately host-switchable, so only the Windows-only rules are
        # in scope here: a fully qualified path must not be refused as ambiguous
        assert (
            path_rules.path_qualification_error(r"C:\uploads\f.txt") is None
        )
