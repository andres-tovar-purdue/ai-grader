"""
Take in the reviewer's corrections as a ZIP dropped in the project folder.

The reviewer (for example Claude) returns the corrected rubric files in a
ZIP with the same layout as the review package: grader\\grading_spec_reviewed.json
and, optionally, the corrected Markdown drafts and course policy. The
instructor drops the ZIP at the top of projects\\NAME\\ and runs continue;
AI Grader extracts only those known files (never anything else), keeps a
copy of each file it replaces in grader\\history\\, and moves the ZIP into
grader\\reviewed_packages\\ so it is used once.
"""

import os
import shutil
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath


REVIEWED_SPEC = "grader/grading_spec_reviewed.json"
ALLOWED = (
    REVIEWED_SPEC,
    "rubric/instructor_rubric.md",
    "rubric/grading_policy.md",
    "reference/reference_solution.md",
    "project/project_instructions.md",
)
PACKAGES_FOLDER = "reviewed_packages"
HISTORY_FOLDER = "history"


class ReviewedPackageError(Exception):
    """The ZIP looked like a reviewed package but can't be used; nothing changed."""


def _members(archive):
    """{allowed relative path: ZipInfo}, ignoring one shared top folder."""
    infos = [info for info in archive.infolist()
             if not info.is_dir() and not info.filename.startswith("__MACOSX/")]
    names = [PurePosixPath(info.filename.replace("\\", "/")) for info in infos]
    tops = {name.parts[0] for name in names if len(name.parts) > 1}
    strip = (len(tops) == 1 and all(len(name.parts) > 1 for name in names)
             and next(iter(tops)) not in ("grader", "rubric", "reference", "project"))
    members = {}
    for info, name in zip(infos, names):
        parts = name.parts[1:] if strip else name.parts
        relative = "/".join(parts)
        if relative in ALLOWED:
            members[relative] = info
    return members


def reviewed_packages(project_path, new_only=True):
    """
    ZIPs at the top of the project folder that hold a reviewed specification.
    new_only: skip a ZIP whose reviewed specification is the one already in
    grader\\ (for example a ZIP extracted by hand before), so it is not
    installed twice.
    """
    project_path = Path(project_path)
    current = project_path / REVIEWED_SPEC
    current_bytes = current.read_bytes() if new_only and current.is_file() else None
    found = []
    for path in sorted(project_path.glob("*.zip")):
        try:
            with zipfile.ZipFile(path) as archive:
                members = _members(archive)
                if REVIEWED_SPEC not in members:
                    continue
                if current_bytes is not None and archive.read(members[REVIEWED_SPEC]) \
                        == current_bytes:
                    continue
                found.append(path)
        except (zipfile.BadZipFile, OSError):
            continue
    return found


def install_reviewed_package(project_path, zip_path):
    """
    Extract the known files from a reviewed package. Returns the relative
    paths written. Raises ReviewedPackageError (nothing changed) if the ZIP
    can't be read or is password-protected.
    """
    project_path = Path(project_path)
    zip_path = Path(zip_path)
    try:
        with zipfile.ZipFile(zip_path) as archive:
            members = _members(archive)
            if REVIEWED_SPEC not in members:
                raise ReviewedPackageError(f"{zip_path.name} holds no {REVIEWED_SPEC}.")
            if any(info.flag_bits & 0x1 for info in members.values()):
                raise ReviewedPackageError(f"{zip_path.name} is password-protected.")
            contents = {relative: archive.read(info) for relative, info in members.items()}
    except (zipfile.BadZipFile, OSError) as error:
        raise ReviewedPackageError(f"{zip_path.name} can't be read ({error}).") from None

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    history = project_path / "grader" / HISTORY_FOLDER / f"before_{zip_path.stem}_{stamp}"
    written = []
    for relative in ALLOWED:
        if relative not in contents:
            continue
        target = project_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file():
            if target.read_bytes() == contents[relative]:
                continue
            backup = history / relative
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup)
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_bytes(contents[relative])
        os.replace(temporary, target)
        written.append(relative)

    packages = project_path / "grader" / PACKAGES_FOLDER
    packages.mkdir(parents=True, exist_ok=True)
    destination = packages / zip_path.name
    if destination.exists():
        destination = packages / f"{zip_path.stem}_{stamp}{zip_path.suffix}"
    os.replace(zip_path, destination)
    return written
