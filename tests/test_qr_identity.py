import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch
from types import SimpleNamespace

import numpy as np

from omrexams.utils.crypt import binary_encrypt
from omrexams.utils.markdown import Document, QuestionRenderer
from omrexams.utils.qrdecoder import decode_top_left
from omrexams.utils import qrdecoder


class QRIdentityTests(unittest.TestCase):
    def test_four_qrs_stop_decoding_without_retrying_other_libraries(self):
        image = np.zeros((100, 100), dtype=np.uint8)
        zxing = SimpleNamespace(read_barcodes=MagicMock(return_value=[object()] * 4))
        pyzbar = SimpleNamespace(
            decode=MagicMock(return_value=[object()] * 4),
            ZBarSymbol=SimpleNamespace(QRCODE=1),
        )
        detector = MagicMock()
        detector.detectAndDecodeMulti.return_value = (
            True, ("a", "b", "c", "d"), np.zeros((4, 4, 2)), None
        )
        for library in ("zxingcpp", "pyzbar", "openCV"):
            with self.subTest(library=library), patch.object(
                qrdecoder, "available_libraries", [library, "openCV"]
            ), patch.object(
                qrdecoder, "zxingcpp", zxing, create=True
            ), patch.object(
                qrdecoder, "pyzbar", pyzbar, create=True
            ), patch.object(
                qrdecoder.cv2, "QRCodeDetector", return_value=detector
            ), patch.object(qrdecoder, "prepare_image_for_decoding") as prepare:
                with self.assertRaisesRegex(qrdecoder.A3PaperDetectedError, "Seleziona A3"):
                    qrdecoder.decode(image)
                prepare.assert_not_called()
        self.assertEqual(zxing.read_barcodes.call_count, 1)
        self.assertEqual(pyzbar.decode.call_count, 1)
        self.assertEqual(detector.detectAndDecodeMulti.call_count, 1)
    def test_decodes_hyphenated_identity_and_legacy_latex_escape(self):
        solutions = ["A", "BC"]
        encrypted = binary_encrypt(solutions, "0-12345")
        for identity in ("0-12345", "0{-}12345"):
            with self.subTest(identity=identity):
                decoded = decode_top_left(f"{identity},{encrypted}")
                self.assertEqual(decoded["student_id"], "0-12345")
                self.assertEqual(decoded["correct"], solutions)

    def test_renderer_preserves_hyphenated_identity_without_unescaping_name(self):
        with QuestionRenderer(
            student_no="0-12345",
            student_name="Student & Name",
            date=datetime(2026, 1, 1),
            language="italian",
            encrypt=False,
        ) as renderer:
            document = renderer.render(Document("---\n## Question\n- [x] Yes\n- [ ] No\n---\n"))
        self.assertIn(r"\student{0-12345}{Student \& Name}", document.dumps())


if __name__ == "__main__":
    unittest.main()
