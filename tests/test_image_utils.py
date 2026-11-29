from __future__ import annotations

import struct
import sys
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from usagi_launcher.ui.image_utils import MAX_IMAGE_PIXELS, read_bounded_image  # noqa: E402


def png_header(width: int, height: int) -> bytes:
    data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    chunk = b"IHDR" + data
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(data)) + chunk
            + struct.pack(">I", zlib.crc32(chunk)))


class BoundedImageTests(unittest.TestCase):
    def test_rejects_excessive_dimensions_before_decoding(self):
        image = png_header(MAX_IMAGE_PIXELS + 1, 1)
        self.assertIsNone(read_bounded_image(image))

    def test_rejects_excessive_single_dimension(self):
        image = png_header(9000, 1)
        self.assertIsNone(read_bounded_image(image))

    def test_reads_small_valid_image(self):
        from PySide6.QtCore import QByteArray, QBuffer, QIODevice
        from PySide6.QtGui import QImage

        image = QImage(3, 2, QImage.Format.Format_RGB32)
        image.fill(0x336699)
        data = QByteArray()
        buffer = QBuffer(data)
        self.assertTrue(buffer.open(QIODevice.OpenModeFlag.WriteOnly))
        self.assertTrue(image.save(buffer, "PNG"))
        buffer.close()

        decoded = read_bounded_image(bytes(data))
        self.assertIsNotNone(decoded)
        self.assertEqual((decoded.width(), decoded.height()), (3, 2))


if __name__ == "__main__":
    unittest.main()
