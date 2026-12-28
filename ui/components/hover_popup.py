"""Popup flutuante leve ancorado a um ícone de Peeklet (hover/slider).

Usa Qt.ToolTip sem roubar foco nem alterar a geometria do main_card.
"""

from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QEvent, QObject, QPoint, QPropertyAnimation, QRect, Qt, Signal
from PySide6.QtGui import QEnterEvent, QGuiApplication, QWheelEvent
from PySide6.QtWidgets import QFrame, QLayout, QStyleFactory, QVBoxLayout, QWidget


class AnchoredHoverPopup(QWidget):
    """Card flutuante Catppuccin Mocha ancorado abaixo (ou acima) do ícone."""

    pointer_entered = Signal()
    pointer_left = Signal()
    closed = Signal()
    wheel_scrolled = Signal(int)

    HOVER_MARGIN_X: int = 0
    HOVER_MARGIN_TOP: int = 0
    HOVER_MARGIN_BOTTOM: int = 0

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("anchoredHoverPopup")
        self.setAutoFillBackground(False)
        # Evita que Breeze::Style::polish anexe sombra/blur KWin ao retângulo da margem transparente
        fusion = QStyleFactory.create("Fusion")
        if fusion is not None:
            fusion.setParent(self)
            self.setStyle(fusion)
        self.setStyleSheet("#anchoredHoverPopup { background: transparent; border: none; }")
        self.setWindowFlags(
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)

        self._emitted_closed: bool = False
        self._pointer_inside: bool = False
        self._watched_window = None
        self._expand_anim: QPropertyAnimation | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(
            self.HOVER_MARGIN_X,
            self.HOVER_MARGIN_TOP,
            self.HOVER_MARGIN_X,
            self.HOVER_MARGIN_BOTTOM,
        )
        root.setSpacing(0)
        root.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)

        self._card = QFrame(self)
        self._card.setObjectName("hoverPopupCard")
        self._card.setMouseTracking(True)
        self._card.setStyleSheet(
            """
            #hoverPopupCard {
                background-color: #181825;
                color: #cdd6f4;
                border: 1px solid #313244;
                border-radius: 10px;
            }
            """
        )
        self._card_layout = QVBoxLayout(self._card)
        self._card_layout.setContentsMargins(10, 8, 10, 8)
        self._card_layout.setSpacing(4)
        root.addWidget(self._card)

    def set_content(self, widget: QWidget) -> None:
        """Substitui o conteúdo interno do popup."""
        while self._card_layout.count():
            item = self._card_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._card_layout.addWidget(widget)
        self.adjustSize()

    def anchor_to(
        self,
        anchor_rect: QRect,
        trigger_edge: str = "TopRight",
        animate_expand: bool = False,
    ) -> None:
        """Posiciona o popup ancorado ao retângulo global do ícone."""
        self.adjustSize()
        size = self.sizeHint()
        w = max(1, size.width())
        h = max(1, size.height())

        x = anchor_rect.center().x() - w // 2
        y = anchor_rect.bottom() + 4 - self.HOVER_MARGIN_TOP

        parent = self.parentWidget()
        screen = parent.screen() if parent is not None else QGuiApplication.primaryScreen()
        if screen is None:
            screen = QGuiApplication.primaryScreen()

        if screen is not None:
            geo = screen.availableGeometry()
            # No LayerShell Wayland, coordenadas são relativas à superfície pai (independente de borda)
            surface_relative = bool(
                parent is not None and getattr(parent, "_use_layer_shell", False)
            )
            if surface_relative:
                x = max(0, min(x, max(0, parent.width() - w)))
                top_offset = int(getattr(parent, "TOP_OFFSET", 24))
                max_bottom = geo.height() - top_offset
                if y + h > max_bottom or anchor_rect.bottom() + h > max_bottom:
                    flipped_y = anchor_rect.top() - h - 4 + self.HOVER_MARGIN_BOTTOM
                    if flipped_y >= -top_offset:
                        y = flipped_y
                    else:
                        y = max(-top_offset, max_bottom - h)
            else:
                x = max(geo.left() + 6, min(x, geo.right() - w - 6))
                if y + h > geo.bottom() - 6:
                    flipped_y = anchor_rect.top() - h - 4 + self.HOVER_MARGIN_BOTTOM
                    if flipped_y >= geo.top() + 6:
                        y = flipped_y
                    else:
                        y = max(geo.top() + 6, geo.bottom() - h - 6)

        self.move(x, y)

        card_h = self._card.sizeHint().height()
        if animate_expand and card_h > 24:
            self._card.setMaximumHeight(20)
            self.show()
            self._expand_anim = QPropertyAnimation(self._card, b"maximumHeight", self)
            self._expand_anim.setDuration(120)
            self._expand_anim.setStartValue(20)
            self._expand_anim.setEndValue(card_h)
            self._expand_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            self._expand_anim.finished.connect(lambda: self._card.setMaximumHeight(16777215))
            self._expand_anim.start()
        else:
            self._card.setMaximumHeight(16777215)
            self.show()

    def close_popup(self) -> None:
        """Fecha o popup emitindo closed apenas uma vez."""
        if self._expand_anim is not None:
            self._expand_anim.stop()
        self.hide()
        if not self._emitted_closed:
            self._emitted_closed = True
            self.closed.emit()

    def is_pointer_inside(self) -> bool:
        """Retorna True se o ponteiro está atualmente sobre a superfície do popup."""
        return self._pointer_inside

    def _install_window_filter(self) -> None:
        win = self.windowHandle()
        if win is not None and win is not self._watched_window:
            if self._watched_window is not None:
                try:
                    self._watched_window.removeEventFilter(self)
                except RuntimeError:
                    pass
            self._watched_window = win
            win.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if watched is self._watched_window:
            etype = event.type()
            if etype == QEvent.Type.Enter:
                self._pointer_inside = True
                self.pointer_entered.emit()
            elif etype == QEvent.Type.Leave:
                self._pointer_inside = False
                self.pointer_left.emit()
        return super().eventFilter(watched, event)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._install_window_filter()

    def enterEvent(self, event: QEnterEvent) -> None:  # noqa: N802
        self._pointer_inside = True
        self.pointer_entered.emit()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._pointer_inside = False
        self.pointer_left.emit()
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._pointer_inside = False
        if not self._emitted_closed:
            self._emitted_closed = True
            self.closed.emit()
        super().hideEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        delta_y = event.angleDelta().y()
        if delta_y != 0:
            self.wheel_scrolled.emit(delta_y)
        event.accept()
