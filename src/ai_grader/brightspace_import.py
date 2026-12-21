r"""
The grades import file for Brightspace (Grades > Import).

The instructor exports the grade item from Brightspace (Grades > Export, key
field Username or Both, Points grade) and drops that CSV at the top of
projects\NAME\. Every time the results files are written, continue fills in
the grades from results\NAME_grades_summary.csv and writes

    results\NAME_brightspace_grades_import.csv

with Brightspace's own column names, "#username" values and End-of-Line
Indicator (the export decides the format; nothing is guessed). Students in
the export without a grade in the summary (for example no submission) and
graded students missing from the export are left out and counted; their
usernames go to results\NAME_brightspace_grades_unmatched.txt. The export is
never sorted into datasets\ and never sent to a model. AI Grader never
uploads or releases grades.
"""

import csv
import io
import os
from pathlib import Path

from ai_grader.brightspace import (
    END_OF_LINE_COLUMN, IDENTIFIER_COLUMNS, KEY_COLUMN, POINTS_HEADER, BrightspaceError,
    normalize_username, read_template,
)
from ai_grader.workflow_records import file_sha256, read_record, update_record


IMPORT_SUFFIX = "_brightspace_grades_import.csv"
UNMATCHED_SUFFIX = "_brightspace_grades_unmatched.txt"
RECORD_SECTION = "grades_import"


def grades_import_path(project_path):
    project_path = Path(project_path)
    return project_path / "results" / f"{project_path.name}{IMPORT_SUFFIX}"


def unmatched_path(project_path):
    project_path = Path(project_path)
    return project_path / "results" / f"{project_path.name}{UNMATCHED_SUFFIX}"


def is_grades_export(path):
    """True for a Brightspace grades export: identifier columns and a points or end column."""
    path = Path(path)
    if path.suffix.lower() != ".csv" or not path.is_file():
        return False
    try:
        with path.open("rb") as stream:
            head = stream.read(65536)
        first = head.decode("utf-8-sig", errors="replace").splitlines()[0]
        header = next(csv.reader(io.StringIO(first)))
    except (OSError, IndexError, StopIteration, csv.Error):
        return False
    names = [name.strip() for name in header]
    has_identifier = any(name in IDENTIFIER_COLUMNS for name in names)
    has_grade = END_OF_LINE_COLUMN in names or any(POINTS_HEADER.match(name) for name in names)
    return has_identifier and has_grade


def grades_exports(project_path):
    """Brightspace grades exports at the top of the project folder."""
    project_path = Path(project_path)
    if not project_path.is_dir():
        return []
    return sorted((entry for entry in project_path.iterdir() if is_grades_export(entry)),
                  key=lambda entry: entry.name.lower())


def _grade_scale(project_path):
    """The scale of the summary's Grade column: --out-of if set, else the rubric total."""
    results = read_record(project_path).get("results") or {}
    return results.get("out_of") or results.get("maximum")


def _check_export(project_path):
    """(export path, template) or raise BrightspaceError; (None, None) without an export."""
    exports = grades_exports(project_path)
    if not exports:
        return None, None
    if len(exports) > 1:
        raise BrightspaceError(
            f"{len(exports)} Brightspace grades exports are at the top of the project folder "
            "(" + ", ".join(path.name for path in exports) + "): keep only the one for this "
            "grade item.")
    try:
        template = read_template(exports[0])
    except BrightspaceError as error:
        if "--grade-item" not in str(error):
            raise BrightspaceError(f"{exports[0].name}: {error}") from None
        raise BrightspaceError(
            f"{exports[0].name} has more than one grade item: in Brightspace, export only "
            "this project's grade item (Grades > Export).") from None
    item_maximum = template[3]
    scale = _grade_scale(project_path)
    if item_maximum is not None and scale and abs(item_maximum - float(scale)) > 1e-9:
        raise BrightspaceError(
            f"The Brightspace grade item in {exports[0].name} is out of {item_maximum:g} "
            f"points, but the summary's grades are out of {float(scale):g}. Run continue "
            f"--out-of {item_maximum:g} to report the grades out of {item_maximum:g}.")
    return exports[0], template


