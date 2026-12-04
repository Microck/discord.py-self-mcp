"""Lexical path rules shared by the upload helpers and the command-line client.

Deliberately free of third-party imports: ``scripts/dcli.py`` ships in the npm
package separately from the Python one, so validating a path string must not
require ``discord.py`` to be importable.

The path functions are chosen explicitly from ``ntpath`` or ``posixpath`` rather
than taken from ``os.path``, which is bound to the host at import. That keeps the
Windows rules meaningful on a Linux checkout, where the CI runs, instead of
silently evaluating them with the wrong separator.
"""

import ntpath
import os
import posixpath

ON_WINDOWS = os.name == "nt"

# The host's path flavour. One binding selects every host-dependent behaviour
# (``isabs``, ``basename``), so a test can evaluate the rules for the other
# platform by replacing it together with ON_WINDOWS.
_pathmod = ntpath if ON_WINDOWS else posixpath


def _is_within(path: str, root: str) -> bool:
    """Compare canonical local paths without folding case-sensitive directory names."""
    if path == root:
        return True
    return path.startswith(root.rstrip(_pathmod.sep) + _pathmod.sep)


def _is_unc_path(path: str) -> bool:
    """Windows treats mixed leading separator pairs as UNC paths too."""
    return ON_WINDOWS and len(path) >= 2 and path[0] in "/\\" and path[1] in "/\\"


def _win32_namespace_error(path: str) -> str | None:
    """Refuse the Win32 file-namespace forms that are not plain server paths.

    ``\\\\?\\`` suppresses normalisation and ``\\\\.\\`` names a device. Neither is
    something a caller needs in order to upload a report, and both change how the
    checks below read the path, so they are refused rather than reasoned about.
    """
    # the prefix is the third character whatever the slash flavour, so the shape is
    # judged on one spelling
    if path[2:3] in ("?", "."):
        return (
            f"Path {path} uses a Windows file-namespace prefix that cannot be "
            "checked against UPLOAD_DIRS. Use a plain path such as "
            "C:\\uploads\\file.png"
        )
    return None


def _drive_relative_error(path: str) -> str | None:
    """Refuse Windows paths whose meaning depends on the current drive.

    ``\\notes.txt`` is anchored to a drive without naming one and ``D:notes.txt``
    names a drive without being rooted. ``isabs()`` accepts the first and rejects
    the second, and both resolve against whichever drive the process happens to be
    on, so neither can be confined to UPLOAD_DIRS meaningfully.
    """
    drive, rest = ntpath.splitdrive(path)
    rooted = rest[:1] in ("/", "\\")
    if (drive or rooted) and not (drive and rooted):
        return (
            f"Path {path!r} is not fully qualified; give a full path such as "
            "C:\\uploads\\file.png"
        )
    return None


def path_qualification_error(path: str) -> str | None:
    """Reject a path whose meaning depends on state the reader does not share.

    This is the rule the CLI applies before prepending its own working directory: a
    Windows path anchored to a drive without naming one, or using a file-namespace
    prefix, stays ambiguous however much is prepended to it.
    """
    if not ON_WINDOWS:
        return None
    if _is_unc_path(path):
        return _win32_namespace_error(path) or "Network share paths cannot be used for uploads."
    return _drive_relative_error(path)


def path_shape_error(path: str) -> str | None:
    """Reject spellings that are empty, relative or ambiguous on this platform.

    Used by the surfaces that read the file, where the path must already be
    absolute. The CLI applies :func:`path_qualification_error` instead, because
    resolving a relative path against its own working directory is the point there.
    """
    if not path:
        return "file_paths contains an empty path"
    error = path_qualification_error(path)
    if error:
        return error
    if not _pathmod.isabs(path):
        return f"file_paths must be absolute, got: {path}"
    return None


def display_name(path: str) -> str:
    """The attachment name for a caller path: its last component, as spelled.

    Only this platform's separators end a component. Backslash is an ordinary
    character in a POSIX filename, so stripping it would turn a file called
    ``notes\\2026`` into one called ``2026``. Windows accepts both flavours, so
    there both are trimmed.
    """
    trailing = _pathmod.sep + (_pathmod.altsep or "")
    return _pathmod.basename(path.rstrip(trailing))
