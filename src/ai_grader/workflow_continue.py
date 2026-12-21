"""
continue: run every automatic step of the 3-step workflow until the
instructor is needed, then stop and say what is needed.

    1 Set up   sort the dropped files; unpack the Brightspace ZIP; install the
               course policy; anonymize the submissions and download the
               GitHub repositories; print a checklist (counts only)
    2 Rubric   draft the rubric (AI) and the specification (AI; course policy
               enforced), write the review package; the instructor has it
               checked (for example by Claude), drops the returned ZIP in the
               project folder and approves (--approve)
    3 Grade    grade (AI), retry failed students once, write the short
               comments, then results\\NAME_grades_summary.csv and
               results\\NAME_grades_detailed.csv. The AI grade stands unless
               the instructor types Your Grade / Reason / Comment in the
               detailed file; the next continue applies those edits.

Every step is one of the existing commands, run in order and versioned as
before; nothing is overwritten. Each step prints counts and file names that
AI Grader creates, never student names.
"""

import os
from pathlib import Path

from ai_grader.workflow_status import counted, project_state, verb


REPOSITORY = Path(__file__).resolve().parents[2]
SCHEMA_PATH = REPOSITORY / "schemas" / "grading_spec.schema.json"
MAX_STEPS = 20


class ContinueStopped(Exception):
    """A step could not finish; the message says why and what to do."""


def _setup(project_path, say):
    from ai_grader.course_policy import install_policy
    from ai_grader.project_initialization import (
        ProjectInitializationError, count_items, describe_move_counts, init_project,
    )
    from ai_grader.project_setup import sort_loose_files

    try:
        plan = init_project(str(project_path))
    except ProjectInitializationError as error:
        raise ContinueStopped(str(error)) from None
    extracted = count_items(plan, "extract")
    moved = count_items(plan, "move")
    if any(extracted):
        say(f"Unpacked the Brightspace download into submissions\\: "
            f"{describe_move_counts(*extracted)}.")
    if any(moved):
        say(f"Moved into submissions\\: {describe_move_counts(*moved)}.")
    sorted_files = sort_loose_files(project_path)
    if sorted_files["project"]:
        say("Assignment files moved to project\\: " + ", ".join(sorted_files["project"]))
    if sorted_files["datasets"]:
        say("Datasets moved to datasets\\: " + ", ".join(sorted_files["datasets"]))
    if sorted_files["unread"]:
        say("Moved to project\\ but not read (save as PDF if the rubric needs them): "
            + ", ".join(sorted_files["unread"]))
    if sorted_files["already_there"]:
        say("Left in place because a file with the same name is already sorted: "
            + ", ".join(sorted_files["already_there"]))
    if sorted_files["left"]:
        say("Not sorted (unknown type): " + ", ".join(sorted_files["left"]))
    if sorted_files["grades_export"]:
        say("Brightspace grades export left at the top (filled in after grading): "
            + ", ".join(sorted_files["grades_export"]))
    policy = install_policy(project_path)
    if policy:
        say(f"Course grading policy copied to rubric\\{policy.name}.")


def _write_package(project_path, state, say):
    from ai_grader.review_package import write_review_package
    spec_path = Path(project_path) / "grader" / state["facts"]["spec"]
    package = write_review_package(project_path, spec_path)
    say(f"Review package for Claude (no student data): grader\\{package.name}")


def _generate_spec(project_path, say, response_path=None):
    from ai_grader.spec_generation import (
        InvalidSpecResponseError, derived_presence_deliverables, generate_grading_spec,
    )
    attempts = 1 if response_path else 2
    for attempt in range(1, attempts + 1):
        try:
            output_path, spec = generate_grading_spec(project_path, SCHEMA_PATH,
                                                      response_path=response_path)
            break
        except InvalidSpecResponseError as error:
            problems = "; ".join(error.messages[:5])
            if attempt == attempts:
                where = (f" The response was saved as grader\\{Path(error.response_path).name};"
                         " upload it to Claude to have it corrected."
                         if error.saved_again else "")
                raise ContinueStopped(
                    f"The grading specification failed AI Grader's checks: {problems}."
                    + where) from None
            say(f"The specification failed AI Grader's checks ({problems}); asking again.")
    _record_rubric(project_path, output_path)
    filled = derived_presence_deliverables(spec)
    split = "attempted but incomplete" in spec.get("notes", "")
    say(f"Grading specification written: grader\\{output_path.name} "
        f"({len(spec['tasks'])} tasks, {spec['project']['total_points']:g} points"
        + (", course policy applied" if split else "")
        + (f", file-presence patterns filled for {len(filled)}" if filled else "") + ").")
    return output_path


