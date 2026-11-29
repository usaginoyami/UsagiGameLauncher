"""Leitura de imagens com limite de dimensões antes da decodificação."""
from __future__ import annotations

from PySide6.QtCore import QByteArray, QBuffer, QIODevice
from PySide6.QtGui import QImage, QImageReader

MAX_IMAGE_PIXELS = 8_000_000
MAX_IMAGE_DIMENSION = 8192


def read_bounded_image(source: str | bytes) -> QImage | None:
    """Lê uma imagem somente após validar suas dimensões declaradas no cabeçalho."""
    buffer = None
    try:
        if isinstance(source, bytes):
            buffer = QBuffer()
            buffer.setData(QByteArray(source))
            if not buffer.open(QIODevice.OpenModeFlag.ReadOnly):
                return None
            reader = QImageReader(buffer)
        else:
            reader = QImageReader(str(source))

        size = reader.size()
        width, height = size.width(), size.height()
        if (width <= 0 or height <= 0 or width > MAX_IMAGE_DIMENSION
                or height > MAX_IMAGE_DIMENSION or width * height > MAX_IMAGE_PIXELS):
            return None

        image = reader.read()
        return image if not image.isNull() else None
    except (OSError, RuntimeError, ValueError):
        return None
    finally:
        if buffer is not None:
            buffer.close()
