"""continue: the 3-step workflow end to end. Synthetic data; every AI step is mocked."""

import csv
import io
import json
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from ai_grader.cli import main
from ai_grader.course_policy import (
    course_name, enforce_attempt_minimum, install_policy, policy_settings,
)
from ai_grader.project_setup import sort_loose_files
from ai_grader.review_package import write_review_package
from ai_grader.workflow_continue import ContinueStopped, continue_project
from ai_grader.workflow_status import project_state


ROOT = Path(__file__).resolve().parents[1]
VALID_SPEC = json.loads((ROOT / "tests" / "fixtures" / "mspe_49600_pr01_corrected_draft.json")
                        .read_text(encoding="utf-8"))
STUDENTS = [("100001-2000", "astudent", "Avery Student"),
            ("100002-2000", "jexample", "Jordan Example")]
POLICY = """# Grading policy: demo_fa26

minimum_attempted_fraction: 0.5
point_step: 0.5

Grade generously: every attempted item keeps at least half of its points.
"""


def brightspace_zip(path):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("index.html", "<html></html>")
        for prefix, username, name in STUDENTS:
            folder = f"{prefix} - {username} {name} - Oct 3, 2026 745 PM"
            archive.writestr(f"{folder}/{username}_pr03_notebook.ipynb", "{}")


