"""
The two files the instructor uses, in projects\\NAME\\results\\:

- NAME_grades_summary.csv: Student Name, Username, Grade, Comment. What goes
  into Brightspace.
- NAME_grades_detailed.csv: the same students with the grade, the AI grade,
  Your Grade, Reason, Check (what the grader flagged for you), the comment,
  and the score and comment for every task.

Review is opt-out: the AI grade is the grade unless you type another one in
Your Grade (with a Reason such as "Late submission") or rewrite the Comment
in the detailed file and run continue again. Both files are then rewritten;
the earlier ones are kept in grader\\history\\. Edits are compared by value
(not by file bytes), so opening and saving the file in Excel changes
nothing. The summary is always written from the detailed file: changes made
in the summary are noticed and refused, never overwritten.
"""

import csv
import io
import json
import math
import shutil
from datetime import datetime
from pathlib import Path

from ai_grader.workflow_records import file_sha256, read_record, update_record


RESULTS_FOLDER = "results"
# Raised when the layout of the files or comments changes, so the next
# continue rewrites them (no AI request). 2: opener, comment, points lost.
# 3: the student's first name in the opener ("Very good work, John!").
RESULTS_FORMAT = 3
NAME, USERNAME, AI_GRADE, YOUR_GRADE, REASON, CHECK, COMMENT = (
    "Student Name", "Username", "AI Grade", "Your Grade", "Reason", "Check", "Comment")
SUMMARY_COLUMNS = [NAME, USERNAME, "Grade", COMMENT]


class ResultsError(Exception):
    """The results files can't be read or hold an invalid entry; nothing was changed."""


def results_paths(project_path):
    project_path = Path(project_path)
    folder = project_path / RESULTS_FOLDER
    name = project_path.name
    return folder / f"{name}_grades_summary.csv", folder / f"{name}_grades_detailed.csv"


def number(value):
    return f"{value:g}"


def scaled(grade, maximum, out_of):
    """The grade out of out_of, rounded half up to one decimal."""
    value = grade * out_of / maximum
    return math.floor(value * 10 + 0.5 + 1e-9) / 10


def _task_label(task):
    title = task.get("title") or task["task_id"]
    return title.split(":", 1)[0].strip() if ":" in title else title


def _grade_header(maximum):
    return f"Grade (out of {number(maximum)})"


def _scaled_comment(comment, maximum):
    """When grades are reported out of another total, say which scale the points use."""
    from ai_grader.itemized_feedback import POINTS_LOST
    return comment.replace(POINTS_LOST, f"Points lost (out of {number(maximum)}): ", 1)


def detailed_columns(spec, out_of=None):
    maximum = float(spec["project"]["total_points"])
    columns = [NAME, USERNAME, _grade_header(maximum)]
    if out_of:
        columns.append(_grade_header(out_of))
    columns += [f"{AI_GRADE} (out of {number(maximum)})",
                f"{YOUR_GRADE} (out of {number(maximum)})", REASON, CHECK, COMMENT]
    for task in spec["tasks"]:
        label = _task_label(task)
        columns += [f"{label} ({number(task['max_points'])})", f"{label} comment"]
    return columns


def _write_csv(path, columns, rows):
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(columns)
    writer.writerows(rows)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(buffer.getvalue(), encoding="utf-8-sig", newline="")
    temporary.replace(path)


def _read_csv(path):
    try:
        text = Path(path).read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ResultsError(f"{Path(path).name} is not saved as UTF-8. In Excel use File > "
                           "Save As > 'CSV UTF-8 (Comma delimited)'.") from None
    except OSError as error:
        raise ResultsError(f"{Path(path).name} can't be read ({error.strerror}).") from None
    reader = csv.DictReader(io.StringIO(text))
    return list(reader.fieldnames or []), list(reader)


def _clean(value):
    return " ".join((value or "").split())


def _points(value):
    """'57.0' -> '57'; anything that isn't a number stays as it is."""
    try:
        return number(float(value))
    except (TypeError, ValueError):
        return value or ""


def _column(fields, prefix):
    """The column whose header starts with prefix (headers carry the point scale)."""
    return next((field for field in fields if (field or "").startswith(prefix)), None)


