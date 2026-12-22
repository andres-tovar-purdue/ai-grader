r"""
The feedback ZIP for Brightspace's "Add Feedback Files".

Brightspace (Assignments > the assignment > Add Feedback Files) takes a ZIP
"in the same format that it was downloaded": one folder per submission,
named exactly as in the download. AI Grader writes

    results\NAME_brightspace_feedback.zip
        <the student's newest submission folder>\Feedback - <assignment>.txt

with each student's comment from results\NAME_grades_summary.csv (the same
text as the summary's Comment column), every time the results files are
written. The folder names come from the private student map (or from
submissions\), never from a model. AI Grader never uploads anything: the
instructor uploads the ZIP, checks it and publishes in Brightspace.
"""

import csv
import io
import json
import os
import re
import zipfile
from datetime import datetime
from pathlib import Path

from ai_grader.workflow_records import file_sha256, read_record, update_record


ZIP_SUFFIX = "_brightspace_feedback.zip"
RECORD_SECTION = "feedback"
DEFAULT_FILE_NAME = "Feedback.txt"
_DOWNLOAD_SUFFIX = re.compile(r"\s+Download\s+[A-Z][a-z]{2}\s+\d{1,2},\s+\d{4}.*$")
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def feedback_zip_path(project_path):
    project_path = Path(project_path)
    return project_path / "results" / f"{project_path.name}{ZIP_SUFFIX}"


def repaired_name(name):
    """
    A folder name as Brightspace wrote it. A ZIP may store UTF-8 names without
    the UTF-8 flag; Python then reads them as cp437 ("José" becomes "Jos├⌐"
    when the download is extracted). Undo that, so the feedback ZIP (written
    with the UTF-8 flag) carries Brightspace's name. Other names are kept.
    """
    try:
        fixed = name.encode("cp437").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return name
    return fixed


def file_name_for(assignment):
    """'Feedback - Project 5 - MoTeC.txt', safe as a Windows file name."""
    cleaned = _UNSAFE.sub(" ", assignment or "")
    cleaned = " ".join(cleaned.split()).strip(" .")
    return f"Feedback - {cleaned}.txt" if cleaned else DEFAULT_FILE_NAME


def assignment_name(project_path):
    """'Project 5 - MoTeC' from the Brightspace download ZIP's name, or None."""
    from ai_grader.project_initialization import read_brightspace_zip
    for path in sorted(Path(project_path).glob("*.zip")):
        if path.name.lower().endswith("_reviewed.zip"):
            continue
        if read_brightspace_zip(path) is None:
            continue
        name = _DOWNLOAD_SUFFIX.sub("", path.stem).strip()
        return name or None
    return None


def newest_folders(project_path):
    """
    {username (lower case): the newest submission folder name}, from the
    private student map, or from submissions\\ for maps without folder names.
    """
    from ai_grader.submission_processing import parse_brightspace_folder_name
    project_path = Path(project_path)
    folders = {}
    map_path = project_path / "grader" / "student_map.json"
    try:
        student_map = json.loads(map_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        student_map = {}
    for identity in student_map.values():
        if isinstance(identity, dict) and identity.get("username") \
                and identity.get("newest_source_folder"):
            folders[identity["username"].lower()] = identity["newest_source_folder"]
    submissions = project_path / "submissions"
    if submissions.is_dir():
        newest = {}
        for entry in submissions.iterdir():
            if not entry.is_dir():
                continue
            parsed = parse_brightspace_folder_name(entry.name)
            if parsed is None:
                continue
            user = parsed["username"].lower()
            when = parsed["submitted_at"] or datetime.min
            if user not in newest or when >= newest[user][0]:
                newest[user] = (when, entry.name)
        for user, (_, folder) in newest.items():
            folders.setdefault(user, folder)
    return folders


def _summary_rows(summary_path):
    text = Path(summary_path).read_bytes().decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))


def write_feedback_zip(project_path, summary_path):
    """
    Write the feedback ZIP from the summary file. Returns counts only:
    {"path", "file_name", "files", "students", "no_folder", "no_comment"}.
    The usernames without a folder are kept in the private record, not returned.
    """
    project_path = Path(project_path)
    folders = newest_folders(project_path)
    file_name = file_name_for(assignment_name(project_path))
    rows = _summary_rows(summary_path)
    output = feedback_zip_path(project_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + ".tmp")
    files, no_folder, no_comment = 0, [], 0
    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
        for row in rows:
            username = (row.get("Username") or "").strip()
            comment = (row.get("Comment") or "").strip()
            if not comment:
                no_comment += 1
                continue
            folder = folders.get(username.lower())
            if not folder:
                no_folder.append(username)
                continue
            body = comment.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
            # A byte-order mark so Notepad and browsers read accents as UTF-8.
            archive.writestr(f"{repaired_name(folder)}/{file_name}", "\ufeff" + body + "\r\n")
            files += 1
    os.replace(temporary, output)
    update_record(project_path, **{RECORD_SECTION: {
        "summary_sha256": file_sha256(summary_path),
        "zip_sha256": file_sha256(output),
        "file_name": file_name,
        "files": files,
        "students": len(rows),
        "no_folder": no_folder,
        "no_comment": no_comment,
    }})
    return {"path": output, "file_name": file_name, "files": files, "students": len(rows),
            "no_folder": len(no_folder), "no_comment": no_comment}


def feedback_state(project_path):
    """
    {"needed": bool, "current": bool, "files": int, "no_folder": int, "no_comment": int}.
    Needed once the results are written and the project has submission folders;
    current when the ZIP on disk is the one written from the current summary.
    """
    project_path = Path(project_path)
    record = read_record(project_path)
    results = record.get("results") or {}
    feedback = record.get(RECORD_SECTION) or {}
    path = feedback_zip_path(project_path)
    needed = bool(results.get("summary_sha256")) and bool(newest_folders(project_path))
    current = (path.is_file() and feedback.get("summary_sha256") == results.get("summary_sha256")
               and feedback.get("zip_sha256") == file_sha256(path))
    return {"needed": needed, "current": bool(current),
            "files": int(feedback.get("files") or 0),
            "no_folder": len(feedback.get("no_folder") or []),
            "no_comment": int(feedback.get("no_comment") or 0)}
