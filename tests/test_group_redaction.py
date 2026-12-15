"""Group projects: other students' names are redacted too. Synthetic data only."""

import json
import tempfile
import unittest
from pathlib import Path

from ai_grader.itemized_feedback import label_problem
from ai_grader.repo_evidence import redact as redact_repository_text
from ai_grader.repo_evidence import redact_path
from ai_grader.submission_checks import refresh_submission_checks
from ai_grader.submission_processing import (
    anonymize_relative_path, classmates_for, redact_identity, validate_anonymized_manifest,
    write_submission_manifest,
)
import test_grading as grading_fixtures


# Two teammates hand in the same team report; a third student, whose surname
# is an ordinary word, works alone and is named by no one.
TEAM_REPORT = (
    "Team Beam report\n"
    "Members: Ava Marsh (amarsh2) and Ben Nolan (bnolan)\n"
    "Ben ran the mesh study; Nolan wrote section 3. The stress field is smooth.\n"
)
DOWNLOAD = [
    ("100-1 - amarsh2 Ava Marsh - Oct 30, 2026 1150 PM", {
        "team_report.md": TEAM_REPORT,
        "nolan_section.py": "# by Ben\nprint('beam')\n",
    }),
    ("200-1 - bnolan Ben Nolan - Oct 30, 2026 1159 PM", {
        "team_report.md": TEAM_REPORT,
    }),
    ("300-1 - dfield7 Dana Field - Nov 8, 2026 0424 PM", {
        "report.md": "My own beam. The displacement field converges.\n",
    }),
]
NAMES = ["ava", "marsh", "amarsh2", "ben ", "nolan", "bnolan", "dana", "dfield7"]


def write_download(root):
    for folder_name, files in DOWNLOAD:
        folder = root / "submissions" / folder_name
        folder.mkdir(parents=True)
        for name, content in files.items():
            (folder / name).write_text(content, encoding="utf-8")


class GroupDownloadTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        write_download(self.root)
        # Before this change the validator refused this download.
        _, map_path, self.manifest = write_submission_manifest(self.root)
        self.student_map = json.loads(map_path.read_text(encoding="utf-8"))
        self.by_id = {item["student_id"]: item for item in self.manifest["submissions"]}

    def file(self, student_id, ending):
        return next(item for item in self.by_id[student_id]["files"]
                    if item["path"].endswith(ending))

    def test_team_report_names_every_member_with_placeholders(self):
        content = self.file("Student_001", "team_report.md")["content"]
        self.assertIn("Members: <student_name> (<username>) and "
                      "<classmate_name> (<classmate_username>)", content)
        # A mentioned teammate's first name and surname alone are redacted too.
        self.assertIn("<classmate_name> ran the mesh study; <classmate_name> wrote", content)
        teammate = self.file("Student_002", "team_report.md")["content"]
        self.assertIn("Members: <classmate_name> (<classmate_username>) and "
                      "<student_name> (<username>)", teammate)

    def test_no_name_or_username_reaches_the_model(self):
        serialized = json.dumps(self.manifest).casefold()
        for name in NAMES:
            self.assertNotIn(name, serialized)
        anonymized = self.root / "grader" / "anonymized_submissions"
        for path in anonymized.rglob("*"):
            if path.is_file():
                text = (path.relative_to(anonymized).as_posix() + "\n"
                        + path.read_text(encoding="utf-8")).casefold()
                for name in NAMES:
                    self.assertNotIn(name, text, path.name)

    def test_teammate_surname_in_a_file_name_becomes_classmate(self):
        record = self.file("Student_001", "_section.py")
        self.assertTrue(record["path"].endswith("classmate_section.py"), record["path"])
        self.assertEqual(record["content"], "# by <classmate_name>\nprint('beam')\n")

    def test_unmentioned_classmate_ordinary_surname_is_left_alone(self):
        # Nobody names the third student, so "field" stays in the team report.
        self.assertIn("The stress field is smooth.",
                      self.file("Student_001", "team_report.md")["content"])
        # Her own surname is still redacted from her own files, as before.
        self.assertIn("displacement <student_name> converges",
                      self.file("Student_003", "report.md")["content"])

    def test_private_map_lists_mentioned_classmates_only_when_there_are_some(self):
        self.assertEqual(self.student_map["Student_001"]["classmates_mentioned"], ["bnolan"])
        self.assertEqual(self.student_map["Student_002"]["classmates_mentioned"], ["amarsh2"])
        self.assertNotIn("classmates_mentioned", self.student_map["Student_003"])
        self.assertEqual(classmates_for(self.student_map, "Student_001"),
                         [("bnolan", "Ben Nolan", True), ("dfield7", "Dana Field", False)])

    def test_refreshed_deliverable_checks_point_to_the_prepared_files(self):
        spec, _, _ = grading_fixtures.GradingTests().make_project(self.root / "fixture")
        spec["deliverables"] = [{"deliverable_id": "section", "description": "Section script",
                                 "required": True, "file_patterns": ["*_section.py"]}]
        (self.root / "grader" / "grading_spec_v001.json").write_text(
            json.dumps(spec), encoding="utf-8")
        _, manifest = refresh_submission_checks(self.root)
        check = manifest["submissions"][0]["deliverable_checks"]["checks"][0]
        self.assertEqual(check["status"], "exact_match")
        self.assertEqual(check["artifact_paths"],
                         [self.file("Student_001", "_section.py")["path"]])