def _draft(project_path, say, attempts=2):
    """The three Markdown drafts; asked again once if the response can't be used."""
    from ai_grader.project_preparation import PreparationResponseError, prepare_project
    for attempt in range(1, attempts + 1):
        try:
            prepare_project(project_path)
            return
        except PreparationResponseError as error:
            saved = Path(error.response_path).name
            if attempt == attempts:
                raise ContinueStopped(
                    f"The AI's rubric drafts could not be used ({error.problem}). Nothing "
                    f"was written; the responses are saved in grader\\ (latest: {saved}). "
                    "Run continue again to ask again, or share the saved file with Claude "
                    "(it holds no student data).") from None
            say(f"  The AI's drafts could not be used ({error.problem}); asking again.")


def _approve(project_path, state, say):
    from ai_grader.spec_approval import approve_grading_spec
    approved_by = os.getenv("GRADER_INSTRUCTOR_NAME")
    if not approved_by:
        raise ContinueStopped("GRADER_INSTRUCTOR_NAME is not set in ai-grader\\.env; add the "
                              "instructor's name there, then approve again.")
    spec_path = Path(project_path) / "grader" / state["facts"]["spec"]
    try:
        approve_grading_spec(spec_path, SCHEMA_PATH, approved_by=approved_by)
    except RuntimeError as error:
        if "unresolved" not in str(error):
            raise
        raise ContinueStopped(
            f"Not approved: {error} Settle these questions with Claude (it can return a "
            "corrected specification as grader\\grading_spec_reviewed.json), then approve "
            "again.") from None
    say(f"Rubric approved by {approved_by}: grader\\{spec_path.name}")


def _prepare(project_path, say):
    """Anonymize the submissions and download the repositories; print a checklist."""
    from ai_grader.grading_validation import artifact_review_reasons
    from ai_grader.submission_processing import write_submission_manifest
    from ai_grader.workflow_records import submissions_fingerprint, update_record

    say("Anonymizing the submissions and downloading the GitHub repositories (no AI "
        "request)...")
    _, _, manifest = write_submission_manifest(project_path)
    update_record(project_path, preparation={
        "submissions_sha256": submissions_fingerprint(project_path),
        "students": manifest["submission_count"]})
    facts = project_state(project_path)["facts"]
    say("Set-up checklist:")
    say(f"  Assignment: {counted(facts['assignment_files'], 'file')} read, "
        f"{counted(facts['datasets'], 'dataset')}, course policy "
        + ("installed" if facts["policy"] else "none"))
    say(f"  Students: {manifest['submission_count']} anonymized"
        + (f"; {manifest['unparsed_folder_count']} folder(s) not named like a Brightspace "
           "submission were skipped (see status)" if manifest.get("unparsed_folder_count")
           else ""))
    repositories = manifest.get("repository_evidence") or {}
    statuses = repositories.get("fetch_status_counts") or {}
    if statuses:
        say("  GitHub repositories: " + ", ".join(
            f"{count} {status.replace('_', ' ')}" for status, count in statuses.items()))
    unreadable = sum(1 for submission in manifest["submissions"]
                     if artifact_review_reasons(submission))
    say(f"  Files AI Grader can't fully read: "
        + (f"{unreadable} student(s); they will be flagged for you" if unreadable else "none"))
    if repositories.get("temporary_folders_not_removed"):
        say("  Some temporary download folders were in use and were left in grader\\; "
            "the next run removes them.")


def _record_rubric(project_path, spec_path):
    """Remember what this specification was made from (content, not file times)."""
    from ai_grader.workflow_records import (
        file_sha256, sources_fingerprints, update_record,
    )
    from ai_grader.workflow_status import rubric_sources
    reviewed = Path(project_path) / "grader" / "grading_spec_reviewed.json"
    update_record(project_path, rubric={
        "spec": Path(spec_path).name,
        "sources": sources_fingerprints(project_path, rubric_sources(project_path)),
        "reviewed_sha256": file_sha256(reviewed) if reviewed.is_file() else None})


