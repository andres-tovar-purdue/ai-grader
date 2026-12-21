"""The Brightspace feedback ZIP (Add Feedback Files). Synthetic students only."""

import csv
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from ai_grader.brightspace_feedback import (
    DEFAULT_FILE_NAME, assignment_name, feedback_state, feedback_zip_path, file_name_for,
    newest_folders, repaired_name, write_feedback_zip,
)
from ai_grader.workflow_records import file_sha256, read_record, update_record


FOLDERS = {
    "astudent": ["100001-2001 - astudent Avery Student - Dec 16, 2026 900 AM",
                 "100005-2001 - astudent Avery Student - Dec 17, 2026 1053 PM"],
    "jexample": ["100002-2002 - jexample Jordan Example - Dec 17, 2026 101 PM"],
    "rnunez": ["100003-2003 - rnunez Rosa Núñez - Dec 18, 2026 1159 PM"],
}


class FeedbackZipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "demo_fa26_prj5"
        submissions = self.project / "submissions"
        submissions.mkdir(parents=True)
        (submissions / "index.html").write_text("<html></html>", encoding="utf-8")
        for folders in FOLDERS.values():
            for folder in folders:
                (submissions / folder).mkdir()
        (self.project / "grader").mkdir()
        (self.project / "results").mkdir()
        self.summary = self.project / "results" / "demo_fa26_prj5_grades_summary.csv"

    def tearDown(self):
        self.tmp.cleanup()

    def download_zip(self, name="Project 5 - MoTeC Download Dec 21, 2026 957 AM.zip"):
        with zipfile.ZipFile(self.project / name, "w") as archive:
            archive.writestr("index.html", "<html></html>")
            archive.writestr(f"{FOLDERS['jexample'][0]}/x.ipynb", "{}")

    def write_summary(self, rows):
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow(["Student Name", "Username", "Grade", "Comment"])
        writer.writerows(rows)
        self.summary.write_text(buffer.getvalue(), encoding="utf-8-sig", newline="")
        update_record(self.project, results={"summary_sha256": file_sha256(self.summary)})

    def files(self):
        with zipfile.ZipFile(feedback_zip_path(self.project)) as archive:
            return {name: archive.read(name).decode("utf-8") for name in archive.namelist()}

    def test_one_file_per_student_in_the_newest_folder(self):
        self.download_zip()
        self.write_summary([
            ["Student, Avery", "astudent", "98",
             "Very good work!\n\nClear analysis.\n\nPoints lost: Kernel report (-0.5)."],
            ["Example, Jordan", "JExample", "100", "Excellent work!\n\nComplete."],
            ["Núñez, Rosa", "rnunez", "95", "Very good work!\n\nGood.\n\nPoints lost: x (-5)."],
        ])
        written = write_feedback_zip(self.project, self.summary)
        self.assertEqual((written["files"], written["students"], written["no_folder"],
                          written["no_comment"]), (3, 3, 0, 0))
        self.assertEqual(written["file_name"], "Feedback - Project 5 - MoTeC.txt")
        files = self.files()
        self.assertEqual(sorted(files), sorted(
            f"{FOLDERS[user][-1]}/Feedback - Project 5 - MoTeC.txt" for user in FOLDERS))
        avery = files[f"{FOLDERS['astudent'][-1]}/Feedback - Project 5 - MoTeC.txt"]
        self.assertEqual(avery, "\ufeffVery good work!\r\n\r\nClear analysis.\r\n\r\n"
                                "Points lost: Kernel report (-0.5).\r\n")
        # Returned counts and printed messages never carry usernames.
        self.assertNotIn("astudent", json.dumps({k: str(v) for k, v in written.items()}))
        self.assertTrue(feedback_state(self.project)["current"])

    def test_students_without_a_folder_or_a_comment_get_no_file(self):
        self.write_summary([
            ["Student, Avery", "astudent", "98", "Very good work!"],
            ["Late, Dana", "dlate", "90", "Very good work!"],
            ["Example, Jordan", "jexample", "80", ""],
        ])
        written = write_feedback_zip(self.project, self.summary)
        self.assertEqual((written["files"], written["no_folder"], written["no_comment"]),
                         (1, 1, 1))
        self.assertEqual(written["file_name"], DEFAULT_FILE_NAME)   # No download ZIP.
        self.assertEqual(read_record(self.project)["feedback"]["no_folder"], ["dlate"])

    def test_the_student_map_names_the_folder_when_it_has_one(self):
        (self.project / "grader" / "student_map.json").write_text(json.dumps({
            "Student_001": {"username": "astudent", "full_name": "Avery Student",
                            "newest_source_folder": FOLDERS["astudent"][0]}}),
            encoding="utf-8")
        folders = newest_folders(self.project)
        self.assertEqual(folders["astudent"], FOLDERS["astudent"][0])
        self.assertEqual(folders["jexample"], FOLDERS["jexample"][0])   # From submissions\.

    def test_a_rewritten_summary_makes_the_zip_out_of_date(self):
        self.write_summary([["Student, Avery", "astudent", "98", "Very good work!"]])
        write_feedback_zip(self.project, self.summary)
        self.assertTrue(feedback_state(self.project)["current"])
        self.write_summary([["Student, Avery", "astudent", "90", "Good work!"]])
        state = feedback_state(self.project)
        self.assertTrue(state["needed"])
        self.assertFalse(state["current"])

    def test_not_needed_before_results(self):
        self.assertFalse(feedback_state(self.project)["needed"])

    def test_assignment_name_from_the_download(self):
        self.assertIsNone(assignment_name(self.project))
        with zipfile.ZipFile(self.project / "demo_fa26_prj5_reviewed.zip", "w") as archive:
            archive.writestr("grader/grading_spec_reviewed.json", "{}")
        with zipfile.ZipFile(self.project / "notes.zip", "w") as archive:
            archive.writestr("notes.txt", "not a Brightspace download")
        self.assertIsNone(assignment_name(self.project))
        self.download_zip("Project 3: Fluent Download Nov 9, 2026 112 PM.zip"
                          .replace(":", ""))
        self.assertEqual(assignment_name(self.project), "Project 3 Fluent")

    def test_file_names_are_safe_on_windows(self):
        self.assertEqual(file_name_for('Lab 2: "Pumps" / Fans?'),
                         "Feedback - Lab 2 Pumps Fans.txt")
        self.assertEqual(file_name_for(""), DEFAULT_FILE_NAME)
        self.assertEqual(file_name_for(None), DEFAULT_FILE_NAME)

    def test_folder_names_misread_as_cp437_are_repaired(self):
        misread = "Rosa Núñez".encode("utf-8").decode("cp437")
        self.assertNotEqual(misread, "Rosa Núñez")
        self.assertEqual(repaired_name(misread), "Rosa Núñez")
        self.assertEqual(repaired_name("Rosa Núñez"), "Rosa Núñez")
        self.assertEqual(repaired_name("astudent Avery Student"), "astudent Avery Student")


if __name__ == "__main__":
    unittest.main()
