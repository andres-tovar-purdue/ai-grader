import argparse
import csv
import json
import os
import subprocess
from pathlib import Path

import openai
from dotenv import load_dotenv

from ai_grader.ai_client import DEFAULT_MODEL, describe_model
from ai_grader.brightspace import (
    FEEDBACK_CSV_FILENAME, FEEDBACK_TEXT_FILENAME, FINAL_CSV_FILENAME, BrightspaceError,
    export_brightspace,
)
from ai_grader.adjustments import AdjustmentError
from ai_grader.grade_adjustment import adjust_grades, review_decisions
from ai_grader.finalization import (
    feedback_edits_from_review, finalize_grading, load_approved_scores,
)
from ai_grader.grading import grade_submissions
from ai_grader.recovery import recover_grading
from ai_grader.reporting import generate_review_report, open_report
from ai_grader.project_initialization import (
    ProjectInitializationError, count_items, describe_move_counts, init_project,
)
from ai_grader.project_inspection import inspect_project
from ai_grader.project_manifest import write_project_manifest
from ai_grader.project_preparation import prepare_project
from ai_grader.repo_evidence import NO_LINK_REASONS
from ai_grader.rounding import DEFAULT_ROUNDING_POLICY, ROUNDING_POLICIES
from ai_grader.run_archive import ArchiveError, archive_grading
from ai_grader.setup_check import run_setup_checks
from ai_grader.spec_approval import approve_grading_spec
from ai_grader.spec_generation import (
    InvalidSpecResponseError, derived_presence_deliverables, generate_grading_spec,
)
from ai_grader.spec_validation import validate_grading_spec
from ai_grader.submission_processing import (
    SubmissionsAlreadyGradedError, previous_preparation_paths, write_submission_manifest,
)
from ai_grader.submission_checks import refresh_submission_checks
from ai_grader.workflow_status import (
    StatusError, format_overview, format_project_status, project_status,
    projects_overview, resolve_status_target,
)
from ai_grader.workflow_continue import ContinueStopped, continue_project


load_dotenv()


def print_next_command(command):
    """Print a copy-paste-ready next command."""
    print()
    print("Next command:")
    print()
    print(command)


def print_init_changes(plan, dry_run):
    """Print what init-project moved or extracted, as counts only, never names."""
    moved = count_items(plan, "move")
    extracted = count_items(plan, "extract")
    already = count_items(plan, "already_present")

    print()
    if any(moved) or not plan["zips"]:
        print(f"{'Would move' if dry_run else 'Moved'} into submissions\\: "
              f"{describe_move_counts(*moved)}")

    if plan["zips"]:
        print(f"{'Would extract' if dry_run else 'Extracted'} from Brightspace "
              f"ZIP into submissions\\: {describe_move_counts(*extracted)}")
        for zip_record in plan["zips"]:
            note = "kept"
            if zip_record["other_count"]:
                note += (f"; {zip_record['other_count']} other file(s) in it "
                         "are not extracted")
            print(f"  - {zip_record['name']} ({note})")

    if any(already):
        print(f"Already in submissions\\ (skipped): {describe_move_counts(*already)}")

    for wrapper in plan["wrappers"]:
        if wrapper["remaining"] == 0:
            verb = "Would remove" if dry_run else (
                "Removed" if wrapper["removed"] else "Could not remove")
            print(f"{verb} the emptied download folder: {wrapper['name']}")

    other_count = plan["brightspace_named_not_moved"]
    kept_wrappers = [w["name"] for w in plan["wrappers"] if w["remaining"]]

    if plan["not_moved"] or other_count or kept_wrappers:
        print()
        print("Not moved (left in place):")
        for name in plan["not_moved"]:
            print(f"  - {name}")
        for name in kept_wrappers:
            print(f"  - {name} (download folder that still holds other items)")
        if other_count:
            print(
                f"  - {other_count} Brightspace-named file(s) that are not "
                "submission folders"
            )


def print_init_dry_run(plan):
    """Print the init-project plan with counts only, never student names."""
    project_path = plan["project_path"]

    print()
    print("Dry run: nothing was changed.")
    print()
    if plan["exists"]:
        print(f"Existing project folder: {project_path}")
    else:
        print(f"Would create project folder: {project_path}")

    print()
    if plan["missing_subfolders"]:
        print("Would create folders:")
        for folder_name in plan["missing_subfolders"]:
            print(f"  - {folder_name}\\")
    else:
        print("All standard folders already exist.")

    if not plan["exists"]:
        return

    print_init_changes(plan, dry_run=True)

    conflicts = count_items(plan, "conflict")
    if any(conflicts):
        print()
        print(
            "init-project would stop without changing anything: these already "
            "exist in submissions\\ (or appear twice) with different contents: "
            + describe_move_counts(*conflicts)
        )
    elif not plan["items"]:
        print()
        print("No Brightspace submission folders, index.html or ZIP found.")


def project_path_from_spec(spec_path):
    """Return PROJECT_PATH for a grading spec stored in PROJECT_PATH/grader/."""
    return Path(spec_path).resolve().parent.parent


def find_latest_grading_spec(project_path):
    """Return the latest grading_spec_v*.json path, or None if none exists."""
    grader_path = Path(project_path).resolve() / "grader"
    spec_paths = sorted(grader_path.glob("grading_spec_v*.json"))
    return spec_paths[-1] if spec_paths else None


def load_spec_status(spec_path):
    """Return grading-spec status, or None if the file cannot be read."""
    if spec_path is None:
        return None

    try:
        with Path(spec_path).open("r", encoding="utf-8") as file:
            spec = json.load(file)
    except (OSError, json.JSONDecodeError):
        return None

    return spec.get("status")


def load_unresolved_ambiguities(spec_path):
    """Return unresolved ambiguity records from a grading specification."""
    if spec_path is None:
        return []

    try:
        with Path(spec_path).open("r", encoding="utf-8") as file:
            spec = json.load(file)
    except (OSError, json.JSONDecodeError):
        return []

    return [
        ambiguity
        for ambiguity in spec.get("known_ambiguities", [])
        if ambiguity.get("status") == "unresolved"
    ]


def preparation_artifacts(project_path):
    """Return expected instructor-review preparation artifacts."""
    project_path = Path(project_path).resolve()
    return {
        "project instructions": project_path / "project" / "project_instructions.md",
        "instructor rubric": project_path / "rubric" / "instructor_rubric.md",
        "reference solution": project_path / "reference" / "reference_solution.md",
    }


def latest_grading_run(project_path):
    """Return the latest run_v* grading directory, or None."""
    runs_path = Path(project_path).resolve() / "grader" / "grading_runs"
    run_paths = sorted(
        path for path in runs_path.glob("run_v*")
        if path.is_dir()
    )
    return run_paths[-1] if run_paths else None


def latest_finalization_for_run(project_path, grading_run):
    """Return the latest finalization for the supplied grading run, or None."""
    if grading_run is None:
        return None

    finalizations_path = (
        Path(project_path).resolve()
        / "grader"
        / "finalizations"
        / Path(grading_run).name
    )

    if not finalizations_path.exists():
        return None

    finalization_paths = sorted(
        path for path in finalizations_path.glob("finalization_v*")
        if path.is_dir()
    )
    return finalization_paths[-1] if finalization_paths else None


