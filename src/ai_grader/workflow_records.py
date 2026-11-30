"""
What AI Grader wrote last, so the workflow can tell what changed since.

grader\\workflow_record.json (private, never sent to a model) holds:

- preparation: a fingerprint of submissions\\ when the submissions were
  anonymized, so a renamed or added folder is noticed before grading;
- rubric: the grading specification written last, the fingerprints of the
  rubric files it was made from, and the fingerprint of the reviewed
  specification installed, so edits are noticed by content, not file times
  (files extracted from a ZIP keep the ZIP's times);
- results: what the results files said when AI Grader wrote them, so your
  edits in the detailed file are noticed;
- settings: project settings such as out_of (grades reported out of 100).

A project without a record (prepared or specified by an earlier version)
falls back to file counts and file times.
"""

import hashlib
import json
import os
from pathlib import Path


RECORD_FILENAME = "workflow_record.json"


def record_path(project_path):
    return Path(project_path) / "grader" / RECORD_FILENAME


def read_record(project_path):
    path = record_path(project_path)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def update_record(project_path, **sections):
    """Replace the given sections of the record (written atomically)."""
    record = read_record(project_path)
    record.update(sections)
    path = record_path(project_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n",
                         encoding="utf-8")
    os.replace(temporary, path)
    return record


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def submissions_fingerprint(project_path):
    """Every file under submissions\\: relative path and size (not contents)."""
    root = Path(project_path) / "submissions"
    if not root.is_dir():
        return None
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file():
            relative = path.relative_to(root).as_posix()
            digest.update(f"{relative}\0{path.stat().st_size}\n".encode("utf-8"))
    return digest.hexdigest()


def sources_fingerprints(project_path, relative_paths):
    """{relative path: sha256 or None if missing} for the given files."""
    project_path = Path(project_path)
    result = {}
    for relative in relative_paths:
        path = project_path / relative
        result[Path(relative).as_posix()] = file_sha256(path) if path.is_file() else None
    return result


def settings(project_path):
    return dict(read_record(project_path).get("settings") or {})


def save_setting(project_path, key, value):
    current = settings(project_path)
    if value is None:
        current.pop(key, None)
    else:
        current[key] = value
    update_record(project_path, settings=current)
    return current