class Fakes:
    """Mocked AI steps that write what the real ones would."""

    def __init__(self, project, invalid_first=0, spec_failures=0, draft_failures=0):
        self.project = project
        self.invalid_first = invalid_first
        self.spec_failures = spec_failures
        self.draft_failures = draft_failures
        self.calls = []

    def prepare_project(self, project_path):
        from ai_grader.project_preparation import (
            PreparationResponseError, save_preparation_response,
        )
        self.calls.append("prepare_project")
        if self.draft_failures:
            self.draft_failures -= 1
            saved = save_preparation_response(project_path, '{"project_instructions": "')
            raise PreparationResponseError("Invalid control character at: line 4", saved)
        for relative in ("project/project_instructions.md", "rubric/instructor_rubric.md",
                         "reference/reference_solution.md"):
            path = Path(project_path) / relative
            path.write_text("# Draft\n", encoding="utf-8")
            old = time.time() - 100
            os.utime(path, (old, old))

    def generate_grading_spec(self, project_path, schema_path, response_path=None):
        from ai_grader.course_policy import apply_policy, policy_settings, policy_text
        from ai_grader.spec_generation import InvalidSpecResponseError
        self.calls.append("generate_grading_spec" + (":saved" if response_path else ""))
        grader = Path(project_path) / "grader"
        if self.spec_failures:
            self.spec_failures -= 1
            saved = grader / f"invalid_spec_response_{self.spec_failures}.json"
            saved.write_text("{}", encoding="utf-8")
            raise InvalidSpecResponseError(["tasks: is a required property"], saved)
        spec = json.loads(json.dumps(VALID_SPEC))
        spec["status"] = "draft"
        spec.pop("approval", None)
        spec, _ = apply_policy(spec, policy_settings(policy_text(project_path)))
        version = len(list(grader.glob("grading_spec_v*.json"))) + 1
        path = grader / f"grading_spec_v{version:03d}.json"
        path.write_text(json.dumps(spec), encoding="utf-8")
        return path, spec

    def _spec_sha(self, grader):
        from ai_grader.submission_checks import spec_fingerprint
        specs = sorted(grader.glob("grading_spec_v*.json"))
        return spec_fingerprint(json.loads(specs[-1].read_text())) if specs else None

    def write_submission_manifest(self, project_path):
        self.calls.append("write_submission_manifest")
        grader = Path(project_path) / "grader"
        grader.mkdir(exist_ok=True)
        sha = self._spec_sha(grader)
        manifest = {"submission_count": 2, "unparsed_folder_count": 0,
                    "repository_evidence": {"fetch_status_counts": {"cloned": 1,
                                                                    "no_repository_link": 1}},
                    "submissions": [
            {"student_id": f"Student_{i:03d}", "files": [],
             "deliverable_checks": {"spec_sha256": sha} if sha else {}} for i in (1, 2)]}
        (grader / "submission_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (grader / "student_map.json").write_text(json.dumps({
            f"Student_{i:03d}": {"username": username, "full_name": name}
            for i, (_, username, name) in enumerate(STUDENTS, start=1)}), encoding="utf-8")
        (grader / "anonymized_submissions").mkdir(exist_ok=True)
        return grader / "submission_manifest.json", grader / "student_map.json", manifest

    def refresh_submission_checks(self, project_path):
        self.calls.append("refresh_submission_checks")
        grader = Path(project_path) / "grader"
        path = grader / "submission_manifest.json"
        manifest = json.loads(path.read_text())
        for item in manifest["submissions"]:
            item["deliverable_checks"] = {"spec_sha256": self._spec_sha(grader)}
        path.write_text(json.dumps(manifest), encoding="utf-8")
        return path, manifest

    def grade_submissions(self, project_path, model=None, resume=False, retry_failed=False):
        self.calls.append("grade_submissions" + (":retry" if retry_failed else ""))
        grader = Path(project_path) / "grader"
        runs = grader / "grading_runs"
        version = len(list(runs.glob("run_v*"))) + 1 if runs.is_dir() else 1
        run_path = runs / f"run_v{version:03d}"
        run_path.mkdir(parents=True)
        invalid = 0 if retry_failed else self.invalid_first
        spec_path = sorted(grader.glob("grading_spec_v*.json"))[-1]
        spec_name = spec_path.name
        (run_path / "grading_spec_snapshot.json").write_bytes(spec_path.read_bytes())
        run = {"model": "test-model", "grading_spec": spec_name, "submission_count": 2,
               "unscored_submission_count": invalid, "results": [
                   {"student_id": f"Student_{i:03d}",
                    "validation_status": "invalid_model_response" if i <= invalid
                    else "validated"} for i in (1, 2)]}
        (run_path / "grading_results.json").write_text(json.dumps(run), encoding="utf-8")
        return run_path, run_path / "grading_results.json", run_path / "report.csv", run

    def generate_review_report(self, project_path, run_version, use_model_comments=False,
                               model=None, comment_stats=None):
        self.calls.append("generate_review_report")
        path = (Path(project_path) / "grader" / "grading_runs" / run_version
                / "instructor_review_v001.csv")
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["student_name", "student_id", "total_agent_score",
                             "total_instructor_score", "flag", "final_comment", "deductions",
                             "adjustment_reason"])
            for (_, _, name), number in zip(STUDENTS, (1, 2)):
                writer.writerow([name, f"Student_{number:03d}", "97", "", "", "Good.",
                                 "Plot has no legend (-0.5)", ""])
        return path

    def finalize_grading(self, project_path, run, approved, overrides, decisions, accept,
                         edits):
        self.calls.append("finalize_grading")
        self.decisions = decisions
        root = Path(project_path) / "grader" / "finalizations" / run
        version = len(list(root.glob("finalization_v*"))) + 1 if root.is_dir() else 1
        final = root / f"finalization_v{version:03d}"
        final.mkdir(parents=True)
        records = []
        for i, (_, username, name) in enumerate(STUDENTS, start=1):
            sid = f"Student_{i:03d}"
            grade = approved[sid]
            decision = decisions[sid]
            comment = (decision["comment"] if decision["comment_edited_by_hand"] else
                       "Good work!\n\nGood.\n\nPoints lost: Plot has no legend (-0.5).")
            records.append({"student_id": sid, "username": username, "name": name,
                            "final_grade": grade, "max_points": 100, "feedback": "",
                            "comment": comment})
        (final / "final_grades.json").write_text(json.dumps({"students": records}),
                                                 encoding="utf-8")
        with (final / "demo_instructor_summary.csv").open("w", encoding="utf-8",
                                                           newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["actual_student_name", "anonymous_student_id",
                             "preliminary_baseline_score", "task_1_score", "task_1_feedback",
                             "flag"])
            for i, (_, _, name) in enumerate(STUDENTS, start=1):
                writer.writerow([name, f"Student_{i:03d}", "97", "24", "Good.",
                                 "Check task 1" if i == 1 else ""])
        return final, final / "demo_instructor_summary.csv", [], {}

    def patches(self):
        return [
            patch("ai_grader.project_preparation.prepare_project", self.prepare_project),
            patch("ai_grader.spec_generation.generate_grading_spec", self.generate_grading_spec),
            patch("ai_grader.submission_processing.write_submission_manifest",
                  self.write_submission_manifest),
            patch("ai_grader.submission_checks.refresh_submission_checks",
                  self.refresh_submission_checks),
            patch("ai_grader.grading.grade_submissions", self.grade_submissions),
            patch("ai_grader.reporting.generate_review_report", self.generate_review_report),
            patch("ai_grader.finalization.finalize_grading", self.finalize_grading),
            patch("ai_grader.finalization.feedback_edits_from_review", lambda *a: {}),
            patch.dict("os.environ", {"GRADER_INSTRUCTOR_NAME": "Test Instructor"}),
        ]


class ContinueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name).resolve()
        self.projects = self.workspace / "projects"
        self.project = self.projects / "demo_fa26_prj3"
        self.project.mkdir(parents=True)
        policies = self.projects / "_policies"
        policies.mkdir()
        (policies / "demo_fa26.md").write_text(POLICY, encoding="utf-8")
        brightspace_zip(self.project / "Project 3 Download Nov 9, 2026 112 PM.zip")
        (self.project / "Project_03_Assignment.pdf").write_bytes(b"%PDF")
        (self.project / "ims_data.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        (self.project / "Solution.docx").write_bytes(b"PK")
        self.lines = []
        self.previous = Path.cwd()
        os.chdir(self.workspace)

    def tearDown(self):
        os.chdir(self.previous)
        self.tmp.cleanup()

    def run_continue(self, fakes, approve=False, out_of=None):
        patches = fakes.patches()
        for item in patches:
            item.start()
        try:
            return continue_project(self.project, approve=approve, say=self.lines.append,
                                    out_of=out_of)
        finally:
            for item in reversed(patches):
                item.stop()

    def text(self):
        return "\n".join(self.lines)

    def detailed_rows(self):
        from ai_grader.results import results_paths
        _, detailed = results_paths(self.project)
        with detailed.open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.reader(stream))

    def save_detailed(self, rows):
        from ai_grader.results import results_paths
        _, detailed = results_paths(self.project)
        with detailed.open("w", encoding="utf-8-sig", newline="") as stream:
            csv.writer(stream).writerows(rows)

    def feedback_files(self):
        from ai_grader.brightspace_feedback import feedback_zip_path
        with zipfile.ZipFile(feedback_zip_path(self.project)) as archive:
            return {name: archive.read(name).decode("utf-8") for name in archive.namelist()}

    def summary_rows(self):
        from ai_grader.results import results_paths
        summary, _ = results_paths(self.project)
        with summary.open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    def test_the_whole_workflow_stops_only_for_the_instructor(self):
        fakes = Fakes(self.project)

        # Step 1 (sort, unpack, anonymize) and step 2 (drafts, specification, review
        # package); stop for approval.
        state = self.run_continue(fakes)
        self.assertEqual(fakes.calls, ["write_submission_manifest", "prepare_project",
                                       "generate_grading_spec"])
        self.assertTrue((self.project / "submissions" / "index.html").is_file())
        self.assertTrue((self.project / "project" / "Project_03_Assignment.pdf").is_file())
        self.assertTrue((self.project / "datasets" / "ims_data.csv").is_file())
        self.assertTrue((self.project / "rubric" / "grading_policy.md").is_file())
        self.assertIn("Set-up checklist:", self.text())
        self.assertIn("GitHub repositories: 1 cloned, 1 no repository link", self.text())
        self.assertEqual((state["current_stage"], state["next"]["who"]), ("rubric", "you"))
        self.assertIn("--approve", state["next"]["command"])
        self.assertIn("Solution.docx", self.text())     # Moved but not read: reported.
        package = self.project / "grader" / "review_package_v001.zip"
        with zipfile.ZipFile(package) as archive:
            names = archive.namelist()
        self.assertIn("grader/grading_spec_v001.json", names)
        self.assertIn("rubric/grading_policy.md", names)
        self.assertIn("datasets/ims_data.csv", names)
        self.assertFalse(any(name.startswith("submissions") for name in names))
        spec = json.loads((self.project / "grader" / "grading_spec_v001.json").read_text())
        self.assertIn("course policy", spec["notes"])
        for secret in ("Avery", "Jordan", "astudent", "jexample"):
            self.assertNotIn(secret, self.text())
            self.assertNotIn(secret, json.dumps(state))

        # Approve: grading and both results files follow in the same run.
        state = self.run_continue(fakes, approve=True)
        self.assertEqual(fakes.calls[3:], ["refresh_submission_checks", "grade_submissions",
                                           "generate_review_report", "finalize_grading"])
        self.assertIn("Rubric approved by Test Instructor", self.text())
        self.assertIsNone(state["current_stage"])
        self.assertEqual(state["next"]["who"], "you")
        self.assertIn("demo_fa26_prj3_grades_summary.csv", state["next"]["text"])
        self.assertIn("Results written: results\\demo_fa26_prj3_grades_summary.csv", self.text())
        summary = self.summary_rows()
        self.assertEqual(list(summary[0]), ["Student Name", "Username", "Grade", "Comment"])
        self.assertEqual([row["Grade"] for row in summary], ["97", "97"])
        self.assertEqual({row["Student Name"] for row in summary},
                         {"Avery Student", "Jordan Example"})
        rows = self.detailed_rows()
        header = rows[0]
        self.assertEqual(header[:8], ["Student Name", "Username", "Grade (out of 100)",
                                      "AI Grade (out of 100)", "Your Grade (out of 100)",
                                      "Reason", "Check", "Comment"])
        self.assertIn("Data Inspection and Preparation (25)", header)
        # The feedback ZIP for Brightspace: one file per student, in the newest submission
        # folder, named after the assignment, with the summary's comment.
        self.assertIn("Feedback for Brightspace: results\\demo_fa26_prj3_brightspace_feedback.zip"
                      " (2 feedback files, 'Feedback - Project 3.txt'", self.text())
        self.assertIn("Add Feedback Files", state["next"]["text"])
        feedback = self.feedback_files()
        self.assertEqual(sorted(feedback), [
            "100001-2000 - astudent Avery Student - Oct 3, 2026 745 PM/Feedback - Project 3.txt",
            "100002-2000 - jexample Jordan Example - Oct 3, 2026 745 PM/Feedback - Project 3.txt"])
        self.assertTrue(all(text.startswith("\ufeffGood work!\r\n\r\nGood.\r\n")
                            for text in feedback.values()))
        for secret in ("Avery", "Jordan", "astudent", "jexample"):
            self.assertNotIn(secret, self.text())

        # Nothing to do until you change something.
        calls = len(fakes.calls)
        self.run_continue(fakes)
        self.assertEqual(len(fakes.calls), calls)

        # Your grade and reason for one student, your own comment for the other.
        by_user = {row[1]: index for index, row in enumerate(rows) if index}
        rows[by_user["astudent"]][header.index("Your Grade (out of 100)")] = "80"
        rows[by_user["astudent"]][header.index("Reason")] = "Late submission"
        rows[by_user["jexample"]][header.index("Comment")] = "Excellent work, nothing to add."
        self.save_detailed(rows)
        state = self.run_continue(fakes)
        self.assertEqual(fakes.calls[calls:], ["finalize_grading"])   # No AI request.
        decisions = fakes.decisions
        self.assertEqual(decisions["Student_001"]["final_grade"], 80)
        self.assertEqual(decisions["Student_001"]["adjustment_reason"], "Late submission")
        self.assertTrue(decisions["Student_002"]["comment_edited_by_hand"])
        self.assertIsNone(decisions["Student_002"]["deductions"])
        self.assertIn("Applied your changes for 2 students", self.text())
        self.assertIsNone(state["current_stage"])
        summary = {row["Username"]: row for row in self.summary_rows()}
        self.assertEqual(summary["astudent"]["Grade"], "80")
        self.assertEqual(summary["jexample"]["Comment"], "Excellent work, nothing to add.")
        feedback = {name.split(" - ")[1].split()[0]: text
                    for name, text in self.feedback_files().items()}
        self.assertEqual(feedback["jexample"], "\ufeffExcellent work, nothing to add.\r\n")
        rows = self.detailed_rows()
        kept = {row[1]: row for row in rows[1:]}
        self.assertEqual(kept["astudent"][header.index("Your Grade (out of 100)")], "80")
        self.assertEqual(kept["astudent"][header.index("Reason")], "Late submission")
        history = list((self.project / "grader" / "history").glob("results_*"))
        self.assertEqual(len(history), 1)

        # Your changes are kept on the next rewrite (here: grades out of 85).
        state = self.run_continue(fakes, out_of=85)
        decisions = fakes.decisions
        self.assertEqual(decisions["Student_001"]["final_grade"], 80)
        self.assertTrue(decisions["Student_002"]["comment_edited_by_hand"])
        summary = {row["Username"]: row for row in self.summary_rows()}
        self.assertEqual(summary["astudent"]["Grade"], "68")
        self.assertIn("Points lost (out of 100): Plot has no legend (-0.5).",
                      summary["astudent"]["Comment"])
        self.assertEqual(summary["jexample"]["Comment"], "Excellent work, nothing to add.")

    def test_results_from_an_earlier_version_get_their_feedback_zip(self):
        from ai_grader.brightspace_feedback import feedback_zip_path
        from ai_grader.workflow_records import read_record, record_path
        fakes = Fakes(self.project)
        self.run_continue(fakes)
        self.run_continue(fakes, approve=True)
        # As written before this version: results, but no feedback ZIP or record.
        feedback_zip_path(self.project).unlink()
        record = read_record(self.project)
        record.pop("feedback")
        record_path(self.project).write_text(json.dumps(record), encoding="utf-8")
        calls = len(fakes.calls)
        state = self.run_continue(fakes)
        self.assertEqual(len(fakes.calls), calls)                  # No AI request at all.
        self.assertIn("writing the Brightspace files from the summary (no AI", self.text())
        self.assertEqual(len(self.feedback_files()), 2)
        self.assertIsNone(state["current_stage"])

    def test_the_brightspace_grades_export_becomes_an_import_file(self):
        from ai_grader.brightspace_import import grades_import_path
        export = self.project / "project3_grade_brightspace.csv"
        export.write_text(
            "OrgDefinedId,Username,Project 3 Points Grade <Numeric MaxPoints:100 Weight:100>,"
            "End-of-Line Indicator\r\n#035000001,#astudent,,#\r\n#035000002,#jexample,,#\r\n"
            "#035000003,#nosubmit,,#\r\n", encoding="utf-8", newline="")
        fakes = Fakes(self.project)
        self.run_continue(fakes)
        # Kept at the top: never a dataset, never in the review package.
        self.assertTrue(export.is_file())
        self.assertFalse((self.project / "datasets" / export.name).exists())
        with zipfile.ZipFile(self.project / "grader" / "review_package_v001.zip") as archive:
            self.assertFalse(any(export.name in name for name in archive.namelist()))
        self.assertIn("Brightspace grades export left at the top", self.text())
        state = self.run_continue(fakes, approve=True)
        self.assertIsNone(state["current_stage"])
        self.assertIn("Grades for Brightspace: results\\demo_fa26_prj3_brightspace_grades_"
                      "import.csv (2 grades for Grades > Import", self.text())
        self.assertIn("1 student in the Brightspace export has no grade", self.text())
        self.assertIn("Grades > Import", state["next"]["text"])
        lines = grades_import_path(self.project).read_bytes().decode("utf-8").split("\r\n")
        self.assertEqual(lines[1:], ["#035000001,#astudent,97,#", "#035000002,#jexample,97,#", ""])
        for secret in ("astudent", "jexample", "nosubmit"):
            self.assertNotIn(secret, self.text())

        # Your grade goes into the import file too (no AI request).
        rows = self.detailed_rows()
        header = rows[0]
        by_user = {row[1]: index for index, row in enumerate(rows) if index}
        rows[by_user["astudent"]][header.index("Your Grade (out of 100)")] = "80"
        rows[by_user["astudent"]][header.index("Reason")] = "Late submission"
        self.save_detailed(rows)
        calls = len(fakes.calls)
        self.run_continue(fakes)
        self.assertEqual(fakes.calls[calls:], ["finalize_grading"])
        lines = grades_import_path(self.project).read_bytes().decode("utf-8").split("\r\n")
        self.assertIn("#035000001,#astudent,80,#", lines)

    def test_a_grades_export_added_after_grading_needs_no_ai_request(self):
        from ai_grader.brightspace_import import grades_import_path
        fakes = Fakes(self.project)
        self.run_continue(fakes)
        self.run_continue(fakes, approve=True)
        self.assertIn("export this grade item from Brightspace", self.text())
        (self.project / "grades_export.csv").write_text(
            "OrgDefinedId,Username,Project 3 Points Grade <Numeric MaxPoints:100>,"
            "End-of-Line Indicator\n#1,#astudent,,#\n#2,#jexample,,#\n", encoding="utf-8")
        state = project_state(self.project)
        self.assertEqual(state["next"]["key"], "brightspace")
        calls = len(fakes.calls)
        state = self.run_continue(fakes)
        self.assertEqual(len(fakes.calls), calls)
        self.assertTrue(grades_import_path(self.project).is_file())
        self.assertIsNone(state["current_stage"])
        # An export for another scale stops with a clear way out.
        (self.project / "grades_export.csv").write_text(
            "OrgDefinedId,Username,Project 3 Points Grade <Numeric MaxPoints:50>,"
            "End-of-Line Indicator\n#1,#astudent,,#\n", encoding="utf-8")
        state = project_state(self.project)
        self.assertEqual(state["next"]["who"], "you")
        self.assertIn("--out-of 50", " ".join(state["warnings"]))

    def test_failed_students_are_asked_again_once(self):
        fakes = Fakes(self.project, invalid_first=1)
        self.run_continue(fakes)
        state = self.run_continue(fakes, approve=True)
        self.assertIn("grade_submissions:retry", fakes.calls)
        self.assertIsNone(state["current_stage"])
        self.assertIn("all 2 students scored", self.text())

    def test_a_failing_specification_is_asked_for_twice_then_stops(self):
        fakes = Fakes(self.project, spec_failures=2)
        with self.assertRaises(ContinueStopped) as caught:
            self.run_continue(fakes)
        self.assertIn("failed AI Grader's checks", str(caught.exception))
        self.assertIn("upload it to Claude", str(caught.exception))
        self.assertEqual(fakes.calls.count("generate_grading_spec"), 2)
        fakes.spec_failures = 1
        state = self.run_continue(fakes)       # Drafts kept; one more failure, then success.
        self.assertEqual(fakes.calls.count("prepare_project"), 1)
        self.assertEqual(state["next"]["who"], "you")

    def test_unusable_drafts_are_asked_for_again_once(self):
        fakes = Fakes(self.project, draft_failures=1)
        state = self.run_continue(fakes)
        self.assertEqual(fakes.calls[:4], ["write_submission_manifest", "prepare_project",
                                           "prepare_project", "generate_grading_spec"])
        self.assertIn("asking again", self.text())
        self.assertEqual((state["current_stage"], state["next"]["who"]), ("rubric", "you"))

    def test_unusable_drafts_twice_stop_with_the_responses_kept(self):
        fakes = Fakes(self.project, draft_failures=2)
        with self.assertRaises(ContinueStopped) as caught:
            self.run_continue(fakes)
        message = str(caught.exception)
        self.assertIn("could not be used", message)
        self.assertIn("invalid_preparation_response_", message)
        self.assertEqual(fakes.calls, ["write_submission_manifest", "prepare_project",
                                       "prepare_project"])
        saved = list((self.project / "grader").glob("invalid_preparation_response_*.txt"))
        self.assertEqual(len(saved), 2)
        self.assertFalse((self.project / "rubric" / "instructor_rubric.md").exists())
        state = self.run_continue(fakes)       # The next continue drafts again.
        self.assertEqual(fakes.calls.count("prepare_project"), 3)
        self.assertEqual(state["next"]["who"], "you")

    def test_a_reviewed_specification_is_installed_then_approved(self):
        fakes = Fakes(self.project)
        self.run_continue(fakes)
        reviewed = self.project / "grader" / "grading_spec_reviewed.json"
        reviewed.write_text(json.dumps(VALID_SPEC), encoding="utf-8")
        state = self.run_continue(fakes, approve=True)
        self.assertIn("generate_grading_spec:saved", fakes.calls)
        approved = json.loads((self.project / "grader" / "grading_spec_v002.json").read_text())
        self.assertEqual(approved["status"], "approved")
        self.assertIsNone(state["current_stage"])

    def test_a_reviewed_zip_is_unpacked_installed_and_approved(self):
        fakes = Fakes(self.project)
        self.run_continue(fakes)
        rubric = self.project / "rubric" / "instructor_rubric.md"
        rubric.write_text("# AI draft\n", encoding="utf-8")
        zip_path = self.project / "demo_fa26_prj3_reviewed.zip"
        with zipfile.ZipFile(zip_path, "w") as archive:
            archive.writestr("grader/grading_spec_reviewed.json", json.dumps(VALID_SPEC))
            archive.writestr("rubric/instructor_rubric.md", "# Reviewed rubric\n")
            archive.writestr("submissions/evil.txt", "never extracted")
            archive.writestr("../outside.txt", "never extracted")
        # File times from a ZIP can make the drafts look newer than the spec: content decides.
        future = time.time() + 600
        os.utime(rubric, (future, future))
        state = self.run_continue(fakes, approve=True)
        self.assertIn("generate_grading_spec:saved", fakes.calls)
        self.assertEqual(fakes.calls.count("generate_grading_spec"), 1)   # No new AI spec.
        self.assertEqual(rubric.read_text(encoding="utf-8"), "# Reviewed rubric\n")
        self.assertFalse(zip_path.exists())
        self.assertTrue((self.project / "grader" / "reviewed_packages" / zip_path.name).is_file())
        backups = list((self.project / "grader" / "history").rglob("instructor_rubric.md"))
        self.assertEqual([path.read_text(encoding="utf-8") for path in backups], ["# AI draft\n"])
        self.assertFalse((self.project / "submissions" / "evil.txt").exists())
        self.assertFalse((self.project.parent / "outside.txt").exists())
        self.assertIn("Unpacked demo_fa26_prj3_reviewed.zip", self.text())
        approved = json.loads((self.project / "grader" / "grading_spec_v002.json").read_text())
        self.assertEqual(approved["status"], "approved")
        self.assertIsNone(state["current_stage"])
        # Running again changes nothing: the reviewed spec is recorded as installed.
        calls = len(fakes.calls)
        self.run_continue(fakes)
        self.assertEqual(len(fakes.calls), calls)

    def test_cli_continue_prints_steps_and_the_next_turn(self):
        fakes = Fakes(self.project)
        output = io.StringIO()
        patches = fakes.patches()
        for item in patches:
            item.start()
        try:
            with patch("sys.argv", ["ai_grader", "continue", "demo_fa26_prj3"]), \
                 patch("sys.stdout", output):
                main()
        finally:
            for item in reversed(patches):
                item.stop()
        text = output.getvalue()
        self.assertIn("Step 1, set up:", text)
        self.assertIn("Review package for Claude (no student data)", text)
        self.assertIn("Your turn: Check the rubric", text)
        self.assertIn("python -m ai_grader continue demo_fa26_prj3 --approve", text)
        for secret in ("Avery", "Jordan", "astudent", "jexample"):
            self.assertNotIn(secret, text)


