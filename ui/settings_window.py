"""Centro de Controle do PEEK — janela de configurações e diagnóstico.

Abre como janela independente (não bloqueia a sidebar).
Expõe:
  - Toggle de serviço (pausa/retoma a escuta do KWin hotcorner)
  - Placeholder de atalho de teclado (para implementação futura)
  - Painel de logs: exibe as últimas 50 linhas de peek.log

Design: Catppuccin Mocha — consistente com a sidebar.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from ui.components.clickable_icon import ClickableLabel, is_safe_regular_file
from PySide6.QtCore import Property, QEasingCurve, QPropertyAnimation, Qt, Signal, Slot, QTimer
from PySide6.QtDBus import QDBusConnection, QDBusInterface
from PySide6.QtGui import QColor, QFont, QIcon, QPainter
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QGridLayout,
    QLineEdit,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    QScrollArea,
)

from core.config import VALID_TRIGGER_EDGES, load_config, save_config
from core.logger import LOG_PATH
from core.plugins.registry import DECLARATIVE_PLUGINS_DIR, discover_all

# ── Paleta Catppuccin Mocha ───────────────────────────────────────────────
_BG_BASE     = "#1e1e2e"
_BG_SURFACE  = "#181825"
_BG_MANTLE   = "#11111b"
_BG_OVERLAY  = "#313244"
_TEXT_MAIN   = "#cdd6f4"
_TEXT_SUB    = "#a6adc8"
_TEXT_MUTED  = "#6c7086"
_ACCENT_MAUVE = "#cba6f7"
_ACCENT_BLUE  = "#89b4fa"
_ACCENT_GREEN = "#a6e3a1"
_ACCENT_RED   = "#f38ba8"
_RADIUS       = "12px"
_RADIUS_SM    = "8px"

# ── Catppuccin Mocha Palette Reference ──
PREDEFINED_COLORS = [
    "#f38ba8", "#fab387", "#f9e2af", "#a6e3a1",
    "#89dceb", "#74c7ec", "#89b4fa", "#b4befe",
    "#cba6f7", "#f5c2e7", "#cdd6f4", "#a6adc8",
    "#1e1e2e", "#181825", "#11111b", "#313244",
]

class ColorPickerDialog(QDialog):
    """Modal dialog for picking a hex color."""
    
    color_previewed = Signal(str)
    color_applied = Signal(str)
    preview_canceled = Signal()

    def __init__(self, current_hex: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Color Picker")
        self.setFixedSize(280, 300)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint)

        self._selected_color = current_hex
        self._setup_ui()
        
        self.setStyleSheet("""
            QDialog {
                background-color: #1e1e2e;
                color: #cdd6f4;
            }
            QLabel {
                color: #cdd6f4;
                font-size: 12px;
            }
            QCheckBox {
                color: #cdd6f4;
                font-size: 11px;
            }
            QLineEdit {
                background-color: #11111b;
                color: #cdd6f4;
                border: 1px solid #313244;
                border-radius: 6px;
                padding: 4px;
                font-family: monospace;
            }
            QPushButton {
                background-color: #313244;
                color: #cdd6f4;
                border: none;
                border-radius: 6px;
                padding: 6px 12px;
            }
            QPushButton:hover {
                background-color: #45475a;
            }
            QPushButton:pressed {
                background-color: #2a2a3c;
            }
            QPushButton#btnApply {
                background-color: #cba6f7;
                color: #11111b;
                font-weight: bold;
            }
            QPushButton#btnApply:hover {
                background-color: #b4befe;
            }
        """)

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(16)
        
        # ── Color Grid ──
        grid_layout = QGridLayout()
        grid_layout.setSpacing(8)
        row, col = 0, 0
        for hex_code in PREDEFINED_COLORS:
            btn = QPushButton()
            btn.setFixedSize(24, 24)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(f"background-color: {hex_code}; border-radius: 12px;")
            btn.clicked.connect(lambda _, h=hex_code: self._set_hex_text(h))
            grid_layout.addWidget(btn, row, col)
            col += 1
            if col > 7:
                col = 0
                row += 1
                
        layout.addLayout(grid_layout)
        
        # ── Hex Editor and Preview ──
        hex_layout = QHBoxLayout()
        
        self._preview_frame = QFrame()
        self._preview_frame.setFixedSize(24, 24)
        self._preview_frame.setStyleSheet(f"background-color: {self._selected_color}; border-radius: 6px; border: 1px solid #313244;")
        hex_layout.addWidget(self._preview_frame)
        
        lbl_hash = QLabel("#")
        lbl_hash.setFont(QFont("monospace", 12))
        hex_layout.addWidget(lbl_hash)
        
        self._hex_input = QLineEdit()
        self._hex_input.setText(self._selected_color.lstrip("#"))
        self._hex_input.setMaxLength(6)
        self._hex_input.textChanged.connect(self._on_hex_changed)
        hex_layout.addWidget(self._hex_input)
        
        layout.addLayout(hex_layout)
        
        layout.addStretch()
        
        self.live_preview_cb = QCheckBox("Manter painel PEEK visível para teste")
        self.live_preview_cb.setChecked(True)
        layout.addWidget(self.live_preview_cb)
        
        # ── Buttons ──
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        
        btn_cancel = QPushButton("Cancelar")
        btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_cancel.clicked.connect(self.reject)
        btn_layout.addWidget(btn_cancel)
        
        btn_apply = QPushButton("Aplicar")
        btn_apply.setObjectName("btnApply")
        btn_apply.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_apply.clicked.connect(self._on_apply)
        btn_layout.addWidget(btn_apply)
        
        layout.addLayout(btn_layout)

    @Slot(str)
    def _set_hex_text(self, hex_code: str) -> None:
        self._hex_input.setText(hex_code.lstrip("#"))

    @Slot(str)
    def _on_hex_changed(self, text: str) -> None:
        if re.match(r"^[0-9a-fA-F]{6}$", text) or re.match(r"^[0-9a-fA-F]{3}$", text):
            self._selected_color = f"#{text.lower()}"
            self._preview_frame.setStyleSheet(f"background-color: {self._selected_color}; border-radius: 6px; border: 1px solid #313244;")
            self.color_previewed.emit(self._selected_color)

    def reject(self) -> None:
        self.preview_canceled.emit()
        super().reject()

    @Slot()
    def _on_apply(self) -> None:
        text = self._hex_input.text()
        if re.match(r"^[0-9a-fA-F]{6}$", text) or re.match(r"^[0-9a-fA-F]{3}$", text):
            self._selected_color = f"#{text.lower()}"
            self.color_applied.emit(self._selected_color)
            self.accept()
        else:
            self._hex_input.setText(self._selected_color.lstrip("#"))

    def get_color(self) -> str:
        return self._selected_color

# ── Custom Slide Switch ───────────────────────────────────────────────────

class SlideSwitch(QWidget):
    """Slide Switch estilo iOS desenhado via QPainter.

    Emite o sinal ``toggled(bool)`` como um QCheckBox normal.
    """

    toggled = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._checked: bool = False
        self._thumb_x: float = 0.0  # 0.0 = esquerda, 1.0 = direita

        self.setFixedSize(44, 24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._anim = QPropertyAnimation(self, b"thumb_pos", self)
        self._anim.setDuration(160)
        self._anim.setEasingCurve(QEasingCurve.Type.InOutCubic)

    # ── Signal helpers ────────────────────────────────────────────────
    # O sinal Qt ``toggled`` é emitido automaticamente pelo toggle().
    # Use switch.toggled.connect(callback) como qualquer QWidget.

    # ── Property animada ──────────────────────────────────────────────
    def _get_thumb_pos(self) -> float:
        return self._thumb_x

    def _set_thumb_pos(self, value: float) -> None:
        self._thumb_x = value
        self.update()

    thumb_pos = Property(float, _get_thumb_pos, _set_thumb_pos)

    # ── API pública ───────────────────────────────────────────────────
    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, checked: bool, animate: bool = True) -> None:
        if not animate:
            self._anim.stop()
            self._checked = checked
            self._thumb_x = 1.0 if checked else 0.0
            self.update()
            return
        if self._checked == checked:
            return
        self._checked = checked
        self._animate_to(1.0 if checked else 0.0)

    def toggle(self) -> None:
        self._checked = not self._checked
        self._animate_to(1.0 if self._checked else 0.0)
        self.toggled.emit(self._checked)

    # ── Eventos ───────────────────────────────────────────────────────
    def mousePressEvent(self, event) -> None:
        self.toggle()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        w, h = self.width(), self.height()
        r = h / 2
        margin = 3
        thumb_d = h - 2 * margin  # diâmetro da bolinha

        # ── Track (fundo) ─────────────────────────────────────────────
        track_color = QColor("#cba6f7") if self._checked else QColor("#313244")
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(track_color)
        p.drawRoundedRect(0, 0, w, h, r, r)

        # ── Thumb (bolinha) ───────────────────────────────────────────
        travel = w - 2 * margin - thumb_d
        thumb_x = int(margin + self._thumb_x * travel)
        thumb_y = margin
        p.setBrush(QColor("#ffffff"))
        p.drawEllipse(thumb_x, thumb_y, thumb_d, thumb_d)

        p.end()

    # ── Animação ──────────────────────────────────────────────────────
    def _animate_to(self, target: float) -> None:
        self._anim.stop()
        self._anim.setStartValue(self._thumb_x)
        self._anim.setEndValue(target)
        self._anim.start()

class ControlCenter(QWidget):
    """Janela de configurações e diagnóstico do PEEK."""

    _PREVIEW_SLIDE_COOLDOWN_SEC: float = 2.0

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(None)
        self._centered: bool = False
        self._last_preview_slide_mono: float = 0.0

        self._config = load_config()
        self._current_primary: str = self._config["primary_color"]
        self._current_bg: str = self._config["bg_color"]
        self._current_opacity: int = int(self._config["bg_opacity"])
        self._current_edge: str = self._config["trigger_edge"]
        self._visualizer_enabled: bool = bool(self._config.get("visualizer_enabled", False))
        self._enabled_plugins: list[str] = list(self._config["enabled_plugins"])
        self._service_active: bool = self._query_service_active()
        
        self._setup_window()

        # ── Early Severing (Wayland) ──────────────────────────────────────────
        # WA_NativeWindow força a criação imediata do QWindow nativo ANTES do
        # primeiro show(). Isso garante que setTransientParent(None) seja
        # chamado antes que o compositor associe qualquer parent implícito.
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
        handle = self.windowHandle()
        if handle is not None:
            handle.setTransientParent(None)

        self._auto_refresh_timer = QTimer(self)
        self._auto_refresh_timer.setInterval(5000)
        self._auto_refresh_timer.timeout.connect(self._on_auto_refresh_logs)

        self._setup_ui()

    # ── Setup ─────────────────────────────────────────────────────────────

    def _setup_window(self) -> None:
        self.setWindowTitle("PEEK — Control Center")
        self.setMinimumSize(540, 500)
        self.resize(620, 680)
        self.setStyleSheet(self._global_stylesheet(self._current_primary, self._current_bg))
        # Qt.Window garante janela de topo raiz independente e redimensionável no Wayland.
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowCloseButtonHint
            | Qt.WindowType.WindowMinMaxButtonsHint
        )

    def showEvent(self, event) -> None:  # noqa: N802
        """Centraliza na tela e corta o parentesco transiente nativo.

        Centralizar aqui (em vez do __init__) garante que o QScreen já esteja
        disponível, e que a geometria seja recalculada mesmo se o monitor mudar.
        O corte de transient parent evita que o KWin ancore esta janela relativa
        a qualquer outra (ex: a sidebar) no protocolo Wayland.
        """
        super().showEvent(event)
        if self._log_view.isVisible():
            self._auto_refresh_timer.start()

        # ── Corte do parentesco transiente nativo ───────────────────────
        handle = self.windowHandle()
        if handle is not None:
            handle.setTransientParent(None)

        # ── Centralizar uma única vez (na primeira exibição) ────────────
        if not self._centered:
            self._centered = True
            screen = self.screen()
            if screen is not None:
                rect = screen.availableGeometry()
                self.move(
                    rect.center().x() - self.width() // 2,
                    rect.center().y() - self.height() // 2,
                )

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._auto_refresh_timer.stop()

    def _setup_ui(self) -> None:
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        
        scroll_area = QScrollArea(self)
        scroll_area.setWidgetResizable(True)
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        scroll_area.setObjectName("mainScroll")
        main_layout.addWidget(scroll_area)
        
        content_widget = QWidget()
        scroll_area.setWidget(content_widget)

        root = QVBoxLayout(content_widget)
        root.setContentsMargins(24, 24, 24, 24)
        root.setSpacing(20)

        # ── Header ──────────────────────────────────────────────────────
        root.addLayout(self._build_header())

        # ── Card: Serviço ─────────────────────────────────────────────────────
        root.addWidget(self._build_service_card())

        # ── Card: Aparência ──────────────────────────────────────────────────
        root.addWidget(self._build_appearance_card())

        # ── Card: Glimpses ───────────────────────────────────────────────────
        root.addWidget(self._build_peeklets_card())

        # ── Card: Autostart ────────────────────────────────────────────────
        root.addWidget(self._build_autostart_card())

        # ── Card: Atalho ─────────────────────────────────────────────────────
        root.addWidget(self._build_shortcut_card())

        # ── Card: Diagnóstico / Logs ──────────────────────────────────────
        root.addWidget(self._build_logs_card(), stretch=1)

        # ── Footer ──────────────────────────────────────────────────────
        root.addLayout(self._build_footer())

        ideal_w = min(720, max(600, content_widget.sizeHint().width() + 24))
        self.resize(ideal_w, 680)

    # ── Builders dos blocos de UI ─────────────────────────────────────────

    def _build_header(self) -> QHBoxLayout:
        layout = QHBoxLayout()
        layout.setSpacing(12)

        icon_lbl = QLabel("◈")
        icon_lbl.setObjectName("headerIcon")
        layout.addWidget(icon_lbl)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)

        title = QLabel("PEEK")
        title.setObjectName("headerTitle")
        title_col.addWidget(title)

        subtitle = QLabel("Centro de Controle")
        subtitle.setObjectName("headerSubtitle")
        title_col.addWidget(subtitle)

        layout.addLayout(title_col)
        layout.addStretch()

        self._status_badge = QLabel("")
        self._status_badge.setObjectName(
            "ledStatusActive" if self._service_active else "ledStatusPaused"
        )
        self._status_badge.setFixedSize(16, 16)
        layout.addWidget(self._status_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        return layout

    def _build_service_card(self) -> QFrame:
        card = self._make_card()
        layout = QVBoxLayout(card)
        layout.setSpacing(16)

        # Título da seção
        lbl = QLabel("SERVIÇO")
        lbl.setObjectName("sectionLabel")
        layout.addWidget(lbl)

        # Linha toggle
        row = QHBoxLayout()
        row.setSpacing(16)
        desc_col = QVBoxLayout()

        name = QLabel("PEEK Overlay")
        name.setObjectName("settingName")
        desc_col.addWidget(name)

        desc = QLabel("Ativa a detecção do canto da tela via KWin")
        desc.setObjectName("settingDesc")
        desc.setWordWrap(True)
        desc_col.addWidget(desc)

        row.addLayout(desc_col, 1)

        self._service_toggle = SlideSwitch()
        self._service_toggle.setChecked(self._service_active, animate=False)
        self._service_toggle.toggled.connect(self._on_service_toggled)
        row.addWidget(self._service_toggle, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addLayout(row)

        # Linha escolha de canto de ativação (somente cantos superiores)
        edge_row = QHBoxLayout()
        edge_row.setSpacing(16)
        edge_desc_col = QVBoxLayout()

        edge_name = QLabel("Canto de Ativação")
        edge_name.setObjectName("settingName")
        edge_desc_col.addWidget(edge_name)

        edge_desc = QLabel("Define em qual canto superior o mouse invoca o painel")
        edge_desc.setObjectName("settingDesc")
        edge_desc.setWordWrap(True)
        edge_desc_col.addWidget(edge_desc)

        edge_row.addLayout(edge_desc_col, 1)

        self._edge_combo = QComboBox()
        self._edge_combo.setObjectName("edgeCombo")
        self._edge_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self._edge_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self._edge_combo.addItem("Canto Superior Direito", "TopRight")
        self._edge_combo.addItem("Canto Superior Esquerdo", "TopLeft")
        edge_idx = self._edge_combo.findData(self._current_edge)
        self._edge_combo.setCurrentIndex(edge_idx if edge_idx >= 0 else 0)
        self._edge_combo.currentIndexChanged.connect(self._on_trigger_edge_changed)
        edge_row.addWidget(self._edge_combo, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addLayout(edge_row)

        return card

    def _build_shortcut_card(self) -> QFrame:
        card = self._make_card()
        layout = QVBoxLayout(card)
        layout.setSpacing(16)

        lbl = QLabel("ATALHO DE TECLADO")
        lbl.setObjectName("sectionLabel")
        layout.addWidget(lbl)

        row = QHBoxLayout()
        row.setSpacing(16)
        desc_col = QVBoxLayout()

        name = QLabel("Abrir / Fechar PEEK")
        name.setObjectName("settingName")
        desc_col.addWidget(name)

        desc = QLabel("Atalho global via KDE (Wayland)")
        desc.setObjectName("settingDesc")
        desc.setWordWrap(True)
        desc_col.addWidget(desc)

        row.addLayout(desc_col, 1)

        self._shortcut_btn = QPushButton("⌨ Configurar no KDE")
        self._shortcut_btn.setObjectName("btnShortcut")
        self._shortcut_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._shortcut_btn.clicked.connect(self._on_configure_shortcut)
        row.addWidget(self._shortcut_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addLayout(row)

        # Dica de como usar
        hint = QLabel("Cria a ação do PEEK no KDE e abre as Configurações de Atalhos do sistema.")
        hint.setObjectName("infoText")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        return card

    def _build_autostart_card(self) -> QFrame:
        """Card de Autostart com padrão XDG (arquivo .desktop em ~/.config/autostart)."""
        card = self._make_card()
        layout = QVBoxLayout(card)
        layout.setSpacing(16)

        lbl = QLabel("INICIALIZAÇÃO")
        lbl.setObjectName("sectionLabel")
        layout.addWidget(lbl)

        row = QHBoxLayout()
        row.setSpacing(16)
        desc_col = QVBoxLayout()

        name = QLabel("Iniciar com o sistema")
        name.setObjectName("settingName")
        desc_col.addWidget(name)

        desc = QLabel("Inicia o PEEK automaticamente com o KDE (XDG Autostart)")
        desc.setObjectName("settingDesc")
        desc.setWordWrap(True)
        desc_col.addWidget(desc)

        row.addLayout(desc_col, 1)

        self._autostart_toggle = SlideSwitch()
        self._autostart_toggle.setChecked(self._is_autostart_enabled(), animate=False)
        self._autostart_toggle.toggled.connect(self._on_autostart_toggled)
        row.addWidget(self._autostart_toggle, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addLayout(row)
        return card

    def _build_logs_card(self) -> QFrame:
        card = self._make_card()
        layout = QVBoxLayout(card)
        layout.setSpacing(12)

        # Header da seção com LED de saúde, botão expandir e botão refresh
        header_row = QHBoxLayout()

        lbl = QLabel("DIAGNÓSTICO")
        lbl.setObjectName("sectionLabel")
        header_row.addWidget(lbl)

        # LED de saúde — colorido via CSS / objectName dinâmico
        self._health_led = QLabel("")
        self._health_led.setObjectName("ledOk")
        self._health_led.setFixedSize(12, 12)
        header_row.addSpacing(6)
        header_row.addWidget(self._health_led, 0, Qt.AlignmentFlag.AlignVCenter)

        header_row.addStretch()

        # Botão expandir/recolher log
        self._toggle_log_btn = QPushButton("Mostrar Log")
        self._toggle_log_btn.setObjectName("btnRefresh")
        self._toggle_log_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_log_btn.clicked.connect(self._toggle_log_view)
        header_row.addWidget(self._toggle_log_btn)

        self._refresh_btn = QPushButton("↻")
        self._refresh_btn.setObjectName("btnRefreshIcon")
        self._refresh_btn.setFixedSize(28, 28)
        self._refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh_btn.clicked.connect(self._load_logs)
        header_row.addWidget(self._refresh_btn)

        layout.addLayout(header_row)

        # Área de texto para os logs (começa oculta)
        self._log_view = QTextEdit()
        self._log_view.setObjectName("logView")
        self._log_view.setReadOnly(True)
        self._log_view.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._log_view.setFont(QFont("JetBrains Mono, Monospace", 13))
        self._log_view.setFixedHeight(240)
        self._log_view.hide()  # Começa recolhido
        layout.addWidget(self._log_view)

        # Carrega os logs (e define a cor do LED)
        self._load_logs()

        return card

    def _build_appearance_card(self) -> QFrame:
        card = self._make_card()
        layout = QVBoxLayout(card)
        layout.setSpacing(16)

        lbl = QLabel("APARÊNCIA")
        lbl.setObjectName("sectionLabel")
        layout.addWidget(lbl)

        # ── Seção: Cor Principal ──
        primary_row = QHBoxLayout()
        
        primary_name = QLabel("Cor Principal")
        primary_name.setObjectName("settingName")
        primary_row.addWidget(primary_name)
        
        primary_row.addStretch()
        
        # Botão Editar (indicador visual embutido)
        self._btn_edit_primary = QPushButton("Editar")
        self._btn_edit_primary.setObjectName("btnEditColor")
        self._btn_edit_primary.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_edit_primary.setStyleSheet(self._get_color_btn_css(self._current_primary))
        self._btn_edit_primary.clicked.connect(lambda: self._open_color_picker("primary"))
        primary_row.addWidget(self._btn_edit_primary, 0, Qt.AlignmentFlag.AlignVCenter)
        
        layout.addLayout(primary_row)
        
        # ── Seção: Cor de Fundo ──
        bg_row = QHBoxLayout()
        
        bg_name = QLabel("Cor de Fundo")
        bg_name.setObjectName("settingName")
        bg_row.addWidget(bg_name)
        
        bg_row.addStretch()
        
        # Botão Editar (indicador visual embutido)
        self._btn_edit_bg = QPushButton("Editar")
        self._btn_edit_bg.setObjectName("btnEditColor")
        self._btn_edit_bg.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_edit_bg.setStyleSheet(self._get_color_btn_css(self._current_bg))
        self._btn_edit_bg.clicked.connect(lambda: self._open_color_picker("background"))
        bg_row.addWidget(self._btn_edit_bg, 0, Qt.AlignmentFlag.AlignVCenter)
        
        layout.addLayout(bg_row)

        # ── Seção: Transparência do Painel ──
        opacity_row = QHBoxLayout()
        opacity_row.setSpacing(12)

        opacity_name = QLabel("Transparência")
        opacity_name.setObjectName("settingName")
        opacity_row.addWidget(opacity_name)

        opacity_row.addStretch()

        self._opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self._opacity_slider.setObjectName("opacitySlider")
        self._opacity_slider.setRange(30, 100)
        self._opacity_slider.setValue(self._current_opacity)
        self._opacity_slider.setFixedWidth(140)
        self._opacity_slider.setCursor(Qt.CursorShape.PointingHandCursor)
        self._opacity_slider.valueChanged.connect(self._on_opacity_preview)
        self._opacity_slider.sliderReleased.connect(self._on_opacity_committed)
        opacity_row.addWidget(self._opacity_slider, 0, Qt.AlignmentFlag.AlignVCenter)

        self._opacity_value_lbl = QLabel(f"{self._current_opacity}%")
        self._opacity_value_lbl.setObjectName("opacityValue")
        self._opacity_value_lbl.setFixedWidth(38)
        self._opacity_value_lbl.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        opacity_row.addWidget(self._opacity_value_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addLayout(opacity_row)

        # ── Toggle Visualizador de Áudio (por player, opcional) ──
        vis_row = QHBoxLayout()
        vis_row.setSpacing(16)
        vis_desc_col = QVBoxLayout()

        vis_name = QLabel("Visualizador de áudio")
        vis_name.setObjectName("settingName")
        vis_desc_col.addWidget(vis_name)

        vis_desc = QLabel("Espectro reativo do player ativo (PipeWire, sem fallback global)")
        vis_desc.setObjectName("settingDesc")
        vis_desc.setWordWrap(True)
        vis_desc_col.addWidget(vis_desc)

        vis_row.addLayout(vis_desc_col, 1)

        self._visualizer_toggle = SlideSwitch()
        self._visualizer_toggle.setChecked(self._visualizer_enabled, animate=False)
        self._visualizer_toggle.toggled.connect(self._on_visualizer_toggled)
        vis_row.addWidget(self._visualizer_toggle, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addLayout(vis_row)

        # Separador visual sutil
        sep = QFrame()
        sep.setFixedHeight(1)
        sep.setStyleSheet(f"background-color: {_BG_OVERLAY}; margin-top: 8px; margin-bottom: 8px;")
        layout.addWidget(sep)

        # ── Toggle Seguir Sistema ──
        row = QHBoxLayout()
        row.setSpacing(16)
        desc_col = QVBoxLayout()

        name = QLabel("Seguir tema do sistema")
        name.setObjectName("settingName")
        desc_col.addWidget(name)

        desc = QLabel("Sincroniza as cores do PEEK com o tema do KDE Plasma")
        desc.setObjectName("settingDesc")
        desc.setWordWrap(True)
        desc_col.addWidget(desc)

        row.addLayout(desc_col, 1)

        self._theme_toggle = SlideSwitch()
        self._theme_toggle.setChecked(False, animate=False)
        row.addWidget(self._theme_toggle, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addLayout(row)
        return card

    def _build_peeklets_card(self) -> QFrame:
        card = self._make_card()
        layout = QVBoxLayout(card)
        layout.setSpacing(12)

        header_row = QHBoxLayout()
        lbl = QLabel("GLIMPSES")
        lbl.setObjectName("sectionLabel")
        header_row.addWidget(lbl)
        header_row.addStretch()

        template_btn = QPushButton("＋ Modelo")
        template_btn.setObjectName("btnRefresh")
        template_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        template_btn.setToolTip("Cria um modelo JSON em ~/.config/peek/plugins/ e abre a pasta")
        template_btn.clicked.connect(self._on_create_glimpse_template)
        header_row.addWidget(template_btn)

        reload_btn = QPushButton("↻ Recarregar declarativos")
        reload_btn.setObjectName("btnRefresh")
        reload_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        reload_btn.clicked.connect(self._on_reload_peeklets)
        header_row.addWidget(reload_btn)
        layout.addLayout(header_row)

        subtitle = QLabel("Micro-ferramentas opcionais na barra inferior do PEEK")
        subtitle.setObjectName("settingDesc")
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)

        self._peeklets_list_layout = QVBoxLayout()
        self._peeklets_list_layout.setContentsMargins(0, 4, 0, 4)
        self._peeklets_list_layout.setSpacing(10)
        layout.addLayout(self._peeklets_list_layout)
        self._refresh_peeklets_list()

        hint = QLabel(f"Declarativos JSON: {DECLARATIVE_PLUGINS_DIR}")
        hint.setObjectName("infoText")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        return card

    def _refresh_peeklets_list(self) -> None:
        while self._peeklets_list_layout.count():
            item = self._peeklets_list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

        descriptors = discover_all()
        by_id = {d.id: d for d in descriptors}
        self._enabled_plugins = [pid for pid in self._enabled_plugins if pid in by_id]

        ordered = [by_id[pid] for pid in self._enabled_plugins if pid in by_id]
        ordered.extend(d for d in descriptors if d.id not in self._enabled_plugins)

        enabled_count = len(self._enabled_plugins)
        for desc in ordered:
            is_enabled = desc.id in self._enabled_plugins
            pos_idx = self._enabled_plugins.index(desc.id) if is_enabled else -1

            row_frame = QFrame()
            row_frame.setObjectName("peekletRow")
            row_layout = QHBoxLayout(row_frame)
            row_layout.setContentsMargins(10, 8, 10, 8)
            row_layout.setSpacing(10)

            icon_lbl = QLabel()
            icon_lbl.setFixedSize(18, 18)
            icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            icon_path = Path(desc.icon).expanduser()
            if is_safe_regular_file(icon_path):
                ic = QIcon(str(icon_path))
            elif icon_path.is_symlink() or icon_path.exists():
                ic = QIcon()
            else:
                ic = QIcon.fromTheme(desc.icon)
            if ic.isNull():
                ic = QIcon.fromTheme("applications-other")
            if not ic.isNull():
                icon_lbl.setPixmap(ic.pixmap(18, 18, QIcon.Mode.Normal, QIcon.State.On))
            else:
                icon_lbl.setText("◈")
            row_layout.addWidget(icon_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

            text_col = QVBoxLayout()
            text_col.setSpacing(2)
            title_row = QHBoxLayout()
            title_row.setSpacing(6)
            name_lbl = QLabel(desc.name)
            name_lbl.setObjectName("settingName")
            title_row.addWidget(name_lbl)

            tag_lbl = QLabel("Built-in" if desc.kind == "builtin" else "JSON")
            tag_lbl.setObjectName("badgeSoon")
            if desc.kind == "declarative" and isinstance(desc.manifest, dict):
                cmds: list[str] = []
                for key in ("status", "left_click"):
                    cfg = desc.manifest.get(key)
                    if isinstance(cfg, dict) and isinstance(cfg.get("argv"), list):
                        cmds.append(f"{key}: {' '.join(cfg['argv'])}")
                hover_cfg = desc.manifest.get("hover")
                if isinstance(hover_cfg, dict) and isinstance(hover_cfg.get("cmd_argv"), list):
                    cmds.append(f"hover: {' '.join(hover_cfg['cmd_argv'])}")
                wheel_cfg = desc.manifest.get("wheel")
                if isinstance(wheel_cfg, dict):
                    for wkey in ("up_argv", "down_argv"):
                        if isinstance(wheel_cfg.get(wkey), list):
                            cmds.append(f"wheel.{wkey}: {' '.join(wheel_cfg[wkey])}")
                right_cfg = desc.manifest.get("right_click")
                if isinstance(right_cfg, dict) and isinstance(right_cfg.get("menu"), list):
                    for item in right_cfg["menu"]:
                        if isinstance(item, dict) and isinstance(item.get("argv"), list):
                            cmds.append(f"menu: {' '.join(item['argv'])}")
                if cmds:
                    tag_lbl.setToolTip("Comandos declarados:\n" + "\n".join(cmds[:8]))
            title_row.addWidget(tag_lbl)
            title_row.addStretch()
            text_col.addLayout(title_row)

            desc_lbl = QLabel(desc.description or desc.id)
            desc_lbl.setObjectName("settingDesc")
            desc_lbl.setWordWrap(True)
            text_col.addWidget(desc_lbl)
            row_layout.addLayout(text_col, 1)

            btn_up = QPushButton("↑")
            btn_up.setObjectName("btnRefreshIcon")
            btn_up.setFixedSize(26, 26)
            btn_up.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_up.setEnabled(is_enabled and pos_idx > 0)
            btn_up.clicked.connect(lambda _chk=False, pid=desc.id: self._on_peeklet_moved(pid, -1))
            row_layout.addWidget(btn_up, 0, Qt.AlignmentFlag.AlignVCenter)

            btn_down = QPushButton("↓")
            btn_down.setObjectName("btnRefreshIcon")
            btn_down.setFixedSize(26, 26)
            btn_down.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_down.setEnabled(is_enabled and 0 <= pos_idx < enabled_count - 1)
            btn_down.clicked.connect(lambda _chk=False, pid=desc.id: self._on_peeklet_moved(pid, 1))
            row_layout.addWidget(btn_down, 0, Qt.AlignmentFlag.AlignVCenter)

            toggle = SlideSwitch()
            toggle.setChecked(is_enabled, animate=False)
            toggle.toggled.connect(
                lambda checked, pid=desc.id: self._on_peeklet_toggled(pid, checked)
            )
            row_layout.addWidget(toggle, 0, Qt.AlignmentFlag.AlignVCenter)

            self._peeklets_list_layout.addWidget(row_frame)

    @Slot()
    def _on_reload_peeklets(self) -> None:
        self._refresh_peeklets_list()
        self._call_daemon("ReloadConfig")

    @Slot()
    def _on_create_glimpse_template(self) -> None:
        DECLARATIVE_PLUGINS_DIR.mkdir(parents=True, exist_ok=True)
        target = DECLARATIVE_PLUGINS_DIR / "exemplo_glimpse.json"
        if not target.exists():
            tpl = (
                Path(__file__).resolve().parent.parent
                / "docs"
                / "examples"
                / "glimpse_template.json"
            )
            if tpl.is_file():
                shutil.copy2(tpl, target)
            else:
                target.write_text(
                    '{\n  "schema_version": 1,\n  "id": "custom.exemplo",\n'
                    '  "name": "Meu Glimpse",\n  "description": "Ação rápida",\n'
                    '  "left_click": { "argv": ["notify-send", "PEEK", "Olá!"] }\n}\n',
                    encoding="utf-8",
                )
        try:
            subprocess.Popen(
                ["xdg-open", str(DECLARATIVE_PLUGINS_DIR)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            pass
        self._on_reload_peeklets()

    def _on_peeklet_toggled(self, plugin_id: str, enabled: bool) -> None:
        if enabled:
            if plugin_id not in self._enabled_plugins:
                self._enabled_plugins.append(plugin_id)
        else:
            self._enabled_plugins = [p for p in self._enabled_plugins if p != plugin_id]
        self._config = save_config({"enabled_plugins": self._enabled_plugins})
        self._enabled_plugins = list(self._config["enabled_plugins"])
        self._refresh_peeklets_list()
        self._call_daemon("ReloadConfig")

    def _on_peeklet_moved(self, plugin_id: str, delta: int) -> None:
        if plugin_id not in self._enabled_plugins:
            return
        idx = self._enabled_plugins.index(plugin_id)
        target = idx + delta
        if target < 0 or target >= len(self._enabled_plugins):
            return
        self._enabled_plugins[idx], self._enabled_plugins[target] = (
            self._enabled_plugins[target],
            self._enabled_plugins[idx],
        )
        self._config = save_config({"enabled_plugins": self._enabled_plugins})
        self._enabled_plugins = list(self._config["enabled_plugins"])
        self._refresh_peeklets_list()
        self._call_daemon("ReloadConfig")

    @Slot(str)
    def _open_color_picker(self, color_type: str) -> None:
        if color_type == "primary":
            current_color = self._current_primary
            btn = self._btn_edit_primary
        else:
            current_color = self._current_bg
            btn = self._btn_edit_bg
            
        dialog = ColorPickerDialog(current_color, self)
        self._last_preview_slide_mono = 0.0
        
        from PySide6.QtWidgets import QApplication
        original_css = QApplication.instance().styleSheet() or self.styleSheet()
        if not original_css:
            original_css = self._global_stylesheet(self._current_primary, self._current_bg)
            
        dialog.live_preview_cb.toggled.connect(
            lambda checked: setattr(self, "_last_preview_slide_mono", 0.0) if not checked else None
        )
        dialog.color_previewed.connect(lambda hex_code: self._preview_theme(color_type, hex_code, dialog))
        dialog.preview_canceled.connect(lambda: self._cancel_theme_preview(original_css))
        dialog.color_applied.connect(lambda hex_code: self._apply_theme(color_type, hex_code, btn))
        
        dialog.exec()

    def _cancel_theme_preview(self, original_css: str) -> None:
        from PySide6.QtWidgets import QApplication
        QApplication.instance().setStyleSheet(original_css)
        self.setStyleSheet(self._global_stylesheet(self._current_primary, self._current_bg))
        self._call_daemon("ReloadConfig")

    def _preview_theme(self, color_type: str, hex_code: str, dialog: ColorPickerDialog) -> None:
        from PySide6.QtWidgets import QApplication
        primary = hex_code if color_type == "primary" else self._current_primary
        background = hex_code if color_type == "background" else self._current_bg
        
        parsed_css = self._global_stylesheet(primary, background)
        QApplication.instance().setStyleSheet(parsed_css)
        self.setStyleSheet(parsed_css)
        self._call_daemon("PreviewAppearance", background, primary, self._current_opacity)
        
        if dialog.live_preview_cb.isChecked():
            now = time.monotonic()
            if (now - self._last_preview_slide_mono) >= self._PREVIEW_SLIDE_COOLDOWN_SEC:
                self._last_preview_slide_mono = now
                self._call_daemon("SlideIn")

    def _apply_theme(self, color_type: str, hex_code: str, btn: QPushButton) -> None:
        if color_type == "primary":
            self._current_primary = hex_code
            self._config = save_config({"primary_color": hex_code})
        else:
            self._current_bg = hex_code
            self._config = save_config({"bg_color": hex_code})

        from PySide6.QtWidgets import QApplication
        css = self._global_stylesheet(self._current_primary, self._current_bg)
        QApplication.instance().setStyleSheet("")
        self.setStyleSheet(css)
        btn.setStyleSheet(self._get_color_btn_css(hex_code))
        self._call_daemon("ReloadConfig")

    @Slot(int)
    def _on_opacity_preview(self, value: int) -> None:
        self._current_opacity = value
        self._opacity_value_lbl.setText(f"{value}%")
        self._call_daemon(
            "PreviewAppearance",
            self._current_bg,
            self._current_primary,
            value,
        )

    @Slot(bool)
    def _on_visualizer_toggled(self, enabled: bool) -> None:
        self._visualizer_enabled = bool(enabled)
        self._config = save_config({"visualizer_enabled": self._visualizer_enabled})
        self._call_daemon("ReloadConfig")

    @Slot()
    def _on_opacity_committed(self) -> None:
        value = int(self._opacity_slider.value())
        self._current_opacity = value
        self._opacity_value_lbl.setText(f"{value}%")
        self._config = save_config({"bg_opacity": value})
        self._call_daemon("ReloadConfig")

    @Slot(int)
    def _on_trigger_edge_changed(self, _index: int) -> None:
        edge = self._edge_combo.currentData()
        if not isinstance(edge, str) or edge not in VALID_TRIGGER_EDGES:
            return
        self._current_edge = edge
        self._config = save_config({"trigger_edge": edge})
        self._deploy_and_reload_kwin_edge(VALID_TRIGGER_EDGES[edge])
        self._call_daemon("ReloadConfig")

    def _deploy_and_reload_kwin_edge(self, edge_id: int) -> None:
        """Atualiza o KWin Script instalado, grava TriggerEdge no kwinrc e recarrega o KWin."""
        repo_script = Path(__file__).resolve().parent.parent / "kwin-script" / "kslide-edge-trigger"
        install_dir = Path.home() / ".local" / "share" / "kwin" / "scripts" / "kslide-edge-trigger"
        try:
            (install_dir / "contents" / "code").mkdir(parents=True, exist_ok=True)
            (install_dir / "contents" / "config").mkdir(parents=True, exist_ok=True)
            for rel in ("metadata.json", "contents/code/main.js", "contents/config/main.xml"):
                src = repo_script / rel
                if src.exists():
                    shutil.copy2(src, install_dir / rel)
        except OSError as e:
            print(f"[PEEK:GUI] Aviso ao copiar KWin script: {e}")

        for cmd in (
            ["busctl", "--user", "call", "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", "unloadScript", "s", "kslide-edge-trigger"],
            ["kwriteconfig6", "--file", "kwinrc", "--group", "Script-kslide-edge-trigger", "--key", "TriggerEdge", str(edge_id)],
            ["kwriteconfig6", "--file", "kwinrc", "--group", "Plugins", "--key", "kslide-edge-triggerEnabled", "true"],
            ["busctl", "--user", "call", "org.kde.KWin", "/KWin", "org.kde.KWin", "reconfigure"],
        ):
            try:
                subprocess.run(cmd, capture_output=True, check=False, timeout=2)
            except (FileNotFoundError, subprocess.TimeoutExpired):
                continue

    def _query_service_active(self) -> bool:
        """Consulta o estado real do serviço no daemon via D-Bus."""
        try:
            iface = QDBusInterface(
                "org.peek.App",
                "/App",
                "org.peek.App",
                QDBusConnection.sessionBus(),
            )
            if iface.isValid():
                reply = iface.call("IsServiceActive")
                args = reply.arguments()
                if args:
                    return bool(args[0])
        except Exception:
            pass
        return True

    def _call_daemon(self, method: str, *args: object) -> None:
        """Envia comando D-Bus para o daemon sem travar se estiver offline."""
        try:
            iface = QDBusInterface(
                "org.peek.App",
                "/App",
                "org.peek.App",
                QDBusConnection.sessionBus(),
            )
            if iface.isValid():
                iface.call(method, *args)
        except Exception:
            pass
        
    def _build_footer(self) -> QHBoxLayout:
        layout = QHBoxLayout()
        layout.setSpacing(12)

        version = QLabel("PEEK v0.5 — KDE Plasma · Wayland")
        version.setObjectName("footerText")
        layout.addWidget(version)
        layout.addStretch()

        close_btn = QPushButton("Fechar")
        close_btn.setObjectName("btnClose")
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.close)
        layout.addWidget(close_btn)

        return layout

    # ── Autostart ─────────────────────────────────────────────────────────

    _AUTOSTART_DIR  = Path.home() / ".config" / "autostart"
    _AUTOSTART_FILE = _AUTOSTART_DIR / "peek-autostart.desktop"

    @staticmethod
    def _is_autostart_enabled() -> bool:
        """Verifica se o arquivo XDG Autostart existe."""
        return ControlCenter._AUTOSTART_FILE.exists()

    @Slot(bool)
    def _on_autostart_toggled(self, enabled: bool) -> None:
        """Cria ou remove o arquivo XDG Autostart."""
        if enabled:
            self._AUTOSTART_DIR.mkdir(parents=True, exist_ok=True)
            # Descobre o caminho absoluto do main.py dinamicamente.
            main_py = Path(os.path.abspath(__file__)).parent.parent / "main.py"
            self._AUTOSTART_FILE.write_text(
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Peek Daemon\n"
                f"Exec=python3 {main_py} --daemon\n"
                "NoDisplay=true\n"
                "X-KDE-autostart-phase=2\n",
                encoding="utf-8",
            )
        else:
            self._AUTOSTART_FILE.unlink(missing_ok=True)

    # ── Atalho / Shortcut ─────────────────────────────────────────────────

    _DESKTOP_APPS_DIR = Path.home() / ".local" / "share" / "applications"
    _DESKTOP_FILE     = _DESKTOP_APPS_DIR / "peek.desktop"

    @Slot()
    def _on_configure_shortcut(self) -> None:
        """Gera o arquivo .desktop com Desktop Action nativa e abre o KDE Shortcut Manager.

        O KDE reconhece nativamente a seção [Desktop Action ToggleSidebar] e
        permite que o usuário associe qualquer tecla a ela sem criar "Comandos
        Personalizados" — é a integração idiomática do FreeDesktop para atalhos.
        """
        self._write_desktop_file()

        # Atualiza o cache de .desktop do KDE para que a ação apareça imediatamente
        for kbuildsycoca in ("kbuildsycoca6", "kbuildsycoca5"):
            try:
                subprocess.Popen([kbuildsycoca, "--noincremental"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                break
            except FileNotFoundError:
                continue

        # Abre o painel de atalhos do KDE
        for cmd in (["kcmshell6", "keys"], ["systemsettings", "kcm_keys"]):
            try:
                subprocess.Popen(cmd)
                break
            except FileNotFoundError:
                continue

        # Instrução clara para o usuário (2s)
        self._shortcut_btn.setText("Busque por PEEK na aba Aplicativos!")
        self._shortcut_btn.setEnabled(False)
        from PySide6.QtCore import QTimer
        QTimer.singleShot(3000, self._restore_shortcut_btn)

    def _write_desktop_file(self) -> None:
        """Cria/sobrescreve ~/.local/share/applications/peek.desktop com Desktop Actions."""
        self._DESKTOP_APPS_DIR.mkdir(parents=True, exist_ok=True)
        main_py = Path(os.path.abspath(__file__)).parent.parent / "main.py"
        self._DESKTOP_FILE.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=PEEK Control Center\n"
            f"Exec=python3 {main_py}\n"
            "Icon=peeksidebar\n"
            "StartupNotify=false\n"
            "X-KDE-StartupNotify=false\n"
            "StartupWMClass=peek-gui\n"
            "Categories=Utility;\n"
            "Actions=ToggleSidebar;\n"
            "\n"
            "[Desktop Action ToggleSidebar]\n"
            "Name=Abrir ou Fechar PEEK (Sidebar)\n"
            "Exec=qdbus org.peek.App /App Toggle\n",
            encoding="utf-8",
        )

    @Slot()
    def _restore_shortcut_btn(self) -> None:
        self._shortcut_btn.setText("⌨ Configurar no KDE")
        self._shortcut_btn.setEnabled(True)

    # ── Helpers ──────────────────────────────────────────────────────────

    def _make_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("card")
        card.setFrameShape(QFrame.Shape.NoFrame)
        return card

    @staticmethod
    def _read_log_tail(path: Path, max_bytes: int = 16384, max_lines: int = 50) -> list[str]:
        """Lê apenas os últimos bytes do arquivo de log para evitar reler arquivos grandes."""
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start)
            chunk = fh.read().decode("utf-8", errors="replace")
        lines = chunk.splitlines()
        if start > 0 and len(lines) > 1:
            lines = lines[1:]
        return lines[-max_lines:]

    @Slot()
    def _on_auto_refresh_logs(self) -> None:
        """Só relê peek.log periodicamente enquanto o painel de log estiver aberto."""
        if not self._log_view.isVisible():
            self._auto_refresh_timer.stop()
            return
        self._load_logs()

    @Slot()
    def _load_logs(self) -> None:
        """Lê as últimas 50 linhas do peek.log, exibe no log_view e atualiza o LED."""
        path = Path(LOG_PATH)
        if not path.exists():
            self._log_view.setPlainText(
                f"[PEEK] Arquivo de log não encontrado em:\n{path}\n\n"
                "Execute o PEEK ao menos uma vez para gerar o log."
            )
            self._set_led("ok")
            return

        try:
            last_lines = self._read_log_tail(path)
            last_50 = "\n".join(last_lines)
            self._log_view.setPlainText(last_50)
            # Rola para o final
            self._log_view.verticalScrollBar().setValue(
                self._log_view.verticalScrollBar().maximum()
            )
            # Atualiza a cor do LED baseada no conteúdo
            combined = last_50.lower()
            if "traceback" in combined or "error" in combined or "exception" in combined:
                self._set_led("error")
            elif "warning" in combined or "warn" in combined or "aviso" in combined:
                self._set_led("warn")
            else:
                self._set_led("ok")
        except OSError as e:
            self._log_view.setPlainText(f"[Erro ao ler log]: {e}")
            self._set_led("error")

    def _set_led(self, state: str) -> None:
        """Atualiza o LED de saúde (ok / warn / error)."""
        names = {"ok": "ledOk", "warn": "ledWarn", "error": "ledError"}
        self._health_led.setObjectName(names.get(state, "ledOk"))
        self._health_led.style().unpolish(self._health_led)
        self._health_led.style().polish(self._health_led)

    @Slot()
    def _toggle_log_view(self) -> None:
        """Expande/recolhe o painel de log e ajusta o polling conforme visibilidade."""
        show = not self._log_view.isVisible()
        self._log_view.setVisible(show)
        self._toggle_log_btn.setText("Ocultar Log" if show else "Mostrar Log")
        if show:
            self._load_logs()
            if self.isVisible():
                self._auto_refresh_timer.start()
        else:
            self._auto_refresh_timer.stop()
        # SetFixedSize no layout garante que a janela encolhe/expande automaticamente.

    @Slot(bool)
    def _on_service_toggled(self, active: bool) -> None:
        """Atualiza o LED de status e envia ordem D-Bus para o Daemon."""
        self._service_active = active
        if active:
            self._status_badge.setObjectName("ledStatusActive")
        else:
            self._status_badge.setObjectName("ledStatusPaused")
        # Força repintura do QSS (mudou objectName)
        self._status_badge.style().unpolish(self._status_badge)
        self._status_badge.style().polish(self._status_badge)
        
        # Envia ordem ao processo Daemon isolado (que roda o Controller)
        val = "true" if active else "false"
        try:
            subprocess.run(
                ["qdbus", "org.peek.App", "/App", "org.peek.App.SetServiceActive", val],
                capture_output=True,
                check=False,
                timeout=2,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

    # ── Stylesheet ────────────────────────────────────────────────────────

    def _get_color_btn_css(self, current_color: str) -> str:
        return f"""
            QPushButton {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                                            stop: 0 {current_color},
                                            stop: 0.25 {current_color},
                                            stop: 0.251 {_BG_OVERLAY},
                                            stop: 1 {_BG_OVERLAY});
                color: {_TEXT_MAIN};
                border: none;
                border-radius: {_RADIUS_SM};
                padding: 6px 12px;
                padding-left: 20px;
                text-align: center;
                font-size: 11px;
                font-weight: bold;
            }}
            QPushButton:hover {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                                            stop: 0 {current_color},
                                            stop: 0.25 {current_color},
                                            stop: 0.251 #45475a,
                                            stop: 1 #45475a);
            }}
            QPushButton:pressed {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                                            stop: 0 {current_color},
                                            stop: 0.25 {current_color},
                                            stop: 0.251 #2a2a3c,
                                            stop: 1 #2a2a3c);
            }}
        """

    @staticmethod
    def _global_stylesheet(primary_color: str = _ACCENT_MAUVE, bg_color: str = _BG_BASE) -> str:
        return f"""
            ControlCenter {{
                background-color: {bg_color};
            }}

            /* ── Scroll Area ── */
            #mainScroll {{
                background-color: transparent;
                border: none;
            }}
            QScrollArea > QWidget > QWidget {{
                background-color: transparent;
            }}
            QScrollBar:vertical {{
                background: transparent;
                width: 10px;
                margin: 0px;
            }}
            QScrollBar::handle:vertical {{
                background: {_BG_OVERLAY};
                min-height: 20px;
                border-radius: 5px;
            }}
            QScrollBar::handle:vertical:hover {{
                background: #45475a;
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0px;
            }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
                background: none;
            }}

            /* ── Header ── */
            #headerIcon {{
                color: {primary_color};
                font-size: 28px;
            }}
            #headerTitle {{
                color: {_TEXT_MAIN};
                font-size: 22px;
                font-weight: bold;
                font-family: 'Inter', 'Segoe UI', sans-serif;
            }}
            #headerSubtitle {{
                color: {_TEXT_SUB};
                font-size: 12px;
            }}

            /* ── LED de Status (cabeçalho) ── */
            #ledStatusActive {{
                background-color: {_ACCENT_GREEN};
                border-radius: 8px;
            }}
            #ledStatusPaused {{
                background-color: {_ACCENT_RED};
                border-radius: 8px;
            }}

            /* ── Badges ── */
            #badgeSoon {{
                color: {_TEXT_MUTED};
                font-size: 11px;
                padding: 3px 8px;
                border-radius: {_RADIUS_SM};
                background-color: {_BG_OVERLAY};
            }}

            /* ── Cards ── */
            #card {{
                background-color: {_BG_SURFACE};
                border-radius: {_RADIUS};
                padding: 16px;
            }}
            #peekletRow {{
                background-color: {_BG_MANTLE};
                border: 1px solid {_BG_OVERLAY};
                border-radius: {_RADIUS_SM};
            }}

            /* ── Seções ── */
            #sectionLabel {{
                color: {primary_color};
                font-size: 10px;
                font-weight: bold;
                letter-spacing: 1.5px;
            }}
            #settingName {{
                color: {_TEXT_MAIN};
                font-size: 14px;
                font-weight: bold;
            }}
            #settingDesc {{
                color: {_TEXT_SUB};
                font-size: 12px;
            }}
            #infoText {{
                color: {_TEXT_MUTED};
                font-size: 11px;
                font-family: 'JetBrains Mono', 'Monospace';
            }}

            /* ── Toggle Slide Switch ── */
            #toggleSwitch {{
                width: 44px;
                height: 24px;
                padding: 0px;
            }}
            #toggleSwitch::indicator {{
                width: 44px;
                height: 24px;
                border-radius: 12px;
                border: none;
                background-color: {_BG_OVERLAY};
                image: none;
            }}
            #toggleSwitch::indicator:unchecked {{
                background-color: {_BG_OVERLAY};
            }}
            #toggleSwitch::indicator:checked {{
                background-color: {primary_color};
            }}

            /* ── LED de Saúde ── */
            #ledOk {{
                background-color: {_ACCENT_GREEN};
                border-radius: 6px;
            }}
            #ledWarn {{
                background-color: #f9e2af;
                border-radius: 6px;
            }}
            #ledError {{
                background-color: {_ACCENT_RED};
                border-radius: 6px;
            }}

            /* ── Separador ── */
            #separator {{
                color: {_BG_OVERLAY};
                margin: 0px;
            }}

            /* ── Log view ── */
            #logView {{
                background-color: {_BG_MANTLE};
                color: {_ACCENT_BLUE};
                border: 1px solid {_BG_OVERLAY};
                border-radius: {_RADIUS_SM};
                padding: 8px;
                font-size: 10px;
            }}

            /* ── Botões ── */
            #btnRefresh {{
                background-color: {_BG_OVERLAY};
                color: {_TEXT_MAIN};
                border: none;
                border-radius: {_RADIUS_SM};
                padding: 5px 12px;
                font-size: 12px;
            }}
            #btnRefresh:hover {{
                background-color: #45475a;
            }}
            #btnRefresh:pressed {{
                background-color: #2a2a3c;
                padding-top: 6px;
                padding-bottom: 4px;
            }}
            #btnRefreshIcon {{
                background-color: {_BG_OVERLAY};
                color: {_TEXT_MAIN};
                border: none;
                border-radius: {_RADIUS_SM};
                font-size: 16px;
                font-weight: bold;
                padding: 0;
            }}
            #btnRefreshIcon:hover {{
                background-color: #45475a;
            }}
            #btnRefreshIcon:pressed {{
                background-color: #2a2a3c;
            }}
            #btnClose {{
                background-color: {_BG_OVERLAY};
                color: {_TEXT_MAIN};
                border: none;
                border-radius: {_RADIUS_SM};
                padding: 7px 20px;
                font-size: 13px;
            }}
            #btnClose:hover {{
                background-color: #45475a;
            }}
            #btnClose:pressed {{
                background-color: #2a2a3c;
                padding-top: 8px;
                padding-bottom: 6px;
            }}
            #btnShortcut {{
                background-color: rgba(203, 166, 247, 0.15);
                color: {primary_color};
                border: 1px solid rgba(203, 166, 247, 0.35);
                border-radius: {_RADIUS_SM};
                padding: 6px 14px;
                font-size: 12px;
                font-weight: bold;
            }}
            #btnShortcut:hover {{
                background-color: rgba(203, 166, 247, 0.28);
            }}
            #btnShortcut:pressed {{
                background-color: rgba(203, 166, 247, 0.12);
                padding-top: 7px;
                padding-bottom: 5px;
            }}
            #btnShortcut:disabled {{
                background-color: rgba(166, 227, 161, 0.15);
                color: {_ACCENT_GREEN};
                border-color: rgba(166, 227, 161, 0.35);
            }}

            /* ── Combo & Slider de Opacidade ── */
            #edgeCombo {{
                background-color: {_BG_OVERLAY};
                color: {_TEXT_MAIN};
                border: 1px solid #45475a;
                border-radius: {_RADIUS_SM};
                padding: 6px 12px;
                font-size: 12px;
                min-width: 175px;
            }}
            #edgeCombo:hover {{
                background-color: #45475a;
            }}
            #edgeCombo::drop-down {{
                border: none;
                width: 22px;
            }}
            #edgeCombo QAbstractItemView {{
                background-color: {_BG_SURFACE};
                color: {_TEXT_MAIN};
                border: 1px solid {_BG_OVERLAY};
                selection-background-color: {_BG_OVERLAY};
                selection-color: {primary_color};
            }}
            #opacitySlider::groove:horizontal {{
                background: {_BG_OVERLAY};
                height: 6px;
                border-radius: 3px;
            }}
            #opacitySlider::sub-page:horizontal {{
                background: {primary_color};
                border-radius: 3px;
            }}
            #opacitySlider::handle:horizontal {{
                background: {_TEXT_MAIN};
                width: 14px;
                height: 14px;
                margin: -4px 0;
                border-radius: 7px;
            }}
            #opacityValue {{
                color: {_TEXT_SUB};
                font-size: 12px;
                font-weight: bold;
            }}

            /* ── Footer ── */
            #footerText {{
                color: {_TEXT_MUTED};
                font-size: 11px;
            }}
        """