def write_results(project_path, finalization_path, spec, decisions, out_of=None):
    """
    Write both files from a finalization (final_grades.json and the
    instructor summary CSV in finalization_path). decisions[student_id]:
    your_grade (None = AI grade accepted), reason, comment_by_hand, check
    (what the grader flagged in the review sheet).
    Returns (summary path, detailed path).
    """
    # Resolved, so a short and a long form of the same folder (Windows 8.3
    # names such as RUNNER~1, or a symbolic link) still compare as one.
    project_path = Path(project_path).resolve()
    finalization_path = Path(finalization_path).resolve()
    records = json.loads((finalization_path / "final_grades.json")
                         .read_text(encoding="utf-8"))["students"]
    summaries = list(finalization_path.glob("*_instructor_summary.csv"))
    if len(summaries) != 1:
        raise ResultsError("The finalization has no instructor summary.")
    with summaries[0].open(encoding="utf-8", newline="") as stream:
        details = {row["anonymous_student_id"]: row for row in csv.DictReader(stream)}

    maximum = float(spec["project"]["total_points"])
    columns = detailed_columns(spec, out_of)
    summary_rows, detailed_rows, written = [], [], {}
    for record in records:            # Already in Brightspace order (last name).
        student_id = record["student_id"]
        detail = details[student_id]
        decision = decisions.get(student_id, {})
        grade = float(record["final_grade"])
        comment = record.get("comment", "").strip()
        if out_of and not decision.get("comment_by_hand"):
            comment = _scaled_comment(comment, maximum)
        summary_grade = scaled(grade, maximum, out_of) if out_of else grade
        your = decision.get("your_grade")
        check = " | ".join(part for part in (decision.get("check", ""), detail.get("flag", ""))
                           if part)
        row = [record["name"], record["username"], number(grade)]
        if out_of:
            row.append(number(summary_grade))
        row += [_points(detail.get("preliminary_baseline_score")),
                "" if your is None else number(your), decision.get("reason", ""),
                check, comment]
        for index, _ in enumerate(spec["tasks"], start=1):
            row += [_points(detail.get(f"task_{index}_score")),
                    detail.get(f"task_{index}_feedback", "")]
        detailed_rows.append(row)
        summary_rows.append([record["name"], record["username"], number(summary_grade), comment])
        written[student_id] = {
            "username": record["username"],
            "your_grade": None if your is None else float(your),
            "reason": decision.get("reason", ""),
            "comment": comment,
            "comment_by_hand": bool(decision.get("comment_by_hand")),
            "summary_grade": number(summary_grade),
            "flag": check,
        }

    summary_path, detailed_path = results_paths(project_path)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    _keep_previous(project_path, [summary_path, detailed_path])
    _write_csv(detailed_path, columns, detailed_rows)
    _write_csv(summary_path, SUMMARY_COLUMNS, summary_rows)
    update_record(project_path, results={
        "finalization": finalization_path.relative_to(project_path / "grader").as_posix(),
        "format": RESULTS_FORMAT,
        "out_of": out_of,
        "maximum": maximum,
        "written": written,
        "summary_sha256": file_sha256(summary_path),
        "detailed_sha256": file_sha256(detailed_path),
    })
    return summary_path, detailed_path


def _keep_previous(project_path, paths):
    existing = [path for path in paths if path.is_file()]
    if not existing:
        return
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    history = Path(project_path) / "grader" / "history" / f"results_{stamp}"
    history.mkdir(parents=True, exist_ok=True)
    for path in existing:
        shutil.copy2(path, history / path.name)


def results_state(project_path):
    """
    What the results files say compared with what AI Grader wrote:
    {"written": bool, "current_finalization": str or None, "edits": {id: {...}},
     "summary_edited": bool, "problems": [text], "flagged": int}
    Reads only the two CSVs and the private record; returns counts-safe data
    (student IDs, never names).
    """
    project_path = Path(project_path)
    record = read_record(project_path).get("results") or {}
    summary_path, detailed_path = results_paths(project_path)
    state = {"written": False, "finalization": record.get("finalization"), "edits": {},
             "summary_edited": False, "problems": [], "flagged": 0, "out_of": record.get("out_of"),
             "format_current": record.get("format") == RESULTS_FORMAT}
    written = record.get("written") or {}
    if not record or not summary_path.is_file() or not detailed_path.is_file():
        return state
    state["written"] = True
    state["flagged"] = sum(1 for item in written.values() if item.get("flag"))
    by_username = {item["username"]: student_id for student_id, item in written.items()}

    if file_sha256(summary_path) != record.get("summary_sha256"):
        try:
            fields, rows = _read_csv(summary_path)
            changed = len(rows) != len(written) or any(
                _clean(row.get("Grade")) != written.get(by_username.get(row.get(USERNAME)), {})
                .get("summary_grade")
                or _clean(row.get(COMMENT)) != _clean(
                    written.get(by_username.get(row.get(USERNAME)), {}).get("comment"))
                for row in rows)
        except ResultsError:
            changed = True
        state["summary_edited"] = changed

    if file_sha256(detailed_path) == record.get("detailed_sha256"):
        return state
    try:
        fields, rows = _read_csv(detailed_path)
    except ResultsError as error:
        state["problems"].append(str(error))
        return state
    your_column = _column(fields, YOUR_GRADE)
    for column in (USERNAME, YOUR_GRADE, REASON, COMMENT):
        if _column(fields, column) is None:
            state["problems"].append(f"The detailed file has no '{column}' column; don't "
                                     "rename or delete columns.")
    if state["problems"]:
        return state
    maximum = record.get("maximum")
    seen = set()
    for number_in_file, row in enumerate(rows, start=2):
        student_id = by_username.get((row.get(USERNAME) or "").strip())
        if student_id is None:
            state["problems"].append(f"Row {number_in_file} of the detailed file has a "
                                     "Username AI Grader didn't write; don't change usernames.")
            continue
        seen.add(student_id)
        before = written[student_id]
        text = _clean(row.get(your_column))
        your = None
        if text:
            try:
                your = float(text)
            except ValueError:
                your = float("nan")
            if not math.isfinite(your) or your < 0 or (maximum and your > maximum + 1e-9):
                state["problems"].append(
                    f"Row {number_in_file}: Your Grade '{text}' is not a grade from 0 to "
                    f"{number(maximum) if maximum else 'the rubric total'}.")
                continue
        reason = (row.get(REASON) or "").strip()
        comment = (row.get(COMMENT) or "").strip()
        change = {}
        if (your is None) != (before.get("your_grade") is None) or (
                your is not None and abs(your - before["your_grade"]) > 1e-9):
            change["your_grade"] = your
        if _clean(reason) != _clean(before.get("reason")):
            change["reason"] = reason
        if _clean(comment) != _clean(before.get("comment")):
            change["comment"] = comment
        if change:
            state["edits"][student_id] = change
    missing = set(written) - seen
    if missing and not state["problems"]:
        state["problems"].append(f"{len(missing)} student row(s) are missing from the detailed "
                                 "file; don't delete rows.")
    return state