def print_brightspace_summary(summary):
    print()
    print(f"Brightspace grades import CSV: {summary['path']}")
    print(f"  Grade column: {summary['grade_column']}")
    print(f"  Students with a final grade: {summary['students_written']}")
    if summary["export_rows_without_final_grade"]:
        print(f"  Students in the export without a final grade here (left out): "
              f"{summary['export_rows_without_final_grade']}")


def is_api_error(error):
    """An error from the OpenAI API (any SDK version), as opposed to a bug."""
    api_error = getattr(openai, "APIError", None)
    return ((api_error is not None and isinstance(error, api_error))
            or getattr(error, "status_code", None) is not None)


def describe_api_error(error):
    """A one-line reason for an OpenAI API error, without the raw response."""
    body = getattr(error, "body", None)
    if isinstance(body, dict):
        body = body.get("error", body)
        codes = {body.get("code"), body.get("type")} if isinstance(body, dict) else set()
        if codes & {"insufficient_quota", "credit_balance_exhausted"}:
            return ("the account has no API credits left; add credits at "
                    "platform.openai.com > Settings > Billing")
    status = getattr(error, "status_code", None)
    if status in (401, 403):
        return "the API key was not accepted; check OPENAI_API_KEY in .env"
    if status == 429:
        return "rate limit reached; wait a minute and run the command again"
    return f"{type(error).__name__}: {getattr(error, 'message', error)}"


def print_adjustment_summary(summary):
    """The plan, the curve, target checks and anonymous before/after grades."""
    print()
    print(f"Started from {summary['source_review']}. What AI Grader will do:")
    for line in summary["plan"]["summary"]:
        print(f"  - {line}")
    if summary["plan"]["not_supported"]:
        print()
        print("NOT applied (AI Grader can't do these; tell me another way or change "
              "the itemized scores in the review):")
        for line in summary["plan"]["not_supported"]:
            print(f"  - {line}")
    closest = [r["student_id"] for r in summary["readings"] if r["match"] == "closest"]
    if closest:
        print()
        print("Check: a name in your instructions did not match exactly and was read as "
              + ", ".join(closest) + ".")
    edits = summary["hand_edits"]
    if edits["grades"] or edits["comments"]:
        print()
        print(f"Kept your hand edits: {len(edits['grades'])} grade(s), "
              f"{len(edits['comments'])} comment(s).")
    if summary.get("instructor_totals"):
        print()
        print(f"Your total_instructor_score is used for {summary['instructor_totals']} "
              "student(s); the AI total for the rest.")
    print()
    print(f"Curve: {summary['description']}")
    print(f"  Equation: {summary['equation']}")
    print(f"  Rounding: {summary['plan']['rounding']} (up)")
    for label in ("before", "after"):
        stats = summary[label]
        print(f"  {label.capitalize():6} lowest {stats['min']:g}  mean {stats['mean']:g}  "
              f"median {stats['median']:g}  highest {stats['max']:g}")
    for item in summary["checks"]:
        print(f"  [{'met' if item['met'] else 'NOT MET'}] {item['target']} at least "
              f"{item['at_least']:g}: {item['achieved']:g}")
    if summary["attention"]:
        print()
        print("Check these changes (much larger than the typical change, or lowered):")
        for item in summary["attention"]:
            print(f"  {item['student_id']}: {item['change']:+g} by {item['set_by']} "
                  f"({item['reason']})")
    if summary["reordered_pairs"]:
        print(f"  Note: mappings or overrides changed the order of "
              f"{summary['reordered_pairs']} pair(s) of students.")
    comments = summary["comments"]
    print(f"Short comments: {comments['ai']} written by the model, "
          f"{comments['template']} from the task scores"
          + (f" ({comments['fallbacks']} model comment(s) failed checks: "
             + "; ".join(f"{reason} ({count})" for reason, count
                         in comments["fallback_reasons"].items()) + ")"
             if comments["fallbacks"] else ""))
    print()
    print("  Student      Before  After  Change  Set by    Comment starts with")
    for student in summary["students"]:
        opener = student["opener"] or ""
        print(f"  {student['student_id']:<12} {student['grade_before_adjustment']:>6g} "
              f"{student['adjusted_grade']:>6g} {student['change']:>+7g}  "
              f"{student['set_by']:<9} {opener}")


