"""The results files: real finalization, your edits, scaling. Synthetic data only."""

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_grader.results import results_paths, results_state, scaled
from ai_grader.workflow_continue import _write_results
from ai_grader.workflow_records import read_record, save_setting, update_record
from ai_grader.workflow_status import project_state


SPEC = {
    "schema_version": "1.0", "spec_version": "1", "status": "approved",
    "project": {"project_id": "demo_fa26_prj4", "title": "Demo", "total_points": 85},
    "sources": [{"source_id": "pdf", "source_type": "project_instructions",
                 "path": "project/a.pdf"}],
    "deliverables": [], "known_ambiguities": [],
    "tasks": [
        {"task_id": "T1", "title": "Task I: Setup", "max_points": 25, "criteria": [
            {"criterion_id": "C1", "max_points": 25, "description": "Setup",
             "requirement_type": "technical_correctness", "full_credit_condition": "Done."}]},
        {"task_id": "T2", "title": "Task II: Modeling", "max_points": 60, "criteria": [
            {"criterion_id": "C2", "max_points": 60, "description": "Modeling",
             "requirement_type": "technical_correctness", "full_credit_condition": "Done."}]},
    ],
}
STUDENTS = [("Student_001", "astudent", "Avery Student", 25, 57),
            ("Student_002", "jexample", "Jordan Example", 25, 60)]


class ResultsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "projects" / "demo_fa26_prj4"
        grader = self.project / "grader"
        self.run_path = grader / "grading_runs" / "run_v001"
        self.run_path.mkdir(parents=True)
        (grader / "grading_spec_v001.json").write_text(json.dumps(SPEC), encoding="utf-8")
        (self.run_path / "grading_spec_snapshot.json").write_text(json.dumps(SPEC),
                                                                 encoding="utf-8")
        (grader / "student_map.json").write_text(json.dumps({
            sid: {"username": user, "full_name": name} for sid, user, name, _, _ in STUDENTS}),
            encoding="utf-8")
        results = []
        for sid, _, _, task1, task2 in STUDENTS:
            results.append({"student_id": sid, "total_agent_score": task1 + task2, "tasks": [
                {"task_id": "T1", "title": "Task I: Setup", "agent_score": task1,
                 "max_points": 25, "feedback": "Setup complete.",
                 "criteria": [{"criterion_id": "C1", "agent_score": task1}]},
                {"task_id": "T2", "title": "Task II: Modeling", "agent_score": task2,
                 "max_points": 60, "feedback": "Model fitted.",
                 "criteria": [{"criterion_id": "C2", "agent_score": task2}]}]})
        (self.run_path / "grading_results.json").write_text(json.dumps(
            {"grading_spec": "grading_spec_v001.json", "results": results}), encoding="utf-8")
        with (self.run_path / "instructor_review_v001.csv").open(
                "w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["student_name", "student_id", "total_agent_score",
                             "total_instructor_score", "flag", "final_comment", "deductions",
                             "adjustment_reason"])
            writer.writerow(["Avery Student", "Student_001", "82", "", "Check the plot",
                             "Solid modeling.", "RMSE not reported (-1); Plot axes swapped (-2)",
                             ""])
            writer.writerow(["Jordan Example", "Student_002", "85", "", "",
                             "Excellent work.", "", ""])
        self.lines = []

    def tearDown(self):
        self.tmp.cleanup()

    def write(self):
        _write_results(self.project, project_state(self.project), self.lines.append)

    def rows(self, which):
        summary, detailed = results_paths(self.project)
        path = summary if which == "summary" else detailed
        with path.open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.reader(stream))

    def test_first_results_use_the_ai_grades(self):
        self.write()
        summary = self.rows("summary")
        self.assertEqual(summary[0], ["Student Name", "Username", "Grade", "Comment"])
        by_user = {row[1]: row for row in summary[1:]}
        self.assertEqual(by_user["astudent"][2], "82")
        self.assertEqual(by_user["astudent"][3],
                         "Very good work, Avery!\n\nSolid modeling.\n\n"
                         "Points lost: RMSE not reported (-1); Plot axes swapped (-2).")
        self.assertEqual(by_user["jexample"][2], "85")
        detailed = self.rows("detailed")
        header = detailed[0]
        self.assertEqual(header, ["Student Name", "Username", "Grade (out of 85)",
                                  "AI Grade (out of 85)", "Your Grade (out of 85)", "Reason",
                                  "Check", "Comment", "Task I (25)", "Task I comment",
                                  "Task II (60)", "Task II comment"])
        avery = next(row for row in detailed if row[1] == "astudent")
        self.assertEqual(avery[header.index("Task II (60)")], "57")
        self.assertEqual(avery[header.index("Check")], "Check the plot")
        self.assertEqual(avery[header.index("Your Grade (out of 85)")], "")
        self.assertEqual(results_state(self.project)["edits"], {})
        # The private record and finalization keep the trail.
        decisions = json.loads(next(self.project.glob(
            "grader/finalizations/run_v001/finalization_v*/decisions.json")).read_text())
        self.assertTrue(decisions["opt_out_review"])

    def test_results_from_before_the_greeting_are_rewritten_with_the_name(self):
        # Results written before format 3: no name in the opener.
        with patch("ai_grader.finalization.first_name", return_value=""):
            self.write()
            summary, detailed = results_paths(self.project)
            detailed_rows = self.rows("detailed")
            header = detailed_rows[0]
            for row in detailed_rows[1:]:
                if row[1] == "jexample":
                    row[header.index("Comment")] = "Outstanding report."
            with detailed.open("w", encoding="utf-8-sig", newline="") as stream:
                csv.writer(stream).writerows(detailed_rows)
            self.write()
        before = {row[1]: row for row in self.rows("summary")[1:]}
        self.assertTrue(before["astudent"][3].startswith("Very good work!\n\n"))
        record = read_record(self.project)
        update_record(self.project, results={**record["results"], "format": 2})
        self.assertFalse(results_state(self.project)["format_current"])
        self.assertFalse(project_state(self.project)["facts"]["results_current"])

        self.write()                                   # What continue does: no AI request.
        by_user = {row[1]: row for row in self.rows("summary")[1:]}
        self.assertTrue(by_user["astudent"][3].startswith("Very good work, Avery!\n\n"))
        self.assertEqual(by_user["jexample"][3], "Outstanding report.")   # Yours, as written.
        self.assertTrue(project_state(self.project)["facts"]["results_current"])
        self.assertEqual(results_state(self.project)["edits"], {})

    def test_your_grade_reason_and_comment(self):
        self.write()
        detailed = self.rows("detailed")
        header = detailed[0]
        for row in detailed[1:]:
            if row[1] == "astudent":
                row[header.index("Your Grade (out of 85)")] = "66"
                row[header.index("Reason")] = "Late submission"
            else:
                row[header.index("Comment")] = "Outstanding report."
        _, path = results_paths(self.project)
        # Saved the way Excel does: no BOM change needed, different quoting/line ends.
        with path.open("w", encoding="utf-8-sig", newline="\n") as stream:
            csv.writer(stream, quoting=csv.QUOTE_ALL).writerows(detailed)
        self.assertEqual(set(results_state(self.project)["edits"]),
                         {"Student_001", "Student_002"})
        self.write()
        by_user = {row[1]: row for row in self.rows("summary")[1:]}
        self.assertEqual(by_user["astudent"][2], "66")
        self.assertEqual(by_user["astudent"][3],
                         "Thank you for your work on this project, Avery.\n\nSolid modeling.\n\n"
                         "Points lost: RMSE not reported (-1); Plot axes swapped (-2); "
                         "Late submission (-16).")
        self.assertEqual(by_user["jexample"][3], "Outstanding report.")
        self.assertEqual(results_state(self.project)["edits"], {})

        # Clearing your grade and comment goes back to the AI grade and comment.
        detailed = self.rows("detailed")
        header = detailed[0]
        for row in detailed[1:]:
            row[header.index("Your Grade (out of 85)")] = ""
            row[header.index("Reason")] = ""
            if row[1] == "jexample":
                row[header.index("Comment")] = ""
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            csv.writer(stream).writerows(detailed)
        self.write()
        by_user = {row[1]: row for row in self.rows("summary")[1:]}
        self.assertEqual(by_user["astudent"][2], "82")
        self.assertEqual(by_user["jexample"][3], "Excellent work, Jordan!\n\nExcellent work.")

    def test_grades_typed_in_the_earlier_review_sheet_become_your_grades(self):
        review = self.run_path / "instructor_review_v001.csv"
        text = review.read_text(encoding="utf-8-sig")
        text = text.replace("Student_001,82,,", "Student_001,82,80,").replace(
            "Student_002,85,,", "Student_002,85,85,")
        review.write_text(text, encoding="utf-8-sig")
        self.write()
        header, *rows = self.rows("detailed")
        by_user = {row[1]: row for row in rows}
        self.assertEqual(by_user["astudent"][header.index("Your Grade (out of 85)")], "80")
        self.assertEqual(by_user["jexample"][header.index("Your Grade (out of 85)")], "")
        self.assertTrue(by_user["astudent"][header.index("Comment")].endswith(
            "Plot axes swapped (-2); Instructor adjustment (-2)."))

    def test_grades_out_of_100(self):
        save_setting(self.project, "out_of", 100.0)
        self.write()
        by_user = {row[1]: row for row in self.rows("summary")[1:]}
        self.assertEqual(by_user["astudent"][2], "96.5")          # 82/85 = 96.47
        self.assertIn("\n\nPoints lost (out of 85): RMSE not reported (-1); Plot axes "
                      "swapped (-2).", by_user["astudent"][3])
        self.assertEqual(by_user["jexample"][3], "Excellent work, Jordan!\n\nExcellent work.")
        self.assertEqual(by_user["jexample"][2], "100")
        header = self.rows("detailed")[0]
        self.assertEqual(header[2:4], ["Grade (out of 85)", "Grade (out of 100)"])

    def test_an_existing_run_from_the_five_stage_workflow_needs_no_ai_request(self):
        """P4 was graded by the earlier version; continue only writes the results."""
        from unittest.mock import patch
        from ai_grader.submission_checks import spec_fingerprint
        from ai_grader.workflow_continue import continue_project
        for folder in ("project", "datasets", "rubric", "reference"):
            (self.project / folder).mkdir(exist_ok=True)
        (self.project / "project" / "assignment.pdf").write_bytes(b"%PDF")
        for relative in ("project/project_instructions.md", "rubric/instructor_rubric.md",
                         "reference/reference_solution.md"):
            (self.project / relative).write_text("# Draft\n", encoding="utf-8")
        import os, time
        old = time.time() - 600
        for relative in ("project/project_instructions.md", "rubric/instructor_rubric.md",
                         "reference/reference_solution.md"):
            os.utime(self.project / relative, (old, old))
        for _, user, name, _, _ in STUDENTS:
            folder = (self.project / "submissions" /
                      f"100001-2000 - {user} {name} - Nov 20, 2026 900 PM")
            folder.mkdir(parents=True)
            (folder / f"{user}_pr04_notebook.ipynb").write_text("{}", encoding="utf-8")
        grader = self.project / "grader"
        sha = spec_fingerprint(SPEC)
        (grader / "submission_manifest.json").write_text(json.dumps({
            "submission_count": 2, "unparsed_folder_count": 0,
            "submissions": [{"student_id": sid, "files": [],
                             "deliverable_checks": {"spec_sha256": sha}}
                            for sid, _, _, _, _ in STUDENTS]}), encoding="utf-8")
        (grader / "anonymized_submissions").mkdir()
        state = project_state(self.project)
        self.assertEqual((state["current_stage"], state["next"].get("key")), ("grade", "grade"))
        with patch("ai_grader.ai_client.get_client",
                   side_effect=AssertionError("no AI request expected")):
            state = continue_project(self.project, say=self.lines.append)
        self.assertIsNone(state["current_stage"])
        summary, detailed = results_paths(self.project)
        self.assertTrue(summary.is_file() and detailed.is_file())
        self.assertIn("Results written", " ".join(self.lines))

    def test_scaling_rounds_half_up_to_one_decimal(self):
        self.assertEqual(scaled(82, 85, 100), 96.5)
        self.assertEqual(scaled(83.5, 85, 100), 98.2)
        self.assertEqual(scaled(85, 85, 100), 100)


if __name__ == "__main__":
    unittest.main()
