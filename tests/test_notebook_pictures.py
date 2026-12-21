"""
Notebook pictures survive name redaction (MSPE 29800 P5: "input_image
image_url must be valid base64"). Saved figures are base64 text inside the
notebook JSON; short names and usernames turned up in it by chance and were
replaced, so the API refused the student's whole request. Synthetic data only.
"""

import base64
import json
import tempfile
import unittest
from pathlib import Path

from ai_grader.submission_processing import (
    checked_view, redact_identity, redact_notebook_text, validate_anonymized_manifest,
    without_notebook_payloads, write_submission_manifest,
)


def picture(*inserts):
    """Valid base64 (length a multiple of 4) holding the given strings."""
    body = "iVBORw0KGgoAAAANSUhEUgAA" + "".join(f"+{text}/" for text in inserts)
    body += "A" * (-len(body) % 4)
    base64.b64decode(body, validate=True)
    return body + "\n"


def notebook(png, source="By Bo Li (bli)\n", code="mlp = MLPRegressor(max_iter=5000)\n",
             attachment=None, svg=None):
    cells = [
        {"cell_type": "markdown", "metadata": {}, "source": [source]},
        {"cell_type": "code", "execution_count": 1, "metadata": {}, "source": [code],
         "outputs": [
             {"output_type": "stream", "name": "stdout", "text": ["done by Bo Li\n"]},
             {"output_type": "display_data", "metadata": {},
              "data": {"image/png": png, "text/plain": ["<Figure>"]}},
         ]},
    ]
    if attachment:
        cells.append({"cell_type": "markdown", "metadata": {}, "source": ["![x](attachment:a.png)"],
                      "attachments": {"a.png": {"image/png": attachment}}})
    if svg:
        cells[1]["outputs"].append({"output_type": "display_data", "metadata": {},
                                    "data": {"image/svg+xml": svg}})
    return {"cells": cells, "metadata": {}, "nbformat": 4, "nbformat_minor": 5}


def redact(text):
    return redact_identity(text, "bli", "Bo Li")


def pictures(text):
    data = json.loads(text)
    found = []
    for cell in data["cells"]:
        for output in cell.get("outputs", []):
            if "image/png" in output.get("data", {}):
                found.append(output["data"]["image/png"])
        for bundle in (cell.get("attachments") or {}).values():
            found.append(bundle["image/png"])
    return found


class RedactNotebookTextTests(unittest.TestCase):
    def test_names_inside_pictures_are_left_alone_and_text_is_redacted(self):
        png = picture("Li", "BoLi", "bli", "Bo")
        attachment = picture("Li", "bli")
        text = json.dumps(notebook(png, attachment=attachment, svg="<svg>Bo Li</svg>"), indent=1)
        # Plain redaction corrupts both pictures.
        self.assertNotEqual(pictures(redact(text)), [png, attachment])

        result = redact_notebook_text(text, redact)

        self.assertEqual(pictures(result), [png, attachment])
        for value in pictures(result):
            base64.b64decode("".join(value.split()), validate=True)
        parsed = json.loads(result)
        self.assertEqual(parsed["cells"][0]["source"], ["By <student_name> (<username>)\n"])
        self.assertEqual(parsed["cells"][1]["outputs"][0]["text"], ["done by <student_name>\n"])
        # SVG is text: a name in it is redacted.
        self.assertNotIn("Bo Li", parsed["cells"][1]["outputs"][2]["data"]["image/svg+xml"])

    def test_without_names_in_pictures_the_text_is_exactly_plain_redaction(self):
        text = json.dumps(notebook(picture("Zz9")), indent=1)
        self.assertEqual(redact_notebook_text(text, redact), redact(text))

    def test_other_json_escapes_fall_back_to_redacting_the_parsed_strings(self):
        png = picture("Li", "x/y")
        text = json.dumps(notebook(png), indent=1).replace("/", "\\/")
        result = redact_notebook_text(text, redact)
        self.assertEqual(pictures(result), [png])
        self.assertIn("<student_name>", result)
        self.assertNotIn("Bo Li", result)

    def test_text_that_is_not_a_notebook_is_redacted_whole(self):
        self.assertEqual(redact_notebook_text("Bo Li {", redact), "<student_name> {")

    def test_checks_leave_out_picture_data_only(self):
        text = json.dumps(notebook(picture("BoLi")), indent=1)
        stripped = without_notebook_payloads(text)
        self.assertNotIn("BoLi", stripped)
        self.assertIn("By Bo Li", stripped)
        self.assertEqual(checked_view({"path": "a.ipynb", "content": text})["content"], stripped)
        self.assertEqual(checked_view({"path": "a.md", "content": text})["content"], text)


class ValidatorTests(unittest.TestCase):
    def manifest(self, content):
        return {"submissions": [{"student_id": "Student_001", "files": [
            {"path": "artifact_001_<student_name>_Project5.ipynb", "content": content}]}]}

    student_map = {"Student_001": {"username": "bli", "full_name": "Bo Li",
                                   "newest_source_folder": "1-1 - bli Bo Li - Dec 12, 2026 1100 PM",
                                   "attempts": [{"source_folder": "1-1 - bli Bo Li - Dec 12, 2026 1100 PM"}]}}

    def test_a_name_inside_a_picture_is_not_a_leak(self):
        text = json.dumps(notebook(picture("BoLi", "bli"), source="Report\n"), indent=1)
        text = text.replace("done by Bo Li", "done")
        self.assertTrue(validate_anonymized_manifest(self.manifest(text), self.student_map))

    def test_a_name_in_the_notebook_text_still_is(self):
        text = json.dumps(notebook(picture("Zz9")), indent=1)
        with self.assertRaises(RuntimeError):
            validate_anonymized_manifest(self.manifest(text), self.student_map)


class PreparationTests(unittest.TestCase):
    def test_short_names_keep_pictures_and_code_words(self):
        # A classmate "Max Tan" is named nowhere in Bo Li's text; "Tan" turns
        # up only inside a picture. Before, the picture made Max Tan count as
        # mentioned, and max_iter became <classmate_name>_iter.
        png = picture("Li", "Tan", "BoLi", "Max")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for folder, name, content in [
                ("100-1 - bli Bo Li - Dec 12, 2026 1100 PM", "Li_Bo_Project5.ipynb",
                 json.dumps(notebook(png), indent=1)),
                ("200-1 - mtan Max Tan - Dec 12, 2026 1100 PM", "Tan_Max_Project5.ipynb",
                 json.dumps(notebook(picture("Zz9"), source="Mine\n"), indent=1)),
            ]:
                (root / "submissions" / folder).mkdir(parents=True)
                (root / "submissions" / folder / name).write_text(content, encoding="utf-8")
            _, _, manifest = write_submission_manifest(root)
            submission = manifest["submissions"][0]
            prepared = root / "grader" / "anonymized_submissions" / submission["student_id"]
            files = [f["path"] for f in submission["files"] if f["path"].endswith(".ipynb")]
            text = (prepared / files[0]).read_text(encoding="utf-8")
        self.assertEqual(pictures(text), [png])
        self.assertIn("max_iter=5000", text)
        self.assertNotIn("<classmate_name>", text)
        self.assertIn("<student_name>", text)


if __name__ == "__main__":
    unittest.main()