class LeakMessageTests(unittest.TestCase):
    def test_validator_says_where_without_naming_anyone(self):
        student_map = {
            "Student_001": {"username": "amarsh2", "full_name": "Ava Marsh",
                            "newest_source_folder": "100-1 - amarsh2 Ava Marsh - x",
                            "attempts": [{"source_folder": "100-1 - amarsh2 Ava Marsh - x"}]},
            "Student_002": {"username": "bnolan", "full_name": "Ben Nolan",
                            "newest_source_folder": "200-1 - bnolan Ben Nolan - x",
                            "attempts": [{"source_folder": "200-1 - bnolan Ben Nolan - x"}]},
        }
        manifest = {"submissions": [{"student_id": "Student_001", "files": [
            {"path": "artifact_001_report.md", "content": "by Ben Nolan"},
            {"path": "artifact_002_bnolan_notes.md", "content": "notes"},
        ]}]}
        with self.assertRaises(RuntimeError) as caught:
            validate_anonymized_manifest(manifest, student_map)
        message = str(caught.exception)
        self.assertIn("Student_002's full name in Student_001, artifact_001_report.md", message)
        self.assertIn("Student_002's username in Student_001, a file name", message)
        for name in ("ben", "nolan", "ava", "marsh"):
            self.assertNotIn(name, message.casefold())


class RedactionRuleTests(unittest.TestCase):
    def test_one_name_inside_another_is_not_cut_in_two(self):
        text = "Joann Lee and Ann Lee"
        self.assertEqual(
            redact_identity(text, "jlee1", "Joann Lee", [("alee2", "Ann Lee", False)]),
            "<student_name> and <classmate_name>")
        self.assertEqual(
            redact_identity(text, "alee2", "Ann Lee", [("jlee1", "Joann Lee", False)]),
            "<classmate_name> and <student_name>")

    def test_a_decided_mention_is_not_looked_for_again(self):
        # Preparation decides mentions once from all of a student's files.
        self.assertEqual(redact_identity("Nolan, Ben", "amarsh2", "Ava Marsh",
                                         [("bnolan", "Ben Nolan", False)]), "Nolan, Ben")
        self.assertEqual(redact_identity("Ben did it", "amarsh2", "Ava Marsh",
                                         [("bnolan", "Ben Nolan", True)]),
                         "<classmate_name> did it")

    def test_the_students_own_name_wins_a_shared_first_name(self):
        text = "Ben Nolan and Ben Ortiz met. Ben presented."
        self.assertEqual(
            redact_identity(text, "bnolan", "Ben Nolan", [("bortiz", "Ben Ortiz", False)]),
            "<student_name> and <classmate_name> met. <student_name> presented.")

    def test_without_classmates_nothing_changes(self):
        self.assertEqual(redact_identity("Ben Nolan (bnolan): Nolan's code", "bnolan",
                                         "Ben Nolan"),
                         "<student_name> (<username>): <student_name>'s code")

    def test_artifact_paths_say_classmate(self):
        path = anonymize_relative_path(Path("Ben_Nolan_notes.md"), 4, "amarsh2", "Ava Marsh",
                                       classmates=[("bnolan", "Ben Nolan", True)])
        self.assertEqual(path.as_posix(), "artifact_004_classmate_notes.md")

    def test_repository_files_are_redacted_the_same_way(self):
        identity = {"username": "amarsh2", "full_name": "Ava Marsh",
                    "classmates": [("bnolan", "Ben Nolan", None)]}
        self.assertEqual(
            redact_repository_text("README by Ava Marsh and Ben Nolan (team-beam-gh)",
                                   identity, "team-beam-gh"),
            "README by <student_name> and <classmate_name> (<repo_owner>)")
        self.assertEqual(redact_path("docs/Ben_Nolan_notes.md", identity, "team-beam-gh")
                         .as_posix(), "docs/classmate_notes.md")

    def test_a_team_list_written_last_name_first_counts_as_a_mention(self):
        text = "Team: Marsh, Ava; Nolan, Ben. Nolan meshed the beam."
        self.assertEqual(
            redact_identity(text, "amarsh2", "Ava Marsh", [("bnolan", "Ben Nolan", None)]),
            "Team: <student_name>, <student_name>; <classmate_name>, <classmate_name>. "
            "<classmate_name> meshed the beam.")
        # One part alone is not a mention: an unnamed classmate's surname that
        # is an ordinary word stays.
        self.assertEqual(
            redact_identity("The stress field.", "amarsh2", "Ava Marsh",
                            [("dfield7", "Dana Field", None)]),
            "The stress field.")

    def test_comment_labels_may_not_show_classmate_placeholders(self):
        self.assertIn("<classmate_name>", label_problem("Section by <classmate_name> missing"))


if __name__ == "__main__":
    unittest.main()