def _install_reviewed(project_path, say):
    """Unpack a reviewed ZIP from the project folder, if any; return the spec path."""
    from ai_grader.reviewed_intake import (
        ReviewedPackageError, install_reviewed_package, reviewed_packages,
    )
    packages = reviewed_packages(project_path)
    if len(packages) > 1:
        raise ContinueStopped("More than one reviewed ZIP is in the project folder ("
                              + ", ".join(path.name for path in packages)
                              + "). Keep only the newest one, then run continue again.")
    if packages:
        try:
            written = install_reviewed_package(project_path, packages[0])
        except ReviewedPackageError as error:
            raise ContinueStopped(f"{error} Nothing was changed.") from None
        say(f"Unpacked {packages[0].name}: "
            + (", ".join(item.replace("/", "\\") for item in written) or "no changed files")
            + f" (replaced files kept in grader\\history\\; the ZIP moved to "
              f"grader\\reviewed_packages\\).")
    return Path(project_path) / "grader" / "grading_spec_reviewed.json"


def _grade(project_path, state, say, model=None):
    from ai_grader.grading import grade_submissions
    from ai_grader.reporting import generate_review_report
    from ai_grader.submission_checks import refresh_submission_checks

    facts = state["facts"]
    if not facts["prepared"] or (not facts["prepared_current"] and not facts["run"]):
        _prepare(project_path, say)
        state = project_state(project_path)
        facts = state["facts"]
    if not facts["checks_current"] and (not facts["run"] or facts["stale_run"]):
        refresh_submission_checks(project_path)
        say("File-name checks updated for the approved rubric.")
        state = project_state(project_path)
        facts = state["facts"]

    if not facts["run"] or facts["stale_run"]:
        say(f"Grading {facts['prepared_students']} students (one AI request each; this can "
            "take a few minutes per student)...")
        run_path, _, _, run = grade_submissions(project_path, model=model)
        invalid = run.get("unscored_submission_count", 0)
        say(f"  {run_path.name}: {run['submission_count']} graded"
            + (f", {invalid} not scored" if invalid else "") + ".")
        state = project_state(project_path)
        facts = state["facts"]
    if facts["not_scored"]:
        say(f"Asking again for the {facts['not_scored']} student(s) not scored "
            "(the others are reused)...")
        grade_submissions(project_path, model=model, resume=True, retry_failed=True)
        state = project_state(project_path)
        facts = state["facts"]
        if facts["not_scored"]:
            raise ContinueStopped(
                f"{facts['not_scored']} student(s) still could not be scored in {facts['run']}. "
                "Run continue once more; if it keeps failing, share the grading output (it "
                "names students only by anonymous ID) with Claude.")
        say(f"  {facts['run']}: all {facts['graded']} students scored.")
    if not facts["review_file"]:
        say("Writing the short comments and deduction labels (one small AI request)...")
        generate_review_report(project_path, facts["run"], use_model_comments=True,
                               model=model, comment_stats={})
        state = project_state(project_path)
    _write_results(project_path, state, say)


