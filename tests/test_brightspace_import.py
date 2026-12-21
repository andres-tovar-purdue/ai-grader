"""The Brightspace grades import file (Grades > Import). Synthetic students only."""

import csv
import io
import tempfile
import unittest
from pathlib import Path

from ai_grader.brightspace import BrightspaceError
from ai_grader.brightspace_import import (
    grades_exports, grades_import_path, grades_import_state, is_grades_export,
    unmatched_path, write_grades_import,
)
from ai_grader.project_setup import loose_instructor_files, sort_loose_files
from ai_grader.workflow_records import file_sha256, read_record, update_record


HEADER = ("OrgDefinedId,Username,Project 5 - MoTeC Points Grade <Numeric MaxPoints:100 "
          "Weight:100 Category:Project 5 CategoryWeight:14>,End-of-Line Indicator")


def export_text(usernames, header=HEADER):
    lines = [header] + [f"#03500000{i},#{name},,#" for i, name in enumerate(usernames)]
    return "\r\n".join(lines) + "\r\n"


class GradesImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "demo_fa26_prj5"
        (self.project / "results").mkdir(parents=True)
        (self.project / "grader").mkdir()
        self.summary = self.project / "results" / "demo_fa26_prj5_grades_summary.csv"
        self.export = self.project / "project5_grade_brightspace.csv"

    def tearDown(self):
        self.tmp.cleanup()

    def write_export(self, usernames, header=HEADER, bom=False, name=None):
        path = self.project / name if name else self.export
        path.write_text(export_text(usernames, header), encoding="utf-8-sig" if bom else "utf-8",
                        newline="")
        return path

    def write_summary(self, grades, maximum=100, out_of=None):
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow(["Student Name", "Username", "Grade", "Comment"])
        for username, grade in grades:
            writer.writerow([f"Student {username}", username, grade, "Very good work!"])
        self.summary.write_text(buffer.getvalue(), encoding="utf-8-sig", newline="")
        update_record(self.project, results={"summary_sha256": file_sha256(self.summary),
                                             "maximum": maximum, "out_of": out_of})

    def test_recognizes_a_brightspace_export_only(self):
        self.write_export(["astudent"])
        dataset = self.project / "lap_data.csv"
        dataset.write_text("time,speed\n0,10\n", encoding="utf-8")
        bom = self.write_export(["astudent"], bom=True, name="with_bom.csv")
        self.assertTrue(is_grades_export(self.export))
        self.assertTrue(is_grades_export(bom))
        self.assertFalse(is_grades_export(dataset))
        self.assertEqual([path.name for path in grades_exports(self.project)],
                         ["project5_grade_brightspace.csv", "with_bom.csv"])

    def test_set_up_leaves_the_export_at_the_top(self):
        self.write_export(["astudent"])
        (self.project / "lap_data.csv").write_text("time,speed\n0,10\n", encoding="utf-8")
        self.assertEqual(loose_instructor_files(self.project), ["lap_data.csv"])
        sorted_files = sort_loose_files(self.project)
        self.assertEqual(sorted_files["datasets"], ["lap_data.csv"])
        self.assertEqual(sorted_files["grades_export"], ["project5_grade_brightspace.csv"])
        self.assertTrue(self.export.is_file())
        self.assertFalse((self.project / "datasets" / self.export.name).exists())

    def test_grades_are_filled_in_and_differences_counted(self):
        self.write_export(["wfrazer", "allenpm", "aramthun", "nosubmit"])
        self.write_summary([("allenpm", "97.5"), ("AramThun", "100"), ("wfrazer", "92"),
                            ("dropped", "88")])
        written = write_grades_import(self.project, self.summary)
        self.assertEqual((written["written"], written["export_students"], written["no_grade"],
                          written["not_in_export"]), (3, 4, 1, 1))
        output = grades_import_path(self.project)
        self.assertFalse(output.read_bytes().startswith(b"\xef\xbb\xbf"))   # As exported.
        self.assertEqual(output.read_bytes().decode("utf-8").split("\r\n"), [
            HEADER,
            "#035000000,#wfrazer,92,#",
            "#035000001,#allenpm,97.5,#",
            "#035000002,#aramthun,100,#",
            ""])
        notes = unmatched_path(self.project).read_text(encoding="utf-8")
        self.assertIn("nosubmit", notes)
        self.assertIn("dropped", notes)
        self.assertNotIn("allenpm", notes)
        self.assertEqual(read_record(self.project)["grades_import"]["written"], 3)
        self.assertTrue(grades_import_state(self.project)["current"])
        # Every student matched: the notes file goes away.
        self.write_export(["wfrazer", "allenpm", "aramthun"])
        self.write_summary([("allenpm", "97.5"), ("aramthun", "100"), ("wfrazer", "92")])
        write_grades_import(self.project, self.summary)
        self.assertFalse(unmatched_path(self.project).exists())

    def test_a_byte_order_mark_is_kept(self):
        self.write_export(["astudent"], bom=True)
        self.write_summary([("astudent", "90")])
        write_grades_import(self.project, self.summary)
        self.assertTrue(grades_import_path(self.project).read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_the_grade_scale_must_match_the_grade_item(self):
        self.write_export(["astudent"])
        self.write_summary([("astudent", "80")], maximum=85)
        with self.assertRaises(BrightspaceError) as caught:
            write_grades_import(self.project, self.summary)
        self.assertIn("--out-of 100", str(caught.exception))
        self.assertFalse(grades_import_path(self.project).exists())
        state = grades_import_state(self.project)
        self.assertTrue(state["needed"])
        self.assertIn("out of 100", state["problem"])
        self.write_summary([("astudent", "94.1")], maximum=85, out_of=100)
        self.assertEqual(write_grades_import(self.project, self.summary)["written"], 1)

    def test_one_export_with_one_grade_item(self):
        self.write_export(["astudent"])
        self.write_export(["astudent"], name="second_export.csv")
        self.write_summary([("astudent", "90")])
        with self.assertRaises(BrightspaceError) as caught:
            write_grades_import(self.project, self.summary)
        self.assertIn("keep only the one", str(caught.exception))
        (self.project / "second_export.csv").unlink()
        two_items = (HEADER.replace(",End-of-Line Indicator", "")
                     + ",Project 4 Points Grade <Numeric MaxPoints:100>,End-of-Line Indicator")
        self.export.write_text(two_items + "\r\n#1,#astudent,,,#\r\n", encoding="utf-8")
        with self.assertRaises(BrightspaceError) as caught:
            write_grades_import(self.project, self.summary)
        self.assertIn("export only this project's grade item", str(caught.exception))

    def test_state_follows_the_summary_and_the_export(self):
        self.assertFalse(grades_import_state(self.project)["needed"])      # No results yet.
        self.write_summary([("astudent", "90")])
        self.assertFalse(grades_import_state(self.project)["needed"])      # No export.
        self.write_export(["astudent"])
        state = grades_import_state(self.project)
        self.assertEqual((state["needed"], state["current"]), (True, False))
        write_grades_import(self.project, self.summary)
        self.assertTrue(grades_import_state(self.project)["current"])
        self.write_summary([("astudent", "85")])                           # New summary.
        self.assertFalse(grades_import_state(self.project)["current"])
        write_grades_import(self.project, self.summary)
        self.write_export(["astudent", "jnew"])                            # New export.
        self.assertFalse(grades_import_state(self.project)["current"])


if __name__ == "__main__":
    unittest.main()