def _summary_grades(summary_path):
    text = Path(summary_path).read_bytes().decode("utf-8-sig")
    grades = {}
    for row in csv.DictReader(io.StringIO(text)):
        username = normalize_username(row.get("Username"))
        grade = (row.get("Grade") or "").strip()
        if username and grade:
            grades[username] = (row.get("Username") or "").strip(), grade
    return grades


def write_grades_import(project_path, summary_path):
    """
    Fill the Brightspace export with the summary's grades. Returns None when
    there is no export, else counts only: {"path", "export", "written",
    "export_students", "no_grade", "not_in_export"}. Raises BrightspaceError
    when the export can't be used (nothing is written then).
    """
    project_path = Path(project_path)
    export, template = _check_export(project_path)
    if export is None:
        return None
    header, body, points_index, _, has_bom = template
    key_index = header.index(KEY_COLUMN)
    grades = _summary_grades(summary_path)

    rows, seen = [], set()
    for row in body:
        username = normalize_username(row[key_index] if key_index < len(row) else "")
        if not username:
            continue
        if username in seen:
            raise BrightspaceError(f"{export.name} lists a student twice; export it again.")
        seen.add(username)
        rows.append((username, row))

    columns = [index for index, name in enumerate(header) if name in IDENTIFIER_COLUMNS]
    end_index = header.index(END_OF_LINE_COLUMN) if END_OF_LINE_COLUMN in header else None
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow([header[index] for index in columns] + [header[points_index],
                                                            END_OF_LINE_COLUMN])
    written, no_grade = 0, []
    for username, row in rows:
        if username not in grades:
            no_grade.append(row[key_index].strip().lstrip("#"))
            continue
        cells = [row[index] if index < len(row) else "" for index in columns]
        end = row[end_index] if end_index is not None and end_index < len(row) else "#"
        writer.writerow(cells + [grades[username][1], end or "#"])
        written += 1
    not_in_export = sorted(original for key, (original, _) in grades.items() if key not in seen)

    output = grades_import_path(project_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + ".tmp")
    temporary.write_text(buffer.getvalue(), encoding="utf-8-sig" if has_bom else "utf-8",
                         newline="")
    os.replace(temporary, output)

    notes = unmatched_path(project_path)
    if no_grade or not_in_export:
        lines = []
        if no_grade:
            lines += ["In the Brightspace export but not graded by AI Grader (no grade in the "
                      "import file; enter it in Brightspace if needed):"] + sorted(no_grade) + [""]
        if not_in_export:
            lines += ["Graded by AI Grader but not in the Brightspace export (not in the "
                      "import file; check the class list or export again):"] + not_in_export
        notes.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    elif notes.is_file():
        notes.unlink()

    update_record(project_path, **{RECORD_SECTION: {
        "export": export.name,
        "export_sha256": file_sha256(export),
        "summary_sha256": file_sha256(summary_path),
        "import_sha256": file_sha256(output),
        "written": written,
        "export_students": len(rows),
        "no_grade": len(no_grade),
        "not_in_export": len(not_in_export),
    }})
    return {"path": output, "export": export.name, "written": written,
            "export_students": len(rows), "no_grade": len(no_grade),
            "not_in_export": len(not_in_export)}


def grades_import_state(project_path):
    """
    {"needed", "current", "problem", "written", "no_grade", "not_in_export"}.
    Needed once the results are written and a grades export is in the project
    folder; current when the import file is the one written from this export
    and the current summary. problem: why the export can't be used.
    """
    project_path = Path(project_path)
    record = read_record(project_path)
    results = record.get("results") or {}
    written = record.get(RECORD_SECTION) or {}
    state = {"needed": False, "current": False, "problem": None,
             "written": int(written.get("written") or 0),
             "no_grade": int(written.get("no_grade") or 0),
             "not_in_export": int(written.get("not_in_export") or 0)}
    if not results.get("summary_sha256"):
        return state
    try:
        export, _ = _check_export(project_path)
    except BrightspaceError as error:
        state.update(needed=True, problem=str(error))
        return state
    if export is None:
        return state
    output = grades_import_path(project_path)
    state["needed"] = True
    state["current"] = bool(
        output.is_file() and written.get("export") == export.name
        and written.get("export_sha256") == file_sha256(export)
        and written.get("summary_sha256") == results.get("summary_sha256")
        and written.get("import_sha256") == file_sha256(output))
    return state
