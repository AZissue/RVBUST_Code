from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap, QPolygonF


ILLUSTRATION_SIZE = QSize(132, 76)
OUTLINE = "#9eacc0"
REFERENCE = "#b6c6d8"
ACCENT = "#ff9ca2"


def stroke(painter, color, width=1.5, style=Qt.PenStyle.SolidLine):
    painter.setPen(QPen(QColor(color), width, style, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    painter.setBrush(Qt.BrushStyle.NoBrush)


def line(painter, *points):
    painter.drawPolyline(QPolygonF([QPointF(x, y) for x, y in points]))


def shape(painter, points, fill):
    painter.setBrush(QColor(fill))
    painter.drawPolygon(QPolygonF([QPointF(x, y) for x, y in points]))
    painter.setBrush(Qt.BrushStyle.NoBrush)


def feature_alignment(painter):
    profile = [(31, 24), (55, 24), (55, 35), (88, 35), (88, 58), (31, 58)]
    painter.save()
    painter.translate(41, 22)
    painter.rotate(-11)
    painter.translate(-31, -24)
    stroke(painter, OUTLINE, 1.4, Qt.PenStyle.DashLine)
    shape(painter, profile, "#324056")
    painter.restore()

    stroke(painter, REFERENCE)
    shape(painter, profile, "#354354")
    painter.drawEllipse(QPointF(43, 40), 4, 4)
    painter.drawEllipse(QPointF(74, 47), 4, 4)
    stroke(painter, ACCENT, 2.3)
    line(painter, (42, 24), (55, 24), (55, 35), (68, 35))
    line(painter, (77, 58), (88, 58), (88, 47))
    painter.drawEllipse(QPointF(43, 40), 4, 4)


def marker_alignment(painter):
    stroke(painter, OUTLINE)
    shape(painter, [(21, 24), (48, 19), (54, 57), (27, 62)], "#354354")
    shape(painter, [(79, 20), (108, 26), (104, 61), (75, 55)], "#354354")
    for start, end, color in (
        ((31, 32), (88, 30), ACCENT),
        ((43, 40), (101, 41), "#9ad8eb"),
        ((35, 53), (84, 50), "#f5cc91"),
    ):
        stroke(painter, color, 1.2, Qt.PenStyle.DashLine)
        line(painter, start, end)
        stroke(painter, color)
        painter.setBrush(QColor(color))
        for point in (start, end):
            painter.drawEllipse(QPointF(*point), 2.6, 2.6)


def turntable_alignment(painter):
    stroke(painter, "#8296af", 1.2, Qt.PenStyle.DashLine)
    line(painter, (48, 26), (76, 19))
    line(painter, (48, 29), (76, 45))
    stroke(painter, REFERENCE)
    painter.setBrush(QColor("#354354"))
    painter.drawRoundedRect(QRectF(17, 18, 24, 17), 3, 3)
    shape(painter, [(41, 23), (48, 20), (48, 33), (41, 30)], "#354354")
    line(painter, (29, 35), (29, 58))
    line(painter, (18, 64), (29, 45), (40, 64))
    line(painter, (29, 58), (29, 64))

    painter.drawArc(QRectF(60, 47, 57, 14), 180 * 16, 180 * 16)
    line(painter, (60, 54), (60, 49))
    line(painter, (117, 54), (117, 49))
    painter.setBrush(QColor("#354354"))
    painter.drawEllipse(QRectF(60, 42, 57, 14))
    shape(painter, [(78, 27), (87, 22), (99, 27), (99, 44), (90, 48), (78, 43)], "#45566c")
    line(painter, (78, 27), (90, 32), (99, 27))
    line(painter, (90, 32), (90, 48))
    stroke(painter, ACCENT, 1.5, Qt.PenStyle.DashLine)
    line(painter, (89, 12), (89, 49))
    stroke(painter, ACCENT, 2)
    painter.drawArc(QRectF(69, 33, 39, 13), 205 * 16, 146 * 16)
    line(painter, (101, 38), (107, 40), (108, 45))


DRAW_ILLUSTRATION = {
    "features": feature_alignment,
    "markers": marker_alignment,
    "turntable": turntable_alignment,
}


@lru_cache(maxsize=None)
def scan_illustration(algorithm):
    icon = QIcon()
    for scale in (1, 1.5, 2, 3):
        image = QPixmap(ILLUSTRATION_SIZE * scale)
        image.setDevicePixelRatio(scale)
        image.fill(Qt.GlobalColor.transparent)
        with QPainter(image) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            DRAW_ILLUSTRATION[algorithm](painter)
        icon.addPixmap(image)
    return icon
