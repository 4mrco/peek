"""Componentes reutilizáveis de UI do PEEK.

Contém:
  - ClickableIcon: QLabel clicável com sinais leftClicked / rightClicked.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QByteArray, Qt, Signal
from PySide6.QtGui import QColor, QEnterEvent, QIcon, QMouseEvent, QPainter, QPixmap, QWheelEvent
from PySide6.QtWidgets import QGraphicsOpacityEffect, QLabel, QWidget


def render_svg_pixmap(
    svg_path: Path, size: int = 18, accent_color: str | None = None
) -> QPixmap:
    """Renderiza um SVG local em HiDPI (2×) no tamanho lógico especificado."""
    if not svg_path.is_file():
        return QPixmap()
    try:
        from PySide6.QtSvg import QSvgRenderer

        svg_text = svg_path.read_text(encoding="utf-8")
        if accent_color:
            accent = QColor(accent_color)
            accent_hex = accent.name() if accent.isValid() else "#cba6f7"
            svg_text = svg_text.replace("#eef2ff", accent_hex)
        renderer = QSvgRenderer(QByteArray(svg_text.encode("utf-8")))
        if not renderer.isValid():
            return QPixmap()
        pm = QPixmap(size * 2, size * 2)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter)
        painter.end()
        pm.setDevicePixelRatio(2.0)
        return pm
    except (ImportError, OSError):
        return QPixmap()


class ClickableIcon(QLabel):
    """QLabel que emite sinais ao ser clicado com o botão esquerdo ou direito.

    Uso::

        icon = ClickableIcon(parent)
        icon.leftClicked.connect(on_left_click)
        icon.rightClicked.connect(on_right_click)
    """

    leftClicked  = Signal()
    rightClicked = Signal()

    def __init__(self, parent: QWidget | None = None, hover_bg: bool = False) -> None:
        super().__init__(parent)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hover_bg: bool = hover_bg
        self._hovered: bool = False
        if self._hover_bg:
            self._apply_hover_bg()

    def set_hover_bg(self, enabled: bool) -> None:
        """Ativa halo circular sutil no hover (mesmo padrão dos Glimpses)."""
        self._hover_bg = bool(enabled)
        self._apply_hover_bg()

    def _apply_hover_bg(self) -> None:
        radius = max(1, min(self.width(), self.height()) // 2)
        if self._hovered:
            self.setStyleSheet(
                f"QLabel {{ background-color: rgba(255, 255, 255, 0.08); border-radius: {radius}px; }}"
            )
        else:
            self.setStyleSheet(f"QLabel {{ background: transparent; border-radius: {radius}px; }}")

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.leftClicked.emit()
        elif event.button() == Qt.MouseButton.RightButton:
            self.rightClicked.emit()
        super().mousePressEvent(event)

    def enterEvent(self, event: QEnterEvent) -> None:  # noqa: N802
        self._hovered = True
        if self._hover_bg:
            self._apply_hover_bg()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        if self._hover_bg:
            self._apply_hover_bg()
        super().leaveEvent(event)


class PluginIcon(ClickableIcon):
    """Ícone 18×18 para Peeklets na barra inferior com sinais de hover e scroll."""

    hoverEntered = Signal()
    hoverLeft = Signal()
    wheelScrolled = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(24, 24)
        self.setMouseTracking(True)
        self._active: bool = False
        self._dimmed: bool = False
        self._accent_color: str = "#cba6f7"
        self._hovered: bool = False
        self._icon_source: str = ""
        self._fallback: str = "applications-other"
        self._apply_visual_state()

    def set_icon_source(self, icon_source: str, fallback: str = "applications-other") -> None:
        """Carrega ícone de arquivo local ou tema do sistema em 18×18."""
        self._icon_source = icon_source
        self._fallback = fallback
        self._render_icon()

    def set_active_state(self, active: bool, accent_color: str | None = None) -> None:
        """Aplica acento sutil diretamente no glifo SVG (sem quadrado ao redor)."""
        self._active = bool(active)
        if accent_color:
            self._accent_color = accent_color
        self._render_icon()
        self._apply_visual_state()

    def set_dimmed(self, dimmed: bool) -> None:
        """Aplica opacidade sutil (0.45) para estados desligados (ex.: Bluetooth off)."""
        self._dimmed = bool(dimmed)
        effect = self.graphicsEffect()
        if not isinstance(effect, QGraphicsOpacityEffect):
            effect = QGraphicsOpacityEffect(self)
            self.setGraphicsEffect(effect)
        effect.setOpacity(0.45 if self._dimmed else 1.0)

    def _resolve_svg_path(self) -> Path | None:
        for candidate in (self._icon_source, self._fallback):
            if candidate:
                p = Path(candidate).expanduser()
                if p.is_file() and p.suffix.lower() == ".svg":
                    return p
        return None

    def _render_icon(self) -> None:
        svg_path = self._resolve_svg_path()
        if svg_path is not None:
            try:
                from PySide6.QtSvg import QSvgRenderer

                svg_text = svg_path.read_text(encoding="utf-8")
                if self._active:
                    accent = QColor(self._accent_color)
                    accent_hex = accent.name() if accent.isValid() else "#cba6f7"
                    svg_text = svg_text.replace("#eef2ff", accent_hex)
                renderer = QSvgRenderer(QByteArray(svg_text.encode("utf-8")))
                if renderer.isValid():
                    pm = QPixmap(36, 36)
                    pm.fill(Qt.GlobalColor.transparent)
                    painter = QPainter(pm)
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    renderer.render(painter)
                    painter.end()
                    pm.setDevicePixelRatio(2.0)
                    self.setPixmap(pm)
                    return
            except (ImportError, OSError):
                pass

        icon = QIcon()
        if self._icon_source:
            path = Path(self._icon_source).expanduser()
            icon = QIcon(str(path)) if path.is_file() else QIcon.fromTheme(self._icon_source)
        if icon.isNull() and self._fallback:
            fb_path = Path(self._fallback).expanduser()
            icon = QIcon(str(fb_path)) if fb_path.is_file() else QIcon.fromTheme(self._fallback)
        if not icon.isNull():
            pm = icon.pixmap(18, 18, QIcon.Mode.Normal, QIcon.State.On)
            if self._active and not pm.isNull():
                c = QColor(self._accent_color)
                accent_c = c if c.isValid() else QColor("#cba6f7")
                painter = QPainter(pm)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(accent_c)
                w = pm.width() / pm.devicePixelRatio()
                h = pm.height() / pm.devicePixelRatio()
                painter.drawEllipse(int(w / 2 - 1.5), int(h - 3), 3, 3)
                painter.end()
            self.setPixmap(pm)
        else:
            self.setText("◈")

    def _apply_visual_state(self) -> None:
        if self._hovered:
            self.setStyleSheet(
                "QLabel { background-color: rgba(255, 255, 255, 0.08); border-radius: 12px; }"
            )
        else:
            self.setStyleSheet("QLabel { background: transparent; border-radius: 12px; }")

    def enterEvent(self, event: QEnterEvent) -> None:  # noqa: N802
        self._hovered = True
        self._apply_visual_state()
        self.hoverEntered.emit()
        QLabel.enterEvent(self, event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self._apply_visual_state()
        self.hoverLeft.emit()
        QLabel.leaveEvent(self, event)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        delta_y = event.angleDelta().y()
        if delta_y != 0:
            self.wheelScrolled.emit(delta_y)
        event.accept()


class ClickableLabel(QLabel):
    """QLabel que emite sinais ao ser clicado com o botão esquerdo ou direito.
    Muda a aparência de opacidade no hover.
    """

    leftClicked  = Signal()
    rightClicked = Signal()

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.leftClicked.emit()
        elif event.button() == Qt.MouseButton.RightButton:
            self.rightClicked.emit()
        super().mousePressEvent(event)

    def enterEvent(self, event: QEnterEvent) -> None:  # noqa: N802
        # Diminui opacidade usando QGraphicsOpacityEffect ou style? O label de texto
        # reage melhor à propriedade de color se estivéssemos estilizando texto, mas
        # opacity no stylesheet funciona nas versões mais recentes.
        self.setStyleSheet("QLabel { opacity: 0.7; }")
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self.setStyleSheet("")
        super().leaveEvent(event)


class PluginIcon(ClickableIcon):
    """Ícone 18×18 para Peeklets na barra inferior com sinais de hover e scroll."""

    hoverEntered = Signal()
    hoverLeft = Signal()
    wheelScrolled = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(24, 24)
        self.setMouseTracking(True)
        self._active: bool = False
        self._dimmed: bool = False
        self._accent_color: str = "#cba6f7"
        self._hovered: bool = False
        self._icon_source: str = ""
        self._fallback: str = "applications-other"
        self._apply_visual_state()

    def set_icon_source(self, icon_source: str, fallback: str = "applications-other") -> None:
        """Carrega ícone de arquivo local ou tema do sistema em 18×18."""
        self._icon_source = icon_source
        self._fallback = fallback
        self._render_icon()

    def set_active_state(self, active: bool, accent_color: str | None = None) -> None:
        """Aplica acento sutil diretamente no glifo SVG (sem quadrado ao redor)."""
        self._active = bool(active)
        if accent_color:
            self._accent_color = accent_color
        self._render_icon()
        self._apply_visual_state()

    def set_dimmed(self, dimmed: bool) -> None:
        """Aplica opacidade sutil (0.45) para estados desligados (ex.: Bluetooth off)."""
        self._dimmed = bool(dimmed)
        effect = self.graphicsEffect()
        if not isinstance(effect, QGraphicsOpacityEffect):
            effect = QGraphicsOpacityEffect(self)
            self.setGraphicsEffect(effect)
        effect.setOpacity(0.45 if self._dimmed else 1.0)

    def _resolve_svg_path(self) -> Path | None:
        for candidate in (self._icon_source, self._fallback):
            if candidate:
                p = Path(candidate).expanduser()
                if p.is_file() and p.suffix.lower() == ".svg":
                    return p
        return None

    def _render_icon(self) -> None:
        svg_path = self._resolve_svg_path()
        if svg_path is not None:
            try:
                from PySide6.QtSvg import QSvgRenderer

                svg_text = svg_path.read_text(encoding="utf-8")
                if self._active:
                    accent = QColor(self._accent_color)
                    accent_hex = accent.name() if accent.isValid() else "#cba6f7"
                    svg_text = svg_text.replace("#eef2ff", accent_hex)
                renderer = QSvgRenderer(QByteArray(svg_text.encode("utf-8")))
                if renderer.isValid():
                    pm = QPixmap(36, 36)
                    pm.fill(Qt.GlobalColor.transparent)
                    painter = QPainter(pm)
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    renderer.render(painter)
                    painter.end()
                    pm.setDevicePixelRatio(2.0)
                    self.setPixmap(pm)
                    return
            except (ImportError, OSError):
                pass

        icon = QIcon()
        if self._icon_source:
            path = Path(self._icon_source).expanduser()
            icon = QIcon(str(path)) if path.is_file() else QIcon.fromTheme(self._icon_source)
        if icon.isNull() and self._fallback:
            fb_path = Path(self._fallback).expanduser()
            icon = QIcon(str(fb_path)) if fb_path.is_file() else QIcon.fromTheme(self._fallback)
        if not icon.isNull():
            pm = icon.pixmap(18, 18, QIcon.Mode.Normal, QIcon.State.On)
            if self._active and not pm.isNull():
                c = QColor(self._accent_color)
                accent_c = c if c.isValid() else QColor("#cba6f7")
                painter = QPainter(pm)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(accent_c)
                w = pm.width() / pm.devicePixelRatio()
                h = pm.height() / pm.devicePixelRatio()
                painter.drawEllipse(int(w / 2 - 1.5), int(h - 3), 3, 3)
                painter.end()
            self.setPixmap(pm)
        else:
            self.setText("◈")

    def _apply_visual_state(self) -> None:
        if self._hovered:
            self.setStyleSheet(
                "QLabel { background-color: rgba(255, 255, 255, 0.08); border-radius: 12px; }"
            )
        else:
            self.setStyleSheet("QLabel { background: transparent; border-radius: 12px; }")

    def enterEvent(self, event: QEnterEvent) -> None:  # noqa: N802
        self._hovered = True
        self._apply_visual_state()
        self.hoverEntered.emit()
        QLabel.enterEvent(self, event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self._apply_visual_state()
        self.hoverLeft.emit()
        QLabel.leaveEvent(self, event)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        delta_y = event.angleDelta().y()
        if delta_y != 0:
            self.wheelScrolled.emit(delta_y)
        event.accept()