class PolicyTests(unittest.TestCase):
    def test_course_name_and_settings(self):
        self.assertEqual(course_name("mspe_49600_fa26_prj3"), "mspe_49600")
        self.assertEqual(policy_settings(POLICY), {"minimum_attempted_fraction": 0.5,
                                                   "point_step": 0.5})
        self.assertEqual(policy_settings("minimum_attempted_fraction: 7"), {})

    def test_install_copies_once(self):
        with tempfile.TemporaryDirectory() as directory:
            projects = Path(directory) / "projects"
            project = projects / "demo_fa26_prj3"
            (project / "rubric").mkdir(parents=True)
            self.assertIsNone(install_policy(project))
            (projects / "_policies").mkdir()
            (projects / "_policies" / "demo_fa26.md").write_text(POLICY, encoding="utf-8")
            path = install_policy(project)
            self.assertEqual(path.read_text(encoding="utf-8"), POLICY)
            path.write_text("edited", encoding="utf-8")
            install_policy(project)
            self.assertEqual(path.read_text(encoding="utf-8"), "edited")

    def test_attempt_minimum_splits_each_item_once(self):
        spec = {"notes": "", "tasks": [{"task_id": "T1", "criteria": [
            {"criterion_id": "C1", "max_points": 5, "deduction_rules": [
                {"rule_id": "C1_none", "condition": "No attempt.", "deduction_points": 5,
                 "basis": "technical"},
                {"rule_id": "C1_plot", "condition": "Plot missing labels.",
                 "deduction_points": 1.5, "basis": "technical"},
                {"rule_id": "C1_file", "condition": "CSV missing.", "deduction_points": 0.5,
                 "basis": "file_presence", "deliverable_id": "csv"}]},
            {"criterion_id": "C2", "max_points": 1, "deduction_rules": [
                {"rule_id": "C2_all", "condition": "README missing.", "deduction_points": 1,
                 "basis": "technical"}]}]}]}
        new, split = enforce_attempt_minimum(spec, 0.5)
        self.assertEqual(split, 2)
        rules = {r["rule_id"]: r for r in new["tasks"][0]["criteria"][0]["deduction_rules"]}
        self.assertEqual(set(rules), {"C1_none", "C1_plot_partial", "C1_plot_absent", "C1_file"})
        self.assertEqual(rules["C1_plot_partial"]["deduction_points"], 0.75)
        self.assertEqual(rules["C1_plot_absent"]["deduction_points"], 1.5)
        self.assertIn("attempted but incomplete", rules["C1_plot_partial"]["condition"])
        second = {r["rule_id"]: r for r in new["tasks"][0]["criteria"][1]["deduction_rules"]}
        self.assertEqual(second["C2_all_partial"]["deduction_points"], 0.5)
        again, split_again = enforce_attempt_minimum(new, 0.5)
        self.assertEqual((split_again, again), (0, new))
        self.assertIn("course policy", new["notes"])


