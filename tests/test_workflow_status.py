import csv
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_grader.cli import main
from ai_grader.workflow_status import (
    StatusError, format_overview, format_project_status, project_state,
    projects_overview, resolve_status_target,
)


NAMES = ["Avery Student", "Jordan Example", "Riley Sample", "Casey Synthetic"]
USERNAMES = ["astudent", "jexample", "rsample", "csynthet"]


def stage(state, key):
    return next(item for item in state["stages"] if item["key"] == key)


class ProjectBuilder:
    """Synthetic projects at each point of the workflow (no real student data)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name).resolve()
        self.project = self.workspace / "projects" / "demo_fa26_prj3"
        self.project.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def set_up_folders(self, students=4, unrecognized=0):
        for folder in ("project", "datasets", "rubric", "reference", "submissions", "grader"):
            (self.project / folder).mkdir(exist_ok=True)
        submissions = self.project / "submissions"
        (submissions / "index.html").write_text("<html></html>", encoding="utf-8")
        for index in range(students):
            folder = submissions / (f"10000{index}-2000 - {USERNAMES[index]} "
                                    f"{NAMES[index]} - Oct {index + 1}, 2026 718 PM")
            folder.mkdir()
            (folder / f"{USERNAMES[index]}_notebook.ipynb").write_text("{}", encoding="utf-8")
        for index in range(unrecognized):
            (submissions / f"Project03_LateStudent{index}").mkdir()

    def add_files(self, docx=False):
        (self.project / "project" / "assignment.pdf").write_bytes(b"%PDF")
        if docx:
            (self.project / "project" / "assignment_v3.docx").write_bytes(b"PK")
        (self.project / "datasets" / "data.csv").write_text("a,b\n1,2\n", encoding="utf-8")

    def add_drafts(self, count=3):
        paths = ["project/project_instructions.md", "rubric/instructor_rubric.md",
                 "reference/reference_solution.md"]
        for relative in paths[:count]:
            path = self.project / relative
            path.write_text("# Draft\n", encoding="utf-8")
            old = time.time() - 100
            os.utime(path, (old, old))

    def add_spec(self, version=1, status="draft", unresolved=0):
        spec = {"status": status, "known_ambiguities": [
            {"ambiguity_id": f"A{index}", "status": "unresolved"}
            for index in range(unresolved)]}
        path = self.project / "grader" / f"grading_spec_v{version:03d}.json"
        path.write_text(json.dumps(spec), encoding="utf-8")
        return path

    def prepare(self, students=4, spec_sha="current", record=False):
        from ai_grader.submission_checks import spec_fingerprint
        from ai_grader.workflow_records import submissions_fingerprint, update_record
        grader = self.project / "grader"
        specs = sorted(grader.glob("grading_spec_v*.json"))
        if spec_sha == "current" and specs:
            sha = spec_fingerprint(json.loads(specs[-1].read_text()))
        else:
            sha = None if spec_sha == "current" else spec_sha
        (grader / "submission_manifest.json").write_text(json.dumps({
            "submission_count": students, "unparsed_folder_count": 0,
            "repository_evidence": {"fetch_status_counts": {"cloned": students}},
            "submissions": [{"student_id": f"Student_{i + 1:03d}", "files": [],
                             "deliverable_checks": ({"spec_sha256": sha} if sha else {})}
                            for i in range(students)]}), encoding="utf-8")
        (grader / "student_map.json").write_text("{}", encoding="utf-8")
        (grader / "anonymized_submissions").mkdir(exist_ok=True)
        if record:
            update_record(self.project, preparation={
                "submissions_sha256": submissions_fingerprint(self.project),
                "students": students})

    def grade(self, run=1, students=4, invalid=0, spec="grading_spec_v001.json"):
        run_path = self.project / "grader" / "grading_runs" / f"run_v{run:03d}"
        run_path.mkdir(parents=True)
        results = [{"student_id": f"Student_{index + 1:03d}",
                    "validation_status": ("invalid_model_response" if index < invalid
                                          else "validated")}
                   for index in range(students)]
        (run_path / "grading_results.json").write_text(json.dumps(
            {"model": "gpt-5.5", "grading_spec": spec, "results": results}), encoding="utf-8")
        return run_path

    def review(self, run_path, filled=0, students=4, version=1):
        path = run_path / f"instructor_review_v{version:03d}.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["student_name", "student_id", "total_agent_score",
                             "total_instructor_score", "final_comment"])
            for index in range(students):
                writer.writerow([NAMES[index], f"Student_{index + 1:03d}", "90",
                                 "92" if index < filled else "", "Good work."])
        return path

    def finalize(self, run_path, students=4, flagged=1, out_of=None):
        """A finalization, the two results files and the feedback ZIP, as continue writes them."""
        from ai_grader.brightspace_feedback import write_feedback_zip
        from ai_grader.results import write_results
        final = self.project / "grader" / "finalizations" / run_path.name / "finalization_v001"
        final.mkdir(parents=True)
        records = [{"student_id": f"Student_{i + 1:03d}", "username": USERNAMES[i],
                    "name": NAMES[i], "final_grade": 90, "max_points": 100,
                    "feedback": "", "comment": "Very good work!\n\nGood.\n\nPoints lost: Plot (-10)."}
                   for i in range(students)]
        (final / "final_grades.json").write_text(json.dumps({"students": records}),
                                                 encoding="utf-8")
        with (final / "demo_instructor_summary.csv").open("w", encoding="utf-8",
                                                           newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["actual_student_name", "anonymous_student_id",
                             "preliminary_baseline_score", "task_1_score",
                             "task_1_feedback", "flag"])
            for i in range(students):
                writer.writerow([NAMES[i], f"Student_{i + 1:03d}", "90", "90", "Fine.",
                                 "Check the plot" if i < flagged else ""])
        spec = {"project": {"total_points": 100},
                "tasks": [{"task_id": "T1", "title": "Task I: Everything", "max_points": 100}]}
        summary, _ = write_results(self.project, final, spec, {}, out_of)
        write_feedback_zip(self.project, summary)
        return final

    def finalize_feedback(self):
        from ai_grader.brightspace_feedback import write_feedback_zip
        from ai_grader.results import results_paths
        write_feedback_zip(self.project, results_paths(self.project)[0])

    def ready_to_grade(self):
        self.set_up_folders()
        self.add_files()
        self.prepare(spec_sha=None)
        self.add_drafts()
        self.add_spec(status="approved")

    def state(self):
        return project_state(self.project, cwd=self.workspace)

    def assert_private(self, state):
        text = format_project_status(state) + json.dumps(state)
        for secret in NAMES + USERNAMES + ["LateStudent"]:
            self.assertNotIn(secret, text)


class StatusTests(ProjectBuilder, unittest.TestCase):
    CONTINUE = "python -m ai_grader continue demo_fa26_prj3"

    def test_three_stages(self):
        state = self.state()
        self.assertEqual([item["title"] for item in state["stages"]],
                         ["Set up", "Rubric", "Grade"])

    def test_dropped_files_are_sorted_by_continue(self):
        (self.project / "Project 3 Download Nov 9, 2026 112 PM.zip").write_bytes(b"PK")
        (self.project / "Project_03.pdf").write_bytes(b"%PDF")
        state = self.state()
        self.assertEqual(state["current_stage"], "setup")
        self.assertEqual(state["next"]["who"], "continue")
        self.assertEqual(state["next"]["key"], "setup")
        self.assertEqual(state["next"]["command"], self.CONTINUE)
        self.assertIn("Next: AI Grader will sort the files", format_project_status(state))

    def test_missing_download_or_assignment_is_your_turn(self):
        self.set_up_folders(students=0)
        state = self.state()
        self.assertEqual(state["next"]["who"], "you")
        self.assertIn("Brightspace download ZIP", state["next"]["text"])
        folder = self.project / "submissions" / "1-2 - auser A User - Oct 1, 2026 718 PM"
        folder.mkdir()
        state = self.state()
        self.assertIn("assignment PDF", state["next"]["text"])

    def test_loose_solution_scripts_are_sorted_and_read(self):
        self.set_up_folders()
        (self.project / "solve_project.py").write_text("print(1)", encoding="utf-8")
        state = self.state()
        self.assertEqual(state["next"].get("key"), "setup")
        (self.project / "project" / "solve_project.py").write_text("print(1)", encoding="utf-8")
        (self.project / "solve_project.py").unlink()
        state = self.state()
        # A script alone is not the assignment, and it is not reported as unread.
        self.assertIn("assignment PDF", state["next"]["text"])
        self.assertFalse(any("not read" in warning for warning in state["warnings"]))
        self.add_files()
        self.assertEqual(self.state()["next"].get("key"), "prepare")

    def test_set_up_anonymizes_before_the_rubric(self):
        self.set_up_folders(unrecognized=1)
        self.add_files(docx=True)
        state = self.state()
        self.assertEqual((state["current_stage"], state["next"]["key"]), ("setup", "prepare"))
        self.assertIn("Anonymize", state["next"]["text"])
        self.prepare(spec_sha=None, record=True)
        state = self.state()
        self.assertEqual(stage(state, "setup")["state"], "done")
        self.assertIn("anonymized (GitHub: 4 cloned)", stage(state, "setup")["detail"])
        self.assertEqual((state["current_stage"], state["next"]["key"]), ("rubric", "draft"))
        warnings = " ".join(state["warnings"])
        self.assertIn("1 folder in submissions\\ is not named like a Brightspace", warnings)
        self.assertIn("1 file in project\\ is not read", warnings)
        self.assert_private(state)

    def test_rubric_is_drafted_then_waits_for_approval(self):
        self.set_up_folders()
        self.add_files()
        self.prepare(spec_sha=None)
        self.add_drafts()
        self.assertEqual(self.state()["next"]["key"], "spec")
        self.add_spec(status="draft", unresolved=2)
        (self.project / "grader" / "review_package_v001.zip").write_bytes(b"PK")
        state = self.state()
        self.assertEqual(state["next"]["who"], "you")
        self.assertIn("upload grader\\review_package_v001.zip", state["next"]["text"])
        self.assertIn("put the ZIP it returns in", state["next"]["text"])
        self.assertIn("2 open questions", state["next"]["text"])
        self.assertEqual(state["next"]["command"], self.CONTINUE + " --approve")
        self.assertIn("grading_spec_v001.json: draft, 2 open questions",
                      stage(state, "rubric")["detail"])

    def test_partial_drafts(self):
        self.set_up_folders()
        self.add_files()
        self.prepare(spec_sha=None)
        self.add_drafts(count=2)
        state = self.state()
        self.assertEqual(state["next"]["who"], "you")
        self.assertIn("Only 2 of the 3 rubric drafts exist", state["next"]["text"])

    def test_reviewed_spec_and_changed_rubric_by_file_times(self):
        # Projects specified before the workflow record: file times decide.
        self.set_up_folders()
        self.add_files()
        self.prepare(spec_sha=None)
        self.add_drafts()
        spec = self.add_spec(status="draft")
        old = time.time() - 50
        os.utime(spec, (old, old))
        reviewed = self.project / "grader" / "grading_spec_reviewed.json"
        reviewed.write_text("{}", encoding="utf-8")
        self.assertEqual(self.state()["next"]["key"], "install_reviewed")
        reviewed.unlink()
        rubric = self.project / "rubric" / "instructor_rubric.md"
        rubric.write_text("# Edited\n", encoding="utf-8")
        state = self.state()
        self.assertEqual(state["next"]["key"], "spec")
        self.assertTrue(state["facts"]["rubric_changed"])

    def test_reviewed_spec_and_changed_rubric_by_content(self):
        from ai_grader.workflow_continue import _record_rubric
        self.set_up_folders()
        self.add_files()
        self.prepare(spec_sha=None)
        self.add_drafts()
        reviewed = self.project / "grader" / "grading_spec_reviewed.json"
        reviewed.write_text('{"a": 1}', encoding="utf-8")
        spec = self.add_spec(status="draft")
        _record_rubric(self.project, spec)
        # File times that would mislead (ZIP extraction): newer drafts, older spec.
        new, old = time.time() + 300, time.time() - 300
        for path in [reviewed, *(self.project / folder for folder in ())]:
            os.utime(path, (new, new))
        os.utime(self.project / "rubric" / "instructor_rubric.md", (new, new))
        os.utime(spec, (old, old))
        state = self.state()
        self.assertFalse(state["facts"]["rubric_changed"])
        self.assertFalse(state["facts"]["reviewed_spec_waiting"])
        self.assertEqual(state["next"]["who"], "you")
        reviewed.write_text('{"a": 2}', encoding="utf-8")
        self.assertEqual(self.state()["next"]["key"], "install_reviewed")
        reviewed.write_text('{"a": 1}', encoding="utf-8")
        (self.project / "rubric" / "instructor_rubric.md").write_text("# Edited\n",
                                                                      encoding="utf-8")
        os.utime(self.project / "rubric" / "instructor_rubric.md", (old, old))
        state = self.state()
        self.assertTrue(state["facts"]["rubric_changed"])
        self.assertEqual(state["next"]["key"], "spec")

    def test_a_reviewed_zip_in_the_project_folder_is_installed(self):
        import zipfile
        self.set_up_folders()
        self.add_files()
        self.prepare(spec_sha=None)
        self.add_drafts()
        self.add_spec(status="draft")
        with zipfile.ZipFile(self.project / "demo_reviewed.zip", "w") as archive:
            archive.writestr("grader/grading_spec_reviewed.json", "{}")
            archive.writestr("rubric/instructor_rubric.md", "# Reviewed\n")
        state = self.state()
        self.assertEqual(state["next"]["key"], "install_reviewed")
        self.assertEqual(state["facts"]["reviewed_zips"], ["demo_reviewed.zip"])
        self.assertEqual(stage(state, "setup")["state"], "done")   # Not a Brightspace ZIP.

    def test_a_reviewed_zip_already_extracted_by_hand_is_not_installed_again(self):
        import zipfile
        self.set_up_folders()
        self.add_files()
        self.prepare(spec_sha=None)
        self.add_drafts()
        spec = self.add_spec(status="approved")
        reviewed = self.project / "grader" / "grading_spec_reviewed.json"
        reviewed.write_text('{"reviewed": 1}', encoding="utf-8")
        old = time.time() - 60
        os.utime(reviewed, (old, old))
        with zipfile.ZipFile(self.project / "demo_reviewed.zip", "w") as archive:
            archive.writestr("grader/grading_spec_reviewed.json", '{"reviewed": 1}')
        state = self.state()
        self.assertEqual(state["facts"]["reviewed_zips"], [])
        self.assertEqual(stage(state, "rubric")["state"], "done")

    def test_course_policy_is_installed_before_the_rubric_only(self):
        self.set_up_folders()
        self.add_files()
        self.prepare(spec_sha=None)
        policies = self.workspace / "projects" / "_policies"
        policies.mkdir()
        (policies / "demo_fa26.md").write_text("minimum_attempted_fraction: 0.5\n",
                                               encoding="utf-8")
        state = self.state()
        self.assertEqual(state["next"]["key"], "setup")
        self.add_spec(status="approved")
        self.assertNotEqual(self.state()["current_stage"], "setup")

    def test_grading_is_automatic_after_approval(self):
        self.ready_to_grade()
        state = self.state()
        self.assertEqual((state["current_stage"], state["next"]["key"]), ("grade", "grade"))
        self.assertFalse(state["facts"]["checks_current"])     # continue refreshes them.
        run_path = self.grade(invalid=1)
        state = self.state()
        self.assertEqual(state["next"]["key"], "grade")
        self.assertIn("1 not scored", stage(state, "grade")["detail"])
        run_path = self.grade(run=2)
        self.review(run_path)
        state = self.state()
        self.assertEqual((state["current_stage"], state["next"]["key"]), ("grade", "grade"))
        self.assertEqual(state["next"]["text"],
                         "Write the summary and detailed results files (no AI request).")

    def test_unrecognized_folder_blocks_grading(self):
        self.ready_to_grade()
        (self.project / "submissions" / "Project03_LateStudent").mkdir()
        state = self.state()
        self.assertEqual(state["next"]["who"], "you")
        self.assertIn("Rename the submission folders", state["next"]["text"])
        self.assert_private(state)

    def test_submissions_changed_after_anonymizing(self):
        self.set_up_folders()
        self.add_files()
        self.prepare(spec_sha=None, record=True)
        self.add_drafts()
        self.add_spec(status="approved")
        self.assertEqual(self.state()["next"]["key"], "grade")
        late = (self.project / "submissions" /
                "100009-2000 - astudent Avery Student - Oct 9, 2026 718 PM")
        late.mkdir()
        (late / "late.ipynb").write_text("{}", encoding="utf-8")
        state = self.state()                     # Same students, one more attempt.
        self.assertEqual((state["current_stage"], state["next"]["key"]), ("setup", "prepare"))
        self.assertIn("continue prepares them again", " ".join(state["warnings"]))
        self.grade()
        state = self.state()
        self.assertEqual(state["next"]["who"], "you")
        self.assertIn("archive-grading", " ".join(state["warnings"]))

    def test_newer_spec_needs_a_new_run(self):
        self.ready_to_grade()
        run_path = self.grade()
        self.review(run_path)
        self.finalize(run_path)
        self.add_spec(version=2, status="approved")
        state = self.state()
        self.assertEqual(state["next"]["key"], "grade")
        self.assertTrue(state["facts"]["stale_run"])

    def test_results_then_your_edits_then_done(self):
        from ai_grader.results import results_paths
        self.ready_to_grade()
        run_path = self.grade()
        self.review(run_path)
        self.finalize(run_path)
        state = self.state()
        self.assertIsNone(state["current_stage"])
        self.assertEqual(state["next"]["who"], "you")
        self.assertIn("results\\demo_fa26_prj3_grades_summary.csv", state["next"]["text"])
        self.assertIn("1 student flagged for a check", state["next"]["text"])
        self.assertIn("results written, 1 student to check", stage(state, "grade")["detail"])
        self.assertIn("feedback ZIP for Brightspace written", stage(state, "grade")["detail"])
        self.assertIn("results\\demo_fa26_prj3_brightspace_feedback.zip", state["next"]["text"])
        self.assertIn("Add Feedback Files", state["next"]["text"])
        self.assert_private(state)

        # A deleted (or older) feedback ZIP is written again without an AI request.
        from ai_grader.brightspace_feedback import feedback_zip_path
        feedback_zip_path(self.project).unlink()
        state = self.state()
        self.assertEqual((state["current_stage"], state["next"]["key"]), ("grade", "brightspace"))
        self.assertIn("no AI request", state["next"]["text"])
        self.finalize_feedback()
        self.assertIsNone(self.state()["current_stage"])

        summary, detailed = results_paths(self.project)
        with detailed.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.reader(stream))
        header = rows[0]
        rows[1][header.index("Your Grade (out of 100)")] = "95"
        rows[1][header.index("Reason")] = "Regrade request"
        with detailed.open("w", encoding="utf-8-sig", newline="") as stream:
            csv.writer(stream).writerows(rows)
        state = self.state()
        self.assertEqual((state["current_stage"], state["next"]["key"]), ("grade", "grade"))
        self.assertIn("Apply your 1 change", state["next"]["text"])

        rows[1][header.index("Your Grade (out of 100)")] = "ninety"
        with detailed.open("w", encoding="utf-8-sig", newline="") as stream:
            csv.writer(stream).writerows(rows)
        state = self.state()
        self.assertEqual(state["next"]["who"], "you")
        self.assertIn("is not a grade from 0 to 100", " ".join(state["warnings"]))

    def test_a_hand_edited_summary_is_never_overwritten(self):
        from ai_grader.results import results_paths
        self.ready_to_grade()
        run_path = self.grade()
        self.review(run_path)
        self.finalize(run_path)
        summary, _ = results_paths(self.project)
        text = summary.read_text(encoding="utf-8-sig").replace(",90,", ",88,", 1)
        summary.write_text(text, encoding="utf-8-sig")
        state = self.state()
        self.assertEqual(state["next"]["who"], "you")
        self.assertIn("was changed by hand", " ".join(state["warnings"]))
        # Opening and saving it unchanged (other bytes, same values) is not an edit.
        summary.write_text(text.replace(",88,", ",90,").replace("\r\n", "\n"),
                           encoding="utf-8-sig")
        self.assertIsNone(self.state()["current_stage"])

    def test_detailed_file_saved_in_another_encoding(self):
        from ai_grader.results import results_paths
        self.ready_to_grade()
        run_path = self.grade()
        self.review(run_path)
        self.finalize(run_path)
        _, detailed = results_paths(self.project)
        detailed.write_bytes(detailed.read_bytes()[3:] + "Jos\xe9".encode("cp1252"))
        state = self.state()
        self.assertIn("CSV UTF-8", " ".join(state["warnings"]))
        self.assertEqual(state["next"]["who"], "you")

    def test_grades_out_of_another_total(self):
        from ai_grader.workflow_records import save_setting
        from ai_grader.results import results_paths
        self.ready_to_grade()
        run_path = self.grade()
        self.review(run_path)
        self.finalize(run_path)
        save_setting(self.project, "out_of", 85.0)
        state = self.state()
        self.assertEqual(state["next"]["key"], "grade")     # Rewrite with the new scale.
        self.assertIn("grades out of 85", stage(state, "grade")["detail"])

    # Finding the project.

    def test_resolve_by_name_from_workspace_projects_and_project_folder(self):
        self.assertEqual(resolve_status_target("demo_fa26_prj3", self.workspace),
                         ("project", self.project))
        self.assertEqual(resolve_status_target("demo_fa26_prj3", self.workspace / "projects"),
                         ("project", self.project))
        self.assertEqual(resolve_status_target("demo_fa26_prj3", self.project),
                         ("project", self.project))

    def test_resolve_without_name(self):
        self.assertEqual(resolve_status_target(None, self.workspace),
                         ("list", self.workspace / "projects"))
        self.assertEqual(resolve_status_target(None, self.project), ("project", self.project))
        elsewhere = self.workspace / "elsewhere"
        elsewhere.mkdir()
        with self.assertRaises(StatusError):
            resolve_status_target(None, elsewhere)
        with self.assertRaises(StatusError) as caught:
            resolve_status_target("nope", self.workspace)
        self.assertIn("demo_fa26_prj3", str(caught.exception))

    def test_overview_skips_the_policies_folder(self):
        self.set_up_folders()
        self.add_files()
        (self.workspace / "projects" / "other_fa26_prj2").mkdir()
        (self.workspace / "projects" / "_policies").mkdir()
        overview = projects_overview(self.workspace / "projects", cwd=self.workspace)
        self.assertEqual([item["project"] for item in overview],
                         ["demo_fa26_prj3", "other_fa26_prj2"])
        text = format_overview(self.workspace / "projects", overview)
        self.assertIn("stage 1 of 3: Set up (run continue)", text)

    # The command.

    def run_cli(self, *arguments, cwd=None):
        output = io.StringIO()
        previous = Path.cwd()
        os.chdir(cwd or self.workspace)
        try:
            with patch("sys.argv", ["ai_grader", "status", *arguments]), \
                 patch("sys.stdout", output):
                main()
        finally:
            os.chdir(previous)
        return output.getvalue()

    def test_cli_text_json_and_list(self):
        self.set_up_folders(unrecognized=1)
        self.add_files()
        self.prepare(spec_sha=None)
        text = self.run_cli("demo_fa26_prj3")
        self.assertIn("[done] 1. Set up", text)
        self.assertIn("[next] 2. Rubric", text)
        self.assertIn("[    ] 3. Grade", text)
        self.assertIn("Needs attention:", text)
        self.assertIn(self.CONTINUE, text)
        for secret in NAMES + USERNAMES + ["LateStudent"]:
            self.assertNotIn(secret, text)
        data = json.loads(self.run_cli("demo_fa26_prj3", "--json"))
        self.assertEqual(data["current_stage"], "rubric")
        self.assertIn("demo_fa26_prj3  stage 2 of 3", self.run_cli())

    def test_status_writes_nothing(self):
        self.set_up_folders()
        self.add_files()
        before = sorted(str(path) for path in self.workspace.rglob("*"))
        self.run_cli("demo_fa26_prj3")
        self.run_cli()
        self.assertEqual(before, sorted(str(path) for path in self.workspace.rglob("*")))


if __name__ == "__main__":
    unittest.main()
