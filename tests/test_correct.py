import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import cv2
import numpy as np
from pypdf import PdfReader

from omrexams.correct import Correct


class CorrectTests(unittest.TestCase):
    def test_corrected_pdf_index_and_outline_preserve_full_student_id(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)
        output = Path("corrected.pdf")
        Path("sorted").mkdir()
        names = ["0-1_wide", "0-42-1_wide", "0-42-2", "0-42-3_wide", "0-9-1_wide"]

        def rendered_pages(*_):
            for stem in names:
                cv2.imwrite(f"tmp/{stem}.jpg", np.full((16, 16, 3), 255, dtype=np.uint8))
            return iter(())

        context = MagicMock()
        context.Pool.return_value.__enter__.return_value.imap_unordered.side_effect = rendered_pages
        with patch("omrexams.correct.mp.get_context", return_value=context):
            Correct("sorted", str(output.resolve()), "exam.json", 200, 80).correct()

        index = json.loads(Path("sidecar/corrected.pdf.json").read_text())
        self.assertEqual(index["mapping"], {"0": [1], "0-42": [2, 4], "0-9": [5]})
        reader = PdfReader(output)
        self.assertEqual([item.title for item in reader.outline],
                         ["Student 0", "Student 0-42", "Student 0-9"])

    def test_template_matching_detects_filled_and_empty_circles(self):
        radius = 10
        image = np.full((100, 210), 255, dtype=np.uint8)
        cv2.circle(image, (35, 50), radius, 0, 2, cv2.LINE_AA)
        cv2.circle(image, (90, 50), radius, 0, -1, cv2.LINE_AA)
        cv2.circle(image, (90, 50), radius, 0, 2, cv2.LINE_AA)
        cv2.circle(image, (150, 50), radius, 0, -1, cv2.LINE_AA)
        cv2.circle(image, (150, 50), radius, 0, 2, cv2.LINE_AA)
        metadata = {"bsize": np.array([20, 20]), "scaling": 1.0}

        _, filled, empty = Correct.detect_circles_template_matching(image, metadata)

        self.assertEqual(len(filled), 2)
        self.assertEqual(len(empty), 1)
        self.assertAlmostEqual(empty[0][0], 35, delta=1)
        self.assertTrue(any(abs(circle[0] - 90) <= 1 for circle in filled))
        self.assertTrue(any(abs(circle[0] - 150) <= 1 for circle in filled))

    def test_majority_vote_does_not_accept_a_tie(self):
        corrector = object.__new__(Correct)
        corrector.watch_flags = []
        detections = [
            [({"A"}, {"A"}, {"A": 0.8})],
            [({"A"}, {"A"}, {"A": 0.8})],
            [(set(), {"A"}, {"A": 0.1})],
            [(set(), {"A"}, {"A": 0.1})],
        ]

        majority, _, _, _, _ = corrector.majority_correction("exam.png", detections)

        self.assertEqual(majority, [set()])

    def test_majority_vote_requires_three_of_five_and_tracks_option_f(self):
        corrector = object.__new__(Correct)
        corrector.watch_flags = []
        detections = [
            [({"F"}, {"F"}, {option: 0.8 for option in "ABCDEF"})],
            [({"F"}, {"F"}, {option: 0.8 for option in "ABCDEF"})],
            [({"F"}, {"F"}, {option: 0.8 for option in "ABCDEF"})],
            [(set(), {"F"}, {option: 0.1 for option in "ABCDEF"})],
            [(set(), {"F"}, {option: 0.1 for option in "ABCDEF"})],
        ]

        majority, _, stats, _, _ = corrector.majority_correction("exam.png", detections)

        self.assertEqual(majority, [{"F"}])
        self.assertIn("F", stats[0])

    def test_stats_panel_includes_option_f(self):
        image = np.zeros((300, 400, 3), dtype=np.uint8)
        stats = [{option: 0.5 for option in "ABCDEF"}]

        with patch.object(cv2, "putText", wraps=cv2.putText) as put_text:
            Correct.add_stats_panel(
                image, stats, [{"F"}], [{"F"}], 5, np.array([0, 0]), np.array([400, 300])
            )

        self.assertIn("F:", [call.args[1] for call in put_text.call_args_list])

    def test_process_circles_rejects_missing_filled_circles(self):
        image = np.zeros((30, 30), dtype=np.uint8)

        with self.assertRaisesRegex(ValueError, "No filled or reference circles"):
            Correct.process_circles(image, image, [], [], {})

    def test_hough_detection_handles_no_candidates(self):
        image = np.full((60, 60), 255, dtype=np.uint8)
        metadata = {"bsize": np.array([20, 20]), "scaling": 1.0}

        with patch("omrexams.correct.cv2.HoughCircles", return_value=None):
            _, circles, empty = Correct.detect_circles_hough(image, metadata)

        self.assertEqual(circles, [])
        self.assertEqual(empty, [])


if __name__ == "__main__":
    unittest.main()