def _number(value):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _write_results(project_path, state, say):
    """Finalize with the AI grades and your edits, then write both results files."""
    import json
    from ai_grader.finalization import feedback_edits_from_review, finalize_grading
    from ai_grader.grade_adjustment import AdjustmentError, read_review
    from ai_grader.results import ResultsError, results_paths, results_state, write_results
    from ai_grader.workflow_records import read_record, settings

    facts = state["facts"]
    run = facts["run"]
    grader = Path(project_path) / "grader"
    review_path = grader / "grading_runs" / run / facts["review_file"]
    try:
        fields, rows = read_review(review_path)
    except AdjustmentError as error:
        raise ContinueStopped(str(error)) from None
    outcome = results_state(project_path)
    if outcome["problems"]:
        raise ContinueStopped("The detailed results file can't be used: "
                              + " ".join(outcome["problems"]))
    if outcome["summary_edited"]:
        summary_path, detailed_path = results_paths(project_path)
        raise ContinueStopped(
            f"{summary_path.name} was changed by hand and was not overwritten. Delete it and "
            f"make the change in {detailed_path.name} (Your Grade, Reason or Comment).")
    record = read_record(project_path).get("results") or {}
    same_run = (record.get("finalization") or "").startswith(f"finalizations/{run}/")
    written = record.get("written") or {} if same_run else {}
    if record.get("written") and not same_run:
        say("  This is a new grading run: your earlier changes were not carried over (the "
            "earlier results files are in grader\\history\\).")

    approved, decisions, mine = {}, {}, {}
    for row in rows:
        student_id = row["student_id"]
        ai = _number(row.get("total_agent_score"))
        before = written.get(student_id, {})
        edit = outcome["edits"].get(student_id, {}) if same_run else {}
        if "your_grade" in edit:
            your = edit["your_grade"]
        elif student_id in written:
            your = before.get("your_grade")
        else:
            typed = _number(row.get("total_instructor_score"))
            your = typed if typed is not None and (ai is None or abs(typed - ai) > 1e-9) else None
        reason = edit.get("reason", before.get("reason",
                                               (row.get("adjustment_reason") or "").strip()))
        if "comment" in edit:
            hand = bool(edit["comment"].strip())
            comment = edit["comment"].strip()
        else:
            hand = bool(before.get("comment_by_hand"))
            comment = before.get("comment", "") if hand else ""
        short = (row.get("final_comment") or "").strip() or None
        grade = your if your is not None else ai
        if grade is None:
            raise ContinueStopped(f"{review_path.name} has no AI grade for {student_id}.")
        approved[student_id] = grade
        decisions[student_id] = {
            "final_grade": grade, "comment": comment if hand else short, "ai_grade": ai,
            "grade_edited_by_hand": False, "comment_edited_by_hand": hand,
            "deductions": None if hand else ((row.get("deductions") or "")
                                             if "deductions" in fields else None),
            "adjustment_reason": reason}
        mine[student_id] = {"your_grade": your, "reason": reason, "comment_by_hand": hand,
                            "check": (row.get("flag") or "").strip()}

    edits = feedback_edits_from_review(review_path, project_path, run)
    try:
        output_path, _, _, validation = finalize_grading(
            project_path, run, approved, None, decisions, True, edits)
    except ValueError as error:
        raise ContinueStopped(f"Not finalized: {error}") from None
    (output_path / "decisions.json").write_text(json.dumps(
        {"review_file": review_path.name, "opt_out_review": True,
         "students": {sid: {**mine[sid], "ai_grade": decisions[sid]["ai_grade"],
                            "final_grade": approved[sid]} for sid in mine}},
        indent=2) + "\n", encoding="utf-8")
    snapshot = grader / "grading_runs" / run / "grading_spec_snapshot.json"
    if not snapshot.is_file():             # Runs from before snapshots were kept.
        snapshot = grader / json.loads((grader / "grading_runs" / run / "grading_results.json")
                                       .read_text(encoding="utf-8")).get(
            "grading_spec", facts["spec"] or "grading_spec_v001.json")
    spec = json.loads(snapshot.read_text(encoding="utf-8"))
    out_of = settings(project_path).get("out_of")
    try:
        summary_path, detailed_path = write_results(project_path, output_path, spec, mine,
                                                    out_of)
    except ResultsError as error:
        raise ContinueStopped(str(error)) from None
    yours = sum(1 for item in mine.values() if item["your_grade"] is not None)
    by_hand = sum(1 for item in mine.values() if item["comment_by_hand"])
    say(f"Results written: results\\{summary_path.name} and results\\{detailed_path.name} "
        f"({counted(len(mine), 'student')}"
        + (f"; your grade for {yours}" if yours else "")
        + (f"; your comment kept as written for {by_hand}" if by_hand else "")
        + (f"; grades out of {out_of:g}" if out_of else "") + ").")
    if outcome["edits"] and same_run:
        say(f"  Applied your changes for {counted(len(outcome['edits']), 'student')}.")
    unreadable = validation.get("comments_with_unreadable_deductions")
    if unreadable:
        say(f"  Deductions for {', '.join(unreadable)} aren't written as 'label (-points)'; "
            "their comments list them as written.")
    _write_brightspace(project_path, say, summary_path)