def main():
    parser = argparse.ArgumentParser(
        description="AI Grader"
    )

    subparsers = parser.add_subparsers(
        dest="command",
        required=True
    )

    # init-project command
    init_parser = subparsers.add_parser(
        "init-project",
        help="Create a new grading project workspace."
    )

    init_parser.add_argument(
        "project_name",
        help=(
            "Name of the grading project, e.g. mspe_49600_fa26_pr01. If "
            "projects\\NAME already exists (for example, holding a Brightspace "
            "ZIP or its extracted folders), missing folders are added and the "
            "Brightspace submissions are extracted or moved into submissions\\."
        ),
    )

    init_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be created and moved without changing anything.",
    )

    # prepare-project command
    prepare_project_parser = subparsers.add_parser(
        "prepare-project",
        help="Create instructor-reviewable project preparation drafts."
    )

    prepare_project_parser.add_argument(
        "project_path",
        help="Path to the project folder."
    )

    # validate command
    validate_parser = subparsers.add_parser(
        "validate",
        help="Validate a grading specification."
    )

    validate_parser.add_argument(
        "spec_path",
        help="Path to the project-specific grading specification."
    )

    # inspect command
    inspect_parser = subparsers.add_parser(
        "inspect",
        help="Inspect a grading project folder."
    )

    inspect_parser.add_argument(
        "project_path",
        help="Path to the project folder."
    )

    # continue command
    continue_parser = subparsers.add_parser(
        "continue",
        help=("Run every automatic step of the 3-step workflow (set up, rubric, "
              "grade) until you are needed, then say what is needed."),
    )
    continue_parser.add_argument(
        "project",
        help="Project name (e.g. mspe_49600_fa26_prj3) or folder.",
    )
    continue_parser.add_argument(
        "--approve",
        action="store_true",
        help=("Approve the rubric (after checking the review package with Claude) "
              "and go on to grading."),
    )
    continue_parser.add_argument(
        "--model",
        help="Model for the AI steps. Default: OPENAI_MODEL.",
    )
    continue_parser.add_argument(
        "--out-of",
        type=float,
        metavar="POINTS",
        help=("Report grades out of POINTS in the summary (e.g. 100 for a rubric "
              "worth 85), rounded to one decimal. Remembered for the project; "
              "0 goes back to the rubric total."),
    )

    # status command
    status_parser = subparsers.add_parser(
        "status",
        help=("Where a project stands: the 3 steps, done or not, and what comes "
              "next. Counts only, no student names."),
    )
    status_parser.add_argument(
        "project",
        nargs="?",
        help=("Project name (e.g. mspe_49600_fa26_prj2) or folder. Without it: the "
              "project folder you are in, or every project in projects\\."),
    )
    status_parser.add_argument(
        "--json",
        action="store_true",
        help="Print the status as JSON (for scripts and assistants).",
    )

    # manifest command
    manifest_parser = subparsers.add_parser(
        "manifest",
        help="Create a machine-readable project manifest."
    )

    manifest_parser.add_argument(
        "project_path",
        help="Path to the project folder."
    )

    # generate-spec command
    generate_spec_parser = subparsers.add_parser(
        "generate-spec",
        help="Generate a draft project-specific grading specification."
    )

    generate_spec_parser.add_argument(
        "project_path",
        help="Path to the project folder."
    )
    generate_spec_parser.add_argument(
        "--from-response",
        help=("Use a saved model response (e.g. grader\\invalid_spec_response_*.json "
              "from an earlier run) instead of a new AI request."),
    )

    # approve-spec command
    approve_spec_parser = subparsers.add_parser(
        "approve-spec",
        help="Approve an instructor-reviewed grading specification."
    )

    approve_spec_parser.add_argument(
        "spec_path",
        help="Path to the draft grading specification."
    )

    approve_spec_parser.add_argument(
        "--allow-unresolved",
        action="store_true",
        help="Allow approval even when unresolved ambiguities remain."
    )

    # prepare-submissions command
    prepare_parser = subparsers.add_parser(
        "prepare-submissions",
        help="Prepare and anonymize student submissions."
    )

    prepare_parser.add_argument(
        "project_path",
        help="Path to the project folder."
    )

    checks_parser = subparsers.add_parser(
        "refresh-submission-checks",
        help="Check original filenames locally without replacing anonymized submissions.",
    )
    checks_parser.add_argument("project_path", help="Path to the project folder.")

    # grade-submissions command
    grade_parser = subparsers.add_parser(
        "grade-submissions",
        help="Create preliminary grading reports for anonymized submissions."
    )

    grade_parser.add_argument(
        "project_path",
        help="Path to the project folder."
    )

    grade_parser.add_argument(
        "--model",
        help=(
            "Responses API model override. Defaults to OPENAI_MODEL when set, "
            f"otherwise {DEFAULT_MODEL}."
        ),
    )

    grade_parser.add_argument(
        "--rounding-policy",
        choices=sorted(ROUNDING_POLICIES),
        default=DEFAULT_ROUNDING_POLICY,
        help="Task/project rounding policy for new preliminary grades.",
    )
    grade_parser.add_argument('--resume', action='store_true',
                              help='Reuse saved responses only when model and complete inputs match.')
    grade_parser.add_argument('--retry-failed', action='store_true',
                              help='With --resume, retry only failed responses; reuse successful ones.')

    recovery_parser = subparsers.add_parser(
        "recover-grading", help="Recover saved model responses offline; invalid results remain unscored.",
    )
    recovery_parser.add_argument("project_path", help="Path to the project folder.")
    recovery_parser.add_argument("--response-pattern", required=True,
                                 help="Filename pattern in grader/debug_responses; one response per student.")
    recovery_parser.add_argument("--rounding-policy", choices=sorted(ROUNDING_POLICIES),
                                 default=DEFAULT_ROUNDING_POLICY)

    report_parser = subparsers.add_parser(
        "generate-report", help="Create a named instructor review CSV with blank approval fields.",
    )
    report_parser.add_argument("project_path", help="Path to the project folder.")
    report_parser.add_argument("--run", help="Run version; defaults to the latest grading run.")
    report_parser.add_argument(
        "--template-comments", action="store_true",
        help="Write the short comments from the task scores without the model.")
    report_parser.add_argument("--model", help="Model for the comments. Default: OPENAI_MODEL.")
    report_parser.add_argument("--open", action="store_true",
                               help="Open the report in the default spreadsheet application.")

    # finalize-grading command
    finalize_parser = subparsers.add_parser(
        "finalize-grading",
        help="Create offline instructor and student-facing final reports.",
    )

    finalize_parser.add_argument(
        "project_path",
        help="Path to the project folder."
    )

    finalize_parser.add_argument(
        "--run",
        required=True,
        help="Baseline run version."
    )

    score_source = finalize_parser.add_mutually_exclusive_group(required=True)
    score_source.add_argument(
        "--score",
        action="append",
        help="Approved score as Student_###=POINTS.",
    )
    score_source.add_argument('--scores-file',
                              help='Reviewed CSV with student_id and filled total_instructor_score columns.')

    finalize_parser.add_argument(
        "--criterion-score",
        action="append",
        default=[],
        help="Criterion override as Student_###:CRITERION_ID=POINTS.",
    )
    finalize_parser.add_argument(
        "--accept-instructor-totals",
        action="store_true",
        help=argparse.SUPPRESS,     # Now the default; kept so older commands still work.
    )
    finalize_parser.add_argument(
        "--brightspace-template",
        help=("Grades export downloaded from Brightspace for this grade item "
              "(key field Username, Points grade). Also writes the grades import CSV."),
    )
    finalize_parser.add_argument(
        "--grade-item",
        help="Brightspace grade item name, if the export has several.",
    )

    # adjust-grades command
    adjust_parser = subparsers.add_parser(
        "adjust-grades",
        help=("Final adjustments in plain words (a curve, raising grades, comment "
              "wording): writes the next instructor_review_v###.csv with adjusted "
              "grades and short comments for you to check."),
    )
    adjust_parser.add_argument("project_path", help="Path to the project folder.")
    adjust_parser.add_argument("--run", required=True, help="Grading run, e.g. run_v002.")
    what = adjust_parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--instructions",
                      help='The adjustments in your words, in quotes, e.g. "Curve so the '
                           'lowest grade is at least 75 and the average at least 90."')
    what.add_argument("--instructions-file",
                      help="A text file with the adjustments in your words.")
    what.add_argument("--plan-file",
                      help="Advanced: a ready adjustment plan (JSON, "
                           "schemas/grade_adjustment_plan.schema.json); no model call.")
    adjust_parser.add_argument(
        "--from", dest="source_review",
        help="Review file to start from. Default: the run's latest instructor_review_v###.csv.")
    adjust_parser.add_argument(
        "--restart", action="store_true",
        help="Ignore earlier rounds' instructions and hand edits; start a new plan.")
    adjust_parser.add_argument(
        "--template-comments", action="store_true",
        help="Write short comments from the task scores without the model.")
    adjust_parser.add_argument("--model", help="Model for this command. Default: OPENAI_MODEL.")

    # export-brightspace command
    export_parser = subparsers.add_parser(
        "export-brightspace",
        help=("Write a Brightspace grades import CSV from a finalization, using a "
              "grades export downloaded from Brightspace as the template."),
    )
    export_parser.add_argument("project_path", help="Path to the project folder.")
    export_parser.add_argument("--run", required=True, help="Grading run, e.g. run_v002.")
    export_parser.add_argument(
        "--template", required=True,
        help="Grades export from Brightspace (key field Username, Points grade).")
    export_parser.add_argument(
        "--finalization", help="Finalization folder, e.g. finalization_v001. Default: latest.")
    export_parser.add_argument(
        "--grade-item", help="Brightspace grade item name, if the export has several.")

    # archive-grading command
    archive_parser = subparsers.add_parser(
        "archive-grading",
        help=("Set grading runs aside in grader\\archive\\ (never deleted), "
              "for example so prepare-submissions can run again."),
    )
    archive_parser.add_argument("project_path", help="Path to the project folder.")
    archive_parser.add_argument(
        "--run",
        action="append",
        help=("Grading run to archive, e.g. run_v001; repeat for several. "
              "Default: all runs. Saved responses are archived once no run is left."),
    )
    archive_parser.add_argument(
        "--reason",
        help="Why the runs are set aside; kept in the archive record.",
    )

    # check-setup command
    check_setup_parser = subparsers.add_parser(
        "check-setup",
        help="Check the virtual environment, .env, projects folder and API access."
    )

    check_setup_parser.add_argument(
        "--skip-api",
        action="store_true",
        help="Do not make the test API request.",
    )

    args = parser.parse_args()

    # command handling section
    if args.command == "init-project":
        try:
            plan = init_project(args.project_name, dry_run=args.dry_run)
        except ProjectInitializationError as error:
            print()
            print(error)
            raise SystemExit(1)

        if plan.get("location_note"):
            print()
            print(plan["location_note"])

        project_path = plan["project_path"]
        placed_count = sum(
            sum(count_items(plan, action))
            for action in ("move", "extract", "already_present")
        )

        if args.dry_run:
            print_init_dry_run(plan)
            return

        print()
        print("Project initialized successfully:")
        print(f"  {project_path}")
        print()

        if plan["missing_subfolders"]:
            print("Created folders:")
            for folder_name in plan["missing_subfolders"]:
                print(f"  - {folder_name}\\")
        else:
            print("All standard folders already existed.")

        if plan["exists"]:
            print_init_changes(plan, dry_run=False)

        print()
        print("Before continuing:")
        print("  1. Place the official assignment instructions in project\\")
        print("  2. Place any instructor-provided datasets in datasets\\")
        if placed_count:
            print("  3. Confirm that submissions\\ holds every Brightspace submission folder")
        else:
            print("  3. Place downloaded Brightspace submissions in submissions\\")

        print_next_command(
            f'python -m ai_grader inspect "{project_path}"'
        )

    elif args.command == "prepare-project":
        print(describe_model())
        result = prepare_project(args.project_path)

        print()
        print("Draft project preparation artifacts written:")
        for path in result["output_paths"].values():
            print(f"  - {path}")

        if result["limitations"]:
            print()
            print("Dataset limitations:")
            for limitation in result["limitations"]:
                print(f"  - {limitation}")

        print()
        print("Instructor review required before continuing.")
        print()
        print("Please review:")
        print("  - project\\project_instructions.md")
        print("  - rubric\\instructor_rubric.md")
        print("  - reference\\reference_solution.md")
        print()
        print("Confirm that:")
        print("  - the project requirements match the original assignment;")
        print("  - the rubric point allocations are correct;")
        print("  - the reference solution is technically correct; and")
        print("  - no new student requirements were introduced.")

        print_next_command(
            f'python -m ai_grader generate-spec "{args.project_path}"'
        )

    elif args.command == "validate":
        schema_path = (
            Path(__file__).resolve().parents[2]
            / "schemas"
            / "grading_spec.schema.json"
        )

        validate_grading_spec(
            args.spec_path,
            schema_path
        )

        print()
        print("Grading specification is valid.")

    elif args.command == "inspect":
        summary = inspect_project(args.project_path)
        project_path = Path(args.project_path).resolve()

        print()
        print(f"Project: {summary['project_path']}")
        print()

        missing_folders = []

        for folder_name, info in summary["folders"].items():
            if info["exists"]:
                print(
                    f"{folder_name}: "
                    f"{info['file_count']} file(s)"
                )

                for file_path in info["files"]:
                    print(f"  - {file_path}")

            else:
                missing_folders.append(folder_name)
                print(f"{folder_name}: MISSING")

        print()
        print("Project inspection complete.")

        if missing_folders:
            print()
            print("Workflow status: project structure is incomplete.")
            print()
            print("Fix the missing project folders before continuing:")
            for folder_name in missing_folders:
                print(f"  - {folder_name}\\")
            print()
            print(
                "Run init-project with this project's name from the workspace "
                "root to add the missing folders; existing files are kept. "
                "Add --dry-run to preview."
            )

        else:
            prep_paths = preparation_artifacts(project_path)
            existing_prep = {
                name: path
                for name, path in prep_paths.items()
                if path.exists()
            }

            spec_path = find_latest_grading_spec(project_path)
            spec_status = load_spec_status(spec_path)

            manifest_path = project_path / "grader" / "submission_manifest.json"
            student_map_path = project_path / "grader" / "student_map.json"
            anonymized_path = project_path / "grader" / "anonymized_submissions"

            submissions_prepared = (
                manifest_path.is_file()
                and student_map_path.is_file()
                and anonymized_path.is_dir()
            )

            grading_run = latest_grading_run(project_path)
            finalization = latest_finalization_for_run(project_path, grading_run)

            print()

            if not existing_prep and spec_path is None:
                print("Workflow status: ready for project preparation.")
                print()
                print("Before continuing, confirm that:")
                print("  - project\\ contains the official assignment materials;")
                print("  - datasets\\ contains any instructor-provided datasets; and")
                print("  - submissions\\ contains the downloaded student submissions.")

                print_next_command(
                    f'python -m ai_grader prepare-project "{args.project_path}"'
                )

            elif len(existing_prep) != len(prep_paths):
                print("Workflow status: project preparation is incomplete.")
                print()
                print("Expected preparation files:")
                for name, path in prep_paths.items():
                    state = "FOUND" if path.exists() else "MISSING"
                    print(f"  - {state}: {path}")
                print()
                print(
                    "Do not continue until the three preparation artifacts "
                    "are present and have been reviewed."
                )

            elif spec_path is None:
                print("Workflow status: preparation artifacts are ready for review.")
                print()
                print("Please review:")
                for path in prep_paths.values():
                    print(f"  - {path}")
                print()
                print("Confirm that:")
                print("  - the project requirements match the original assignment;")
                print("  - the rubric point allocations are correct;")
                print("  - the reference solution is technically correct; and")
                print("  - no new student requirements were introduced.")

                print_next_command(
                    f'python -m ai_grader generate-spec "{args.project_path}"'
                )

            elif spec_status == "draft":
                unresolved = load_unresolved_ambiguities(spec_path)

                print("Workflow status: draft grading specification awaiting approval.")
                print()
                print("Please review:")
                print(f"  - {spec_path}")
                print()
                print("Confirm that:")
                print("  - task names and point totals are correct;")
                print("  - grading criteria match the reviewed rubric;")
                print("  - evidence requirements are appropriate; and")
                print("  - unresolved ambiguities have been reviewed.")

                if unresolved:
                    print()
                    print(
                        f"Unresolved grading decisions: {len(unresolved)}"
                    )
                    for ambiguity in unresolved:
                        ambiguity_id = ambiguity.get("ambiguity_id", "UNKNOWN")
                        description = ambiguity.get(
                            "description",
                            "No description provided.",
                        )
                        print(f"  - {ambiguity_id}: {description}")

                    print()
                    print(
                        "Approval will be blocked until these ambiguities are "
                        "resolved, unless you explicitly choose --allow-unresolved."
                    )

                print_next_command(
                    f'python -m ai_grader approve-spec "{spec_path}"'
                )

            elif spec_status not in {"approved", "draft"}:
                print("Workflow status: grading specification needs attention.")
                print()
                print(f"Specification found: {spec_path}")
                print(
                    "Its status could not be recognized as 'draft' or 'approved'."
                )
                print("Review or validate the specification before continuing.")

                print_next_command(
                    f'python -m ai_grader validate "{spec_path}"'
                )

            elif spec_status == "approved" and not submissions_prepared:
                print("Workflow status: grading specification approved.")
                print()
                print("Approved specification:")
                print(f"  - {spec_path}")
                print()
                print(
                    "Next, prepare and anonymize the student submissions."
                )

                print_next_command(
                    f'python -m ai_grader prepare-submissions "{args.project_path}"'
                )

            elif submissions_prepared and grading_run is None:
                print("Workflow status: anonymized submissions are ready for grading.")
                print()
                print("Review before grading:")
                print(f"  - {manifest_path}")
                print(f"  - {anonymized_path}")
                print()
                print(
                    "Keep student_map.json private; it contains the identity mapping."
                )

                print_next_command(
                    f'python -m ai_grader grade-submissions "{args.project_path}"'
                )

            elif grading_run is not None and finalization is None:
                json_path = grading_run / "grading_results.json"
                csv_path = grading_run / "preliminary_grading_report.csv"

                run_data = json.loads(json_path.read_text(encoding="utf-8")) if json_path.is_file() else {}
                invalid_ids = [result['student_id'] for result in run_data.get('results', [])
                               if result.get('validation_status') == 'invalid_model_response']
                if invalid_ids:
                    print("Workflow status: saved-response validation review required.")
                    print("Unscored submissions: " + ', '.join(invalid_ids))
                    print(f"Review: {csv_path}")
                    print(f"Saved response and validation details: {json_path}")
                    print("Correct and revalidate the invalid responses before finalization.")
                    return

                print("Workflow status: preliminary grading completed.")
                print()
                print("Instructor review required before finalization.")
                print()
                print("Please review:")
                if csv_path.exists():
                    print(f"  - {csv_path}")
                if json_path.exists():
                    print(f"  - {json_path}")
                print()
                print(
                    "Approve or adjust the criterion scores and final score "
                    "for each student."
                )
                print()
                print_next_command(
                    f'python -m ai_grader generate-report '
                    f'"{args.project_path}" --run {grading_run.name} --open'
                )

            else:
                print("Workflow status: grading has been finalized.")
                print()
                print("Latest finalization:")
                print(f"  - {finalization}")
                print()
                print(
                    "Review the final instructor summary and student feedback "
                    "before entering grades in Brightspace."
                )

    elif args.command == "continue":
        try:
            kind, target = resolve_status_target(args.project, Path.cwd())
            if kind != "project":
                raise StatusError("Name the project, for example: "
                                  "python -m ai_grader continue mspe_49600_fa26_prj3")
            print(describe_model(args.model))
            print()
            state = continue_project(target, approve=args.approve, model=args.model,
                                     out_of=args.out_of)
        except StatusError as error:
            print(f"continue: {error}")
            raise SystemExit(1)
        except ContinueStopped as error:
            print()
            print(f"Stopped: {error}")
            print()
            print(format_project_status(project_status(target)))
            raise SystemExit(1)
        except Exception as error:
            if not is_api_error(error):
                raise
            print()
            print("Stopped: the OpenAI API refused the request "
                  f"({describe_api_error(error)}). Everything finished so far is kept; "
                  "run continue again when the API is available.")
            raise SystemExit(1)
        print(format_project_status(state))

    elif args.command == "status":
        try:
            kind, target = resolve_status_target(args.project, Path.cwd())
            if kind == "project":
                status = project_status(target)
                print(json.dumps(status, indent=2) if args.json
                      else format_project_status(status))
            else:
                overview = projects_overview(target)
                print(json.dumps({"projects_path": str(target), "projects": overview},
                                 indent=2) if args.json
                      else format_overview(target, overview))
        except StatusError as error:
            print(f"Status: {error}")
            raise SystemExit(1)

    elif args.command == "manifest":
        output_path, manifest = write_project_manifest(
            args.project_path
        )

        print()
        print(f"Project manifest written to: {output_path}")
        print(f"Files inventoried: {manifest['total_files']}")
        print(
            f"Submission folders: "
            f"{manifest['submission_count']}"
        )

    elif args.command == "generate-spec":
        schema_path = (
            Path(__file__).resolve().parents[2]
            / "schemas"
            / "grading_spec.schema.json"
        )

        if args.from_response:
            print(f"No AI request: using the saved response {args.from_response}")
        else:
            print(describe_model())
        try:
            output_path, spec = generate_grading_spec(
                args.project_path,
                schema_path,
                response_path=args.from_response,
            )
        except FileNotFoundError as error:
            print(f"generate-spec: {error}")
            raise SystemExit(1)
        except InvalidSpecResponseError as error:
            print()
            print("The generated grading specification failed validation.")
            print("No draft specification was written.")
            print()
            print("Problems:")
            for message in error.messages[:20]:
                print(f"  - {message}")
            if len(error.messages) > 20:
                print(f"  ... and {len(error.messages) - 20} more")
            print()
            if error.saved_again:
                print("The model's raw response was saved to:")
                print(f"  {error.response_path}")
                print()
            print("Rerun generate-spec to try again.")
            raise SystemExit(1)

        print()
        print(
            f"Draft grading specification written to: "
            f"{output_path}"
        )
        print(f"Tasks generated: {len(spec['tasks'])}")
        print("Grading specification passed schema validation.")
        filled = derived_presence_deliverables(spec)
        if filled:
            print(f"File-presence patterns filled in by AI Grader for "
                  f"{len(filled)} deliverable(s): {', '.join(filled)}")

        print()
        print("Instructor review required before approval.")
        print()
        print("Please review:")
        print(f"  - {output_path}")
        print()
        print("Confirm that:")
        print("  - task names and point totals are correct;")
        print("  - grading criteria match the reviewed rubric; and")
        print("  - no unresolved or unintended requirements remain.")

        unresolved = [
            ambiguity
            for ambiguity in spec.get("known_ambiguities", [])
            if ambiguity.get("status") == "unresolved"
        ]

        if unresolved:
            print()
            print(f"Unresolved grading decisions: {len(unresolved)}")
            for ambiguity in unresolved:
                ambiguity_id = ambiguity.get("ambiguity_id", "UNKNOWN")
                description = ambiguity.get(
                    "description",
                    "No description provided.",
                )
                print(f"  - {ambiguity_id}: {description}")

            print()
            print(
                "Resolve these decisions in the draft specification before "
                "approval, or explicitly approve them with --allow-unresolved."
            )

        print_next_command(
            f'python -m ai_grader approve-spec "{output_path}"'
        )

    elif args.command == "approve-spec":
        schema_path = (
            Path(__file__).resolve().parents[2]
            / "schemas"
            / "grading_spec.schema.json"
        )

        approved_by = os.getenv(
            "GRADER_INSTRUCTOR_NAME"
        )

        if not approved_by:
            raise RuntimeError(
                "GRADER_INSTRUCTOR_NAME was not found. "
                "Add it to the local .env file."
            )

        try:
            output_path, spec, unresolved = approve_grading_spec(
                args.spec_path,
                schema_path,
                approved_by=approved_by,
                allow_unresolved=args.allow_unresolved,
            )
        except RuntimeError as exc:
            message = str(exc)

            if "contains unresolved ambiguities" not in message:
                raise

            spec_path = Path(args.spec_path).resolve()

            print()
            print("Grading specification was NOT approved.")
            print()
            print(message)
            print()
            print("Review and resolve the grading decisions in:")
            print(f"  - {spec_path}")
            print()
            print("After resolving them, run:")
            print()
            print(
                f'python -m ai_grader approve-spec "{spec_path}"'
            )
            print()
            print(
                "If you intentionally accept the remaining ambiguities, "
                "you may instead run:"
            )
            print()
            print(
                f'python -m ai_grader approve-spec "{spec_path}" '
                "--allow-unresolved"
            )
            return

        print()
        print(
            f"Grading specification approved: "
            f"{output_path}"
        )
        print(
            f"Approved by: "
            f"{spec['approval']['approved_by']}"
        )

        if unresolved:
            print(
                f"Warning: approved with "
                f"{len(unresolved)} unresolved ambiguity/ambiguities."
            )

        project_path = project_path_from_spec(args.spec_path)
        if (project_path / "grader" / "anonymized_submissions").is_dir():
            next_step = "refresh-submission-checks"
        else:
            next_step = "prepare-submissions"
        print_next_command(
            f'python -m ai_grader {next_step} "{project_path}"'
        )

    elif args.command == "prepare-submissions":
        replacing = bool(previous_preparation_paths(
            Path(args.project_path).resolve() / "grader"
        ))
        try:
            manifest_path, map_path, manifest = (
                write_submission_manifest(
                    args.project_path
                )
            )
        except SubmissionsAlreadyGradedError as error:
            print()
            print(error)
            print()
            print("To grade again with the current preparation, run grade-submissions.")
            print("To prepare again anyway, set the grading runs and saved responses")
            print("aside first (they are moved to grader\\archive\\, not deleted):")
            print_next_command(
                f'python -m ai_grader archive-grading "{args.project_path}"'
            )
            raise SystemExit(1)

        anonymized_path = (
            Path(args.project_path).resolve()
            / "grader"
            / "anonymized_submissions"
        )

        print()
        if replacing:
            print("Replaced the earlier anonymized submissions, manifest and "
                  "student map (the project had not been graded).")
        print(
            f"Submission manifest written to: "
            f"{manifest_path}"
        )
        print(
            f"Student map written to: "
            f"{map_path}"
        )
        print(
            f"Submissions found: "
            f"{manifest['submission_count']}"
        )
        print(
            "Anonymized artifacts written beneath: "
            f"{anonymized_path}"
        )

        merged = [submission for submission in manifest["submissions"]
                  if submission.get("attempt_count", 1) > 1]
        if merged:
            print()
            print("Students with several attempts (files merged; newest copy kept):")
            for submission in merged:
                print(f"  {submission['student_id']}: "
                      f"{submission['attempt_count']} attempts merged, "
                      f"{submission['files_replaced_by_newer_attempts']} "
                      "file(s) replaced by a newer attempt")

        archive_lines = []
        for submission in manifest["submissions"]:
            for file_info in submission["files"]:
                archive = file_info.get("archive_extraction")
                if archive is None:
                    continue
                where = ("GitHub repository"
                         if file_info.get("source") == "github_repository" else "submission")
                line = (f"  {submission['student_id']}: ZIP in {where}: "
                        f"{archive['status']}, {archive['files_added']} file(s) added")
                if archive["identical_to_artifacts"]:
                    line += (f", {len(archive['identical_to_artifacts'])} identical "
                             "to other files (not repeated)")
                if archive["status"] != "extracted" or archive["nested_archives_not_extracted"]:
                    line += " - needs review"
                archive_lines.append(line)
        if archive_lines:
            print()
            print("ZIP archives extracted (originals unchanged):")
            for line in archive_lines:
                print(line)

        unparsed_count = manifest.get("unparsed_folder_count", 0)
        if unparsed_count:
            print()
            print(
                f"Warning: {unparsed_count} submission folder(s) could not be parsed."
            )
            print("Review the submission manifest before grading.")

        repositories = manifest.get("repository_evidence")
        if repositories:
            print()
            print("GitHub repositories linked in submissions\\index.html "
                  "or in the students' PDF or notebook text:")
            print(f"  Students with repository links: "
                  f"{repositories['students_with_repository_urls']}")
            print(f"  Students without repository links: "
                  f"{repositories['students_without_repository_urls']}")
            from_documents = repositories.get(
                "students_with_repository_urls_from_documents", [])
            if from_documents:
                print("  Links taken from PDF or notebook text (no link in "
                      "index.html; flagged for review):")
                for student_id in from_documents:
                    print(f"    - {student_id}")
            for status, count in repositories["fetch_status_counts"].items():
                print(f"  {status.replace('_', ' ')}: {count}")
            missing = repositories["students_without_recognized_repository_link"]
            if missing:
                print("  No recognized repository link:")
                for student_id, reason in missing.items():
                    print(f"    - {student_id}: {NO_LINK_REASONS[reason]}")
            candidates = repositories["candidate_repositories_for_instructor_review"]
            if candidates:
                print("  Possible repositories for instructor review (not fetched or graded):")
                for student_id, count in candidates.items():
                    print(f"    - {student_id}: {count} candidate(s)")
            unmatched = repositories["index_entries_with_github_links_not_matched"]
            if unmatched:
                print(f"  Warning: {unmatched} index.html entr"
                      f"{'y' if unmatched == 1 else 'ies'} with GitHub links "
                      "could not be matched to exactly one student; their "
                      "repositories were not fetched.")
            left = repositories.get("temporary_folders_not_removed")
            if left:
                print("  Note: another program (often antivirus or an editor) was still "
                      "using these temporary download folders, so they were not deleted: "
                      + ", ".join(f"grader\\{name}" for name in left)
                      + ". Nothing is wrong with the results. The next prepare-submissions "
                      "run removes them, or delete them yourself later.")
            print("  Graded repository files are the last commit at or before "
                  "each submission time. Facts and files are in each student's "
                  "anonymized folder; current repository states are kept in "
                  "grader\\repository_current (not graded); owners, URLs and "
                  "candidates are kept privately in grader\\repository_map.json.")

        print()
        print("Review before grading:")
        print(f"  - {manifest_path}")
        print(f"  - {anonymized_path}")
        print()
        print("Keep student_map.json private; it contains the identity mapping.")

        print_next_command(
            f'python -m ai_grader grade-submissions "{args.project_path}"'
        )

    elif args.command == "refresh-submission-checks":
        manifest_path, manifest = refresh_submission_checks(args.project_path)
        print(f"Original filename checks refreshed for {manifest['submission_count']} submissions.")
        print(f"Manifest: {manifest_path}")
        print_next_command(f'python -m ai_grader grade-submissions "{args.project_path}"')

    elif args.command == "grade-submissions":
        print(describe_model(args.model))
        run_path, json_path, csv_path, run = grade_submissions(
            args.project_path,
            model=args.model,
            rounding_policy=args.rounding_policy,
            resume=args.resume,
            retry_failed=args.retry_failed,
        )

        print()
        print(f"Preliminary grading run written to: {run_path}")
        print(f"Structured results: {json_path}")
        print(f"Instructor review report: {csv_path}")
        print(f"Submissions graded: {run['submission_count']}")
        print("Final instructor scores were not assigned.")
        execution = run.get('batch_execution', {})
        if execution:
            print(f"New API calls: {execution['api_calls_made']}; reused responses: {execution['reused_responses']}")
        if run.get('unscored_submission_count'):
            print(f"Unscored submissions needing review: {run['unscored_submission_count']}")
            print('Valid submissions were saved. Resolve flagged responses before finalization.')
            return

        print()
        print("Instructor review required before finalization.")
        print()
        print("Please review:")
        print(f"  - {csv_path}")
        print(f"  - {json_path}")
        print()
        print("Approve or adjust the criterion scores and final scores for each student.")
        print()
        print_next_command(
            f'python -m ai_grader generate-report "{args.project_path}" '
            f'--run {Path(run_path).name} --open'
        )

    elif args.command == "recover-grading":
        run_path, json_path, csv_path, run = recover_grading(
            args.project_path, args.response_pattern, rounding_policy=args.rounding_policy,
        )
        print(f"Recovered preliminary run: {run_path}")
        print(f"Structured results: {json_path}")
        print(f"Instructor review report: {csv_path}")
        print("New API calls: 0")
        for result in run['results']:
            if result.get('validation_status') == 'invalid_model_response':
                print(f"{result['student_id']}: UNSCORED — {result['validation_error']}")
            else:
                print(f"{result['student_id']}: preliminary score {result['total_agent_score']:g}")
        if run.get('unscored_submission_count'):
            print("Invalid saved responses require correction and revalidation before finalization.")
        print("Review the saved-response provenance and feedback before approving any scores.")
        print_next_command(
            f'python -m ai_grader generate-report "{args.project_path}" '
            f'--run {Path(run_path).name} --open'
        )

    elif args.command == "generate-report":
        stats = {}
        try:
            if not args.template_comments:
                print(describe_model(args.model))
            report_path = generate_review_report(
                args.project_path, args.run, use_model_comments=not args.template_comments,
                model=args.model, comment_stats=stats)
        except (ValueError, OSError, KeyError, RuntimeError) as error:
            print()
            print(f"No review file written: {error}")
            raise SystemExit(1)
        except Exception as error:
            if not is_api_error(error):
                raise
            print()
            print("No review file written: the OpenAI API refused the request "
                  f"({describe_api_error(error)}). Use --template-comments to write the "
                  "comments from the task scores instead.")
            raise SystemExit(1)
        print(f"Review file: {report_path}")
        print(f"Short comments: {stats.get('ai', 0)} written by the model, "
              f"{stats.get('template', 0)} from the task scores")
        if stats.get("deductions"):
            print(f"Deductions listed for the students' comments: {stats['deductions']}"
                  + (f" ({stats['label_fallbacks']} labels taken from the rubric text)"
                     if stats.get("label_fallbacks") else ""))
        if stats.get("carried_over"):
            print(f"Kept what you entered in {stats['carried_from']} for "
                  f"{stats['carried_over']} student(s): your grades, comments and "
                  "adjustment reasons.")
            if stats.get("carried_from_adjusted"):
                print("  That file had an adjustment round (curve); run adjust-grades again "
                      "if you still want it.")
        print()
        print("In the file, total_agent_score is the AI grade. Enter your grade in "
              "total_instructor_score for every student (copy the AI grade where you "
              "agree) and check final_comment. 'deductions' lists every lost point for the "
              "student's comment; you can reword it. If your grade differs from the AI "
              "grade (for example a late penalty), say why in adjustment_reason (e.g. "
              "'Late submission'). Save as CSV UTF-8. AI grades stay preliminary until "
              "you finalize.")
        print("Then create the final CSV (Student Name, Username, Grade, Comment):")
        print_next_command(
            f'python -m ai_grader finalize-grading "{args.project_path}" '
            f'--run {report_path.parent.name} --scores-file "{report_path}"')
        print()
        print("Optional, before finalizing: a curve or other adjustment in your words, "
              "for example:")
        print()
        print(f'python -m ai_grader adjust-grades "{args.project_path}" '
              f'--run {report_path.parent.name} --instructions "Curve so the average is '
              'at least 90."')
        if args.open:
            try:
                open_report(report_path)
            except (OSError, subprocess.SubprocessError) as error:
                print(f"Report saved, but could not open it automatically: {error}")

    elif args.command == "adjust-grades":
        try:
            instructions, plan = args.instructions, None
            if args.instructions_file:
                instructions = Path(args.instructions_file).read_text(encoding="utf-8-sig")
            if args.plan_file:
                plan = json.loads(Path(args.plan_file).read_text(encoding="utf-8-sig"))
            if instructions is not None or not args.template_comments:
                print(describe_model(args.model))
            summary = adjust_grades(
                args.project_path, args.run, instructions=instructions, plan=plan,
                source_review=args.source_review, restart=args.restart,
                use_model_comments=not args.template_comments, model=args.model)
        except (AdjustmentError, OSError, json.JSONDecodeError, RuntimeError) as error:
            print()
            print(f"No grades were adjusted: {error}")
            raise SystemExit(1)
        except Exception as error:
            if not is_api_error(error):
                raise
            print()
            print("No grades were adjusted: the OpenAI API refused the request "
                  f"({describe_api_error(error)}). Nothing was written.")
            print("Without the API you can still adjust with a ready plan and "
                  "comments built from the task scores: --plan-file PLAN.json "
                  "--template-comments.")
            raise SystemExit(1)
        print_adjustment_summary(summary)
        print()
        print(f"Review file with adjusted grades: {summary['path']}")
        print("Open it and check adjusted_grade and final_comment. You can edit either "
              "by hand; your edits are kept in later rounds.")
        print()
        print("To change something, describe it (the earlier instructions still apply):")
        print()
        print(f'python -m ai_grader adjust-grades "{args.project_path}" --run {args.run} '
              '--instructions "..."')
        print_next_command(
            f'python -m ai_grader finalize-grading "{args.project_path}" '
            f'--run {args.run} --scores-file "{summary["path"]}"')

    elif args.command == "finalize-grading":
        decisions = None
        try:
            if args.scores_file:
                approved_scores, decisions = review_decisions(args.scores_file)
                if approved_scores is None:
                    approved_scores = load_approved_scores(args.scores_file)
            else:
                approved_scores = {}
        except (AdjustmentError, ValueError, OSError) as error:
            print()
            print(f"Not finalized: {error}")
            raise SystemExit(1)
        try:
            feedback_edits = (feedback_edits_from_review(args.scores_file, args.project_path,
                                                         args.run)
                              if args.scores_file else {})
        except (ValueError, OSError, KeyError) as error:
            print()
            print(f"Not finalized: {error}")
            raise SystemExit(1)
        if decisions is not None and args.score:
            parser.error("--score can't be combined with an adjusted review file; "
                         "change total_instructor_score and run adjust-grades again.")
        for item in args.score or []:
            student_id, score = item.split("=", 1)
            approved_scores[student_id] = float(score)

        overrides = {}
        for item in args.criterion_score:
            key, score = item.split("=", 1)
            student_id, criterion_id = key.split(":", 1)
            overrides[(student_id, criterion_id)] = float(score)

        try:
            output_path, csv_path, txt_paths, validation = finalize_grading(
                args.project_path,
                args.run,
                approved_scores,
                overrides,
                decisions,
                True,       # Your total is kept; a difference from the tasks is recorded.
                feedback_edits,
            )
        except (ValueError, OSError, KeyError) as error:
            print()
            print(f"Not finalized: {error}")
            raise SystemExit(1)

        print()
        print(f"Finalization written to: {output_path}")
        # File names below hold no student names; the folder's files do.
        print(f"Final CSV for Brightspace (Student Name, Username, Grade, Comment): "
              f"{FINAL_CSV_FILENAME}")
        if decisions is not None:
            differ = [(sid, d["ai_grade"], approved_scores[sid])
                      for sid, d in sorted(decisions.items())
                      if d.get("ai_grade") is not None
                      and abs(d["ai_grade"] - approved_scores[sid]) > 1e-9]
            print(f"  Your grade differs from the AI grade for {len(differ)} of "
                  f"{len(decisions)} student(s)" + (":" if differ else "."))
            for sid, ai_grade, yours in differ:
                print(f"    {sid}: AI {ai_grade:g} -> yours {yours:g} ({yours - ai_grade:+g})")
            adjusted = sum(1 for sid, d in decisions.items()
                           if abs(d["final_grade"] - approved_scores[sid]) > 1e-9)
            by_hand = sum(1 for d in decisions.values() if d["grade_edited_by_hand"])
            comments_by_hand = sum(1 for d in decisions.values() if d["comment_edited_by_hand"])
            if adjusted:
                print(f"  Students with an adjusted grade (curve or other adjustment): "
                      f"{adjusted} of {len(decisions)}")
            if by_hand or comments_by_hand:
                print(f"  Edited by hand in the review file: {by_hand} grade(s), "
                      f"{comments_by_hand} comment(s)")
        with csv_path.open(encoding="utf-8", newline="") as stream:
            summary_rows = list(csv.DictReader(stream))
        changed_totals = sum(1 for row in summary_rows
                             if abs(float(row["instructor_total_adjustment"] or 0)) > 1e-9)
        flagged = [row["anonymous_student_id"] for row in summary_rows if row.get("flag")]
        if flagged:
            print(f"  Notes meant for you were left out of the student feedback for "
                  f"{len(flagged)} student(s) ({', '.join(sorted(flagged))}); they are in "
                  "the flag column of the instructor summary.")
        edited_feedback = sum(len(items) for items in feedback_edits.values())
        if edited_feedback:
            print(f"  Task feedback you edited in the review file: {edited_feedback}")
        if changed_totals:
            print(f"  Recorded as instructor adjustments to the task totals: {changed_totals}")
        unreadable = validation.get("comments_with_unreadable_deductions")
        if unreadable:
            print(f"  Deductions written in a way AI Grader couldn't read as 'label (-points)' "
                  f"for {len(unreadable)} student(s) ({', '.join(unreadable)}): their comments "
                  "list them as written, without the line that makes the numbers add up.")
        print(f"Instructor summary (itemized): {csv_path.name}")
        print(f"Student feedback files: {len(txt_paths)} (one per student)")
        print(f"Feedback for Brightspace: {FEEDBACK_CSV_FILENAME}, "
              f"{FEEDBACK_TEXT_FILENAME} (by last name)")
        print(f"Offline validation: {json.dumps(validation, sort_keys=True)}")
        if args.brightspace_template:
            try:
                summary = export_brightspace(
                    args.project_path, args.run, args.brightspace_template,
                    output_path.name, args.grade_item)
            except (BrightspaceError, OSError) as error:
                print()
                print(f"Brightspace grades CSV not written: {error}")
                print("The finalization above is complete; fix the export and run "
                      "export-brightspace.")
                raise SystemExit(1)
            print_brightspace_summary(summary)
        print()
        print("Grading workflow complete.")
        print("Review the final instructor summary and student feedback before")
        print("entering grades in Brightspace. Nothing has been uploaded.")
        if not args.brightspace_template:
            print()
            print("To make the Brightspace grades import CSV, export this grade item "
                  "from Brightspace (Grades > Export: key field Username, Points grade) "
                  "and run:")
            print()
            print(f'python -m ai_grader export-brightspace "{args.project_path}" '
                  f'--run {args.run} --template "PATH_TO_EXPORT.csv"')

    elif args.command == "export-brightspace":
        try:
            summary = export_brightspace(args.project_path, args.run, args.template,
                                         args.finalization, args.grade_item)
        except (BrightspaceError, OSError) as error:
            print()
            print(f"Brightspace grades CSV not written: {error}")
            raise SystemExit(1)
        print_brightspace_summary(summary)
        print()
        print("Nothing has been uploaded. Review the file, then import it in "
              "Brightspace (Grades > Import).")

    elif args.command == "archive-grading":
        try:
            archive_path, moved = archive_grading(
                args.project_path, args.run, args.reason)
        except ArchiveError as error:
            print()
            print(error)
            raise SystemExit(1)
        except OSError as error:
            print()
            print(f"Stopped while moving: {error.strerror or error}. Nothing was "
                  "deleted; the archive record lists what was moved.")
            raise SystemExit(1)

        print()
        print("Set aside (moved, not deleted) to:")
        print(f"  {archive_path}")
        for item in moved:
            print(f"  - {item}")

        grader_path = Path(args.project_path).resolve() / "grader"
        from ai_grader.submission_processing import grading_started
        still = grading_started(grader_path)
        if still is None:
            print()
            print("No grading runs or saved responses remain, so submissions "
                  "can be prepared again.")
            print_next_command(
                f'python -m ai_grader prepare-submissions "{args.project_path}"'
            )
        else:
            print()
            print(f"Still in use: {still}. prepare-submissions stays blocked "
                  "until every run is archived.")

    elif args.command == "check-setup":
        if not args.skip_api:
            print(describe_model())
        checks = run_setup_checks(skip_api=args.skip_api)

        print()
        for item in checks:
            status = "OK     " if item["ok"] else "PROBLEM"
            print(f"  [{status}] {item['name']}: {item['detail']}")
        print()

        if not all(item["ok"] for item in checks):
            print("Setup is incomplete. Fix the problems above, or rerun")
            print("python install.py from the ai-grader folder.")
            raise SystemExit(1)

        print("Setup is complete.")


if __name__ == "__main__":
    main()
