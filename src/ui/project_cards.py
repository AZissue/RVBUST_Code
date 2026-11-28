from PySide6.QtCore import QEvent, QModelIndex, QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QStyledItemDelegate, QStyle

from .icons import icon

DETAIL_ROLE = Qt.ItemDataRole.UserRole + 1
PREVIEW_ROLE = Qt.ItemDataRole.UserRole + 2


class ProjectCardDelegate(QStyledItemDelegate):
    menu_requested = Signal(QModelIndex, QPoint)

    @staticmethod
    def card_rect(rect):
        return rect.adjusted(2, 3, -10, -9)

    @staticmethod
    def controls(card):
        return (
            QRect(card.right() - 29, card.top() + 9, 22, 22),
            QRect(card.right() - 29, card.bottom() - 29, 22, 22),
        )

    def editorEvent(self, event, model, option, index):
        if event.type() in (
            QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
            QEvent.Type.MouseButtonDblClick,
        ) and event.button() == Qt.MouseButton.LeftButton:
            check, menu = self.controls(self.card_rect(option.rect))
            pos = event.position().toPoint()
            if check.contains(pos) or menu.contains(pos):
                if event.type() == QEvent.Type.MouseButtonRelease:
                    if check.contains(pos):
                        state = Qt.CheckState(index.data(Qt.ItemDataRole.CheckStateRole))
                        new_state = Qt.CheckState.Unchecked if state == Qt.CheckState.Checked else Qt.CheckState.Checked
                        model.setData(index, new_state.value, Qt.ItemDataRole.CheckStateRole)
                    else:
                        self.menu_requested.emit(index, event.globalPosition().toPoint())
                return True
        if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Menu:
            self.menu_requested.emit(index, option.widget.viewport().mapToGlobal(option.rect.bottomRight()))
            return True
        return super().editorEvent(event, model, option, index)

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        card = self.card_rect(option.rect)
        checked = Qt.CheckState(index.data(Qt.ItemDataRole.CheckStateRole)) == Qt.CheckState.Checked
        selected = checked or bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        focused = bool(option.state & QStyle.StateFlag.State_HasFocus)
        surface = "#3f2c35" if selected else "#292f39" if hovered else "#252a33"
        outline = "#f38e99" if focused else "#aa616d" if selected else "#414955"
        painter.setBrush(QColor(surface))
        painter.setPen(QPen(QColor(outline)))
        painter.drawRoundedRect(card, 9, 9)

        preview_area = card.adjusted(9, 9, -9, -53)
        clip = QPainterPath()
        clip.addRoundedRect(preview_area.toRectF(), 5, 5)
        painter.save()
        painter.setClipPath(clip)
        painter.fillRect(preview_area, QColor("#1b1e25"))
        preview = index.data(PREVIEW_ROLE)
        if preview is not None:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawPixmap(preview_area, preview, preview.rect())
        else:
            glyph = index.data(Qt.ItemDataRole.DecorationRole)
            if isinstance(glyph, QIcon):
                icon_rect = QRect(0, 0, 40, 40)
                icon_rect.moveCenter(preview_area.center())
                glyph.paint(painter, icon_rect)
        painter.restore()

        title = card.adjusted(10, card.height() - 47, -34, -24)
        detail = card.adjusted(10, card.height() - 24, -34, -5)
        alignment = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        font = painter.font()
        font.setBold(True)
        painter.setFont(font)
        text = painter.fontMetrics().elidedText(
            index.data(Qt.ItemDataRole.DisplayRole), Qt.TextElideMode.ElideRight, title.width()
        )
        painter.setPen(QColor("#eef0f4"))
        painter.drawText(title, alignment, text)
        font.setBold(False)
        font.setPixelSize(12)
        painter.setFont(font)
        painter.setPen(QColor("#abb4c1"))
        painter.drawText(detail, alignment, index.data(DETAIL_ROLE))
        check, menu = self.controls(card)
        painter.setBrush(QColor("#8e3844" if checked else "#222730"))
        painter.setPen(QColor("#cb818b" if checked else "#7b8594"))
        painter.drawRoundedRect(check.adjusted(2, 2, -2, -2), 4, 4)
        if checked:
            icon("check", 14).paint(painter, check.adjusted(4, 4, -4, -4))
        painter.setBrush(QColor("#333945"))
        painter.setPen(QColor("#555e6c"))
        painter.drawRoundedRect(menu, 5, 5)
        icon("more", 16).paint(painter, menu.adjusted(3, 3, -3, -3))
        painter.restore()