def _write_brightspace(project_path, say, summary_path=None):
    """The Brightspace files from the summary: grades import and feedback ZIP (no AI)."""
    from ai_grader.brightspace import BrightspaceError
    from ai_grader.brightspace_feedback import write_feedback_zip
    from ai_grader.brightspace_import import write_grades_import
    from ai_grader.results import results_paths
    summary_path = summary_path or results_paths(project_path)[0]
    try:
        written = write_feedback_zip(project_path, summary_path)
    except (OSError, ValueError) as error:
        raise ContinueStopped(f"The Brightspace feedback ZIP was not written: {error}") from None
    say(f"Feedback for Brightspace: results\\{written['path'].name} "
        f"({counted(written['files'], 'feedback file')}, '{written['file_name']}' in each "
        "student's submission folder; upload it with Add Feedback Files).")
    if written["no_folder"]:
        say(f"  {counted(written['no_folder'], 'student')} without a submission folder in "
            "submissions\\ got no file: paste their comments from the summary.")
    if written["no_comment"]:
        say(f"  {counted(written['no_comment'], 'student')} with an empty comment got no file.")
    try:
        grades = write_grades_import(project_path, summary_path)
    except BrightspaceError as error:
        raise ContinueStopped(f"The Brightspace grades import file was not written: "
                              f"{error}") from None
    if grades is None:
        say("Grades for Brightspace: to get a file ready for Grades > Import, export this "
            "grade item from Brightspace (Grades > Export) into the project folder and run "
            "continue (no AI request).")
    else:
        say(f"Grades for Brightspace: results\\{grades['path'].name} "
            f"({counted(grades['written'], 'grade')} for Grades > Import, from "
            f"{grades['export']}).")
        if grades["no_grade"]:
            missing = grades["no_grade"]
            say(f"  {counted(missing, 'student')} in the Brightspace export "
                f"{verb(missing, 'has', 'have')} no grade from AI Grader (no submission?) and "
                f"{verb(missing, 'is', 'are')} left out of the import file: enter "
                f"{verb(missing, 'that grade', 'those grades')} in Brightspace.")
        if grades["not_in_export"]:
            say(f"  {counted(grades['not_in_export'], 'graded student')} "
                f"{verb(grades['not_in_export'], 'is', 'are')} not in the Brightspace export "
                "and left out: check the class list.")
        if grades["no_grade"] or grades["not_in_export"]:
            say(f"  Usernames: results\\{project_path.name}_brightspace_grades_unmatched.txt "
                "(names; don't share it).")


def continue_project(project_path, approve=False, say=print, model=None, out_of=None):
    """
    Run the automatic steps until the instructor is needed. Returns the final
    project state. Raises ContinueStopped when a step cannot finish.
    out_of: report grades out of this many points (0 = the rubric total);
    remembered for the project.
    """
    project_path = Path(project_path).resolve()
    if out_of is not None:
        from ai_grader.workflow_records import save_setting
        if out_of < 0:
            raise ContinueStopped("--out-of must be a positive number (0 to report grades "
                                  "out of the rubric total).")
        save_setting(project_path, "out_of", float(out_of) or None)
        say(f"Grades will be reported out of {out_of:g}." if out_of
            else "Grades will be reported out of the rubric total.")
    done_keys = []
    for _ in range(MAX_STEPS):
        state = project_state(project_path)
        action = state["next"]
        if action["who"] == "you":
            current = state["current_stage"]
            if approve and current == "rubric" and state["facts"]["spec_status"] == "draft" \
                    and "approve" not in done_keys:
                _approve(project_path, state, say)
                done_keys.append("approve")
                continue
            return state
        key = action["key"]
        if done_keys.count(key) >= 2:
            raise ContinueStopped(f"The step '{key}' did not finish after two tries.")
        done_keys.append(key)
        if key == "setup":
            say("Step 1, set up:")
            _setup(project_path, say)
        elif key == "prepare":
            if "setup" not in done_keys:
                say("Step 1, set up:")
            _prepare(project_path, say)
        elif key == "draft":
            say("Step 2, rubric: drafting the rubric, instructions and reference solution "
                "(one AI request)...")
            _draft(project_path, say)
            say("  Drafts written: project\\project_instructions.md, "
                "rubric\\instructor_rubric.md, reference\\reference_solution.md")
            say("Generating the grading specification (one AI request)...")
            _generate_spec(project_path, say)
            _write_package(project_path, project_state(project_path), say)
        elif key == "spec":
            say("Step 2, rubric: generating the grading specification (one AI request)...")
            _generate_spec(project_path, say)
            _write_package(project_path, project_state(project_path), say)
        elif key == "install_reviewed":
            say("Step 2, rubric: checking the reviewed specification (no AI request)...")
            reviewed = _install_reviewed(project_path, say)
            _generate_spec(project_path, say, response_path=reviewed)
            if not approve:
                _write_package(project_path, project_state(project_path), say)
        elif key == "grade":
            say("Step 3, grade:")
            _grade(project_path, state, say, model=model)
        elif key == "brightspace":
            say("Step 3, grade: writing the Brightspace files from the summary (no AI "
                "request)...")
            _write_brightspace(project_path, say)
        else:
            raise ContinueStopped(f"Unknown step: {key}")
    raise ContinueStopped("Stopped after too many steps; run status to see where things stand.")