class SetupAndPackageTests(unittest.TestCase):
    def test_sorting_never_overwrites(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "project").mkdir()
            (project / "project" / "a.pdf").write_bytes(b"old")
            for name in ("a.pdf", "b.md", "c.CSV", "d.ipynb", "e.png", "f.zip",
                         "solve.py", "model.m"):
                (project / name).write_bytes(b"new")
            summary = sort_loose_files(project)
            self.assertEqual(summary["already_there"], ["a.pdf"])
            self.assertEqual(summary["project"], ["b.md", "model.m", "solve.py"])
            self.assertEqual(summary["datasets"], ["c.CSV"])
            self.assertEqual(summary["unread"], ["d.ipynb"])
            self.assertEqual(summary["left"], ["e.png"])
            self.assertEqual((project / "project" / "a.pdf").read_bytes(), b"old")
            self.assertTrue((project / "f.zip").is_file())

    def test_package_has_no_student_data(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "demo"
            for folder in ("project", "rubric", "reference", "datasets", "grader",
                           "submissions/1-2 - astudent Avery Student - Oct 1, 2026 718 PM"):
                (project / folder).mkdir(parents=True)
            (project / "project" / "assignment.pdf").write_bytes(b"%PDF")
            (project / "submissions/1-2 - astudent Avery Student - Oct 1, 2026 718 PM/x.py"
             ).write_text("x", encoding="utf-8")
            (project / "grader" / "student_map.json").write_text("{}", encoding="utf-8")
            spec = project / "grader" / "grading_spec_v001.json"
            spec.write_text("{}", encoding="utf-8")
            first = write_review_package(project, spec)
            second = write_review_package(project, spec)
            self.assertEqual((first.name, second.name),
                             ("review_package_v001.zip", "review_package_v002.zip"))
            with zipfile.ZipFile(first) as archive:
                names = archive.namelist()
                readme = archive.read("README.txt").decode()
            self.assertEqual(sorted(names), ["README.txt", "grader/grading_spec_v001.json",
                                             "project/assignment.pdf"])
            self.assertIn("contains no student work", readme)


if __name__ == "__main__":
    unittest.main()
