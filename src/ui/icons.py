from functools import lru_cache

from PySide6.QtCore import QByteArray, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QAbstractButton


PATHS = {
    "metrix": "M12 2.5 21 7.5v9l-9 5-9-5v-9z M7 16V9l5 4 5-4v7",
    "files": "M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9H3z M7 11h10 M7 14h7",
    "settings": "M4 6h5m4 0h7 M4 12h10m4 0h2 M4 18h2m4 0h10 "
                "M9 4v4h4V4z M14 10v4h4v-4z M6 16v4h4v-4z",
    "new-file": "M7 3h7l4 4v5 M14 3v5h4 M11 21H6V3h1 M17 13v8m-4-4h8",
    "open-file": "M3 17V6h6l2 2h8v3 M3 19l3-8h16l-3 8z",
    "search": "M15.5 15.5 20 20 M17 11a6 6 0 1 1-12 0 6 6 0 0 1 12 0z",
    "clear": "M7 7l10 10 M17 7 7 17",
    "enter": "M20 5v8H4 M9 8l-5 5 5 5",
    "folder-location": "M3 19V6h6l2 2h9v11z M11 15l6-4m-4 0h4v4",
    "back": "M20 12H4 M10 6l-6 6 6 6",
    "next": "M4 12h16 M14 6l6 6-6 6",
    "prepare": "M9 5H5v16h14V5h-4 M9 8V3h6v5z M8 12h8m-8 4h6",
    "scan": "M4 9V4h5m6 0h5v5m0 6v5h-5m-6 0H4v-5 M4 12h16",
    "camera": "M4 7h11v10H4z M15 10l5-3v10l-5-3",
    "capture-play": "M8 5l11 7-11 7z",
    "capture-pause": "M9 6v12m6-12v12",
    "capture-stop": "M7 7h10v10H7z",
    "filter": "M4 5h16l-6 7v6l-4 2v-8z",
    "downsample": "M5 5h14v14H5z M9 9h6v6H9z",
    "mesh": "M12 3 21 19H3z M7.5 11h9 M7.5 11 12 19l4.5-8",
    "patch": "M3 9V4h5m8 0h5v5m0 6v5h-5m-8 0H3v-5 M8 12h8m-4-4v8",
    "smooth": "M3 16c4 0 5-8 9-8s5 8 9 8",
    "roi-move": "M4 3l15 9-7 1-3 7z",
    "roi-rectangle": "M4 5h16v14H4z",
    "roi-polygon": "M4 6l7 3 8-5 1 13-9 3-7-4z",
    "roi-lasso": "M6 16c-6-2-4-11 4-12 10-2 14 8 7 12-4 3-11 1-11-2 0-2 5-1 4 2l-3 5",
    "roi-crop": "M6 3v15h15 M3 6h15v15",
    "roi-delete": "M4 6h16 M9 6V3h6v3 M6 6l1 15h10l1-15 M10 10v7m4-7v7",
    "roi-invert": "M4 4h16v16H4z M4 20 20 4 M9 15h6v-6",
    "roi-undo": "M9 5l-5 5 5 5 M4 10h10a5 5 0 0 1 0 10",
    "roi-redo": "M15 5l5 5-5 5 M20 10H10a5 5 0 0 0 0 10",
    "export": "M5 13v6h14v-6 M12 15V4m-4 4 4-4 4 4",
    "measure": "M4 9h16v6H4z M8 9v3m4-3v3m4-3v3",
    "inspect": "M12 3v4m0 10v4 M3 12h4m10 0h4 M18 12a6 6 0 1 1-12 0 6 6 0 0 1 12 0z",
    "report": "M6 3h8l4 4v14H6z M14 3v5h4 M9 17v-2m3 2v-5m3 5v-3",
    "model": "M12 3 20 7.5v9L12 21l-8-4.5v-9z M4 7.5l8 4.5 8-4.5 M12 12v9",
    "reset": "M4 10a8 8 0 1 1 1.7 7 M4 5v5h5",
    "expand": "M5 9l7 7 7-7",
    "collapse": "M9 5l7 7-7 7",
    "check": "M5 12l4 4L19 6",
    "empty": "M8 12h8",
    "more": "M5 12h.3 M11.8 12h.4 M18.7 12h.3",
    "import-model": "M11 3 4 7v10l7 4 7-4v-5 M4 7l7 4v10 M18 3v7m-3-3 3 3 3-3",
    "import-cloud": "M4 9h.2 M8 5h.2 M11 11h.2 M6 15h.2 M4 20h.2 M11 19h.2 "
                    "M15 15h.2 M20 19h.2 M19 3v9m-3-3 3 3 3-3",
    "folder": "M3 6h7l2 2h9v11H3z",
    "file": "M6 3h8l4 4v14H6z M14 3v5h4 M9 12h6m-6 4h6",
    "up": "M12 20V4 M6 10l6-6 6 6",
    "new-folder": "M3 6h7l2 2h9v11H3z M8 13h8m-4-4v8",
    "list": "M8 6h12M8 12h12M8 18h12 M4 6h.2 M4 12h.2 M4 18h.2",
    "details": "M4 4h16v16H4z M4 9h16 M4 14h16 M10 9v11",
}


@lru_cache(maxsize=None)
def icon(name: str, size: int = 16) -> QIcon:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<path fill="none" stroke="#e4eaf3" stroke-width="1.65" '
        f'stroke-linecap="round" stroke-linejoin="round" d="{PATHS[name]}"/>'
        '</svg>'
    )
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    result = QIcon()
    for scale in (1, 1.5, 2, 3):
        pixels = round(size * scale)
        image = QPixmap(pixels, pixels)
        image.setDevicePixelRatio(scale)
        image.fill(Qt.GlobalColor.transparent)
        with QPainter(image) as painter:
            renderer.render(painter)
        result.addPixmap(image)
    return result


def set_button_icon(button: QAbstractButton, name: str, size: int = 16) -> None:
    button.setIcon(icon(name, size))
    button.setIconSize(QSize(size, size))
