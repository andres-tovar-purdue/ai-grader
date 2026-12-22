"""
Repository evidence goes to the model only when the rubric asks for a
repository (MSPE 29800 P5: one student's linked repository made the request
exceed the context window; the assignment has no GitHub part). Synthetic data.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_grader import grading


FACTS = '{\n  "evidence_type": "github_repository_facts",\n  "fetch_status": "%s"\n}\n'


def submission(root, with_repository=True, facts="cloned"):
    files = [("artifact_001_report.md", "MY REPORT\n", None)]
    if facts:
        files.append(("artifact_002_github_repo_facts.json", FACTS % facts, "github_repository"))
    if with_repository:
        files.append(("github_repo/artifact_003_notes.md", "REPO NOTES\n", "github_repository"))
    records = []
    for path, content, source in files:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(content, encoding="utf-8")
        record = {"path": path, "file_type": "text", "extension": ".md",
                  "size_bytes": len(content), "content": content}
        if source:
            record["source"] = source
        records.append(record)
    return {"student_id": "Student_001", "files": records}


def prompt(spec, sub, root):
    with patch.object(grading, "deliverable_presence_checks", lambda s, p: {}):
        return grading.build_student_input(spec, sub, root, "I")[0]["content"][0]["text"]


NO_REPOSITORY = {"project": {"title": "Python notebook project"}, "tasks": []}
WITH_REPOSITORY = {"project": {"title": "Notebook and GitHub repository"}, "tasks": []}


class RepositoryScopeTests(unittest.TestCase):
    def test_repository_files_left_out_when_the_rubric_has_no_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            text = prompt(NO_REPOSITORY, submission(root), root)
        self.assertIn("MY REPORT", text)
        self.assertNotIn("REPO NOTES", text)
        self.assertNotIn("github_repo/artifact_003_notes.md", text)
        self.assertNotIn("artifact_002_github_repo_facts.json", text)
        self.assertIn("GITHUB REPOSITORY EVIDENCE LEFT OUT", text)
        self.assertIn("2 file(s)", text)

    def test_repository_files_kept_when_the_rubric_mentions_one(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            text = prompt(WITH_REPOSITORY, submission(root), root)
        self.assertIn("REPO NOTES", text)
        self.assertNotIn("EVIDENCE LEFT OUT", text)

    def test_students_without_repository_files_get_no_note(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            text = prompt(NO_REPOSITORY, submission(root, with_repository=False), root)
        self.assertIn("MY REPORT", text)
        self.assertNotIn("EVIDENCE LEFT OUT", text)

    def test_a_student_with_only_the_no_link_facts_record_is_unchanged(self):
        # Once anyone in the class links a repository, every other student
        # gets a "no repository link" facts record. Leaving it out changed all
        # their requests, so no saved response could be reused (P5 section 1).
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sub = submission(root, with_repository=False, facts="no_repository_link")
            text = prompt(NO_REPOSITORY, sub, root)
            spec_with_repository = prompt(WITH_REPOSITORY, sub, root)
        self.assertIn("no_repository_link", text)
        self.assertIn("artifact_002_github_repo_facts.json", text)
        self.assertNotIn("EVIDENCE LEFT OUT", text)
        # Same evidence as a rubric that asks for a repository would get.
        self.assertEqual(text.split("TEXT AND PRESENCE EVIDENCE:")[1],
                         spec_with_repository.split("TEXT AND PRESENCE EVIDENCE:")[1])

    def test_mentions_are_found_anywhere_in_the_rubric(self):
        self.assertTrue(grading.spec_uses_repository({"x": [{"y": "push to your Repository"}]}))
        self.assertFalse(grading.spec_uses_repository(NO_REPOSITORY))


if __name__ == "__main__":
    unittest.main()
