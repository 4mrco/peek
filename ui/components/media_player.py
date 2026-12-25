"""Widget de controle de mídia para a sidebar.

Exibe capa do álbum, título e artista da faixa atual, e botões de controle
(previous, play/pause, next). Emite sinais puros de UI —
a lógica de backend fica no Controller.

Árvore de layout:
    VBox Principal
    ├── Label "REPRODUZINDO"
    ├── HBox de Conteúdo
    │   ├── Capa do Álbum (QLabel 80×80, cantos arredondados)
    │   └── VBox de Detalhes
    │       ├── Título da Música
    │       ├── Artista
    │       └── HBox de Controles [⏮] [▶⏸] [⏭]
    └── (fim — sem stretch, card abraça o conteúdo)
"""

from __future__ import annotations
from ui.components.clickable_icon import ClickableLabel
import time

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QColor, QContextMenuEvent, QPainter, QPainterPath, QPixmap, QPaintEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QSlider,
    QStyle,
    QStyleOptionSlider,
    QWidget
)
from PySide6.QtCore import QEasingCurve, QPoint, QPropertyAnimation, Property, QTimer
from PySide6.QtGui import QEnterEvent, QMouseEvent

# Tamanho da capa do álbum em pixels
ART_SIZE: int = 80

# Constantes para a barra de progresso (Thin)
THIN_HEIGHT: int = 4
EXPANDED_HEIGHT: int = 14


def _round_pixmap(pixmap: QPixmap, radius: int = 12) -> QPixmap:
    """Aplica cantos arredondados a um QPixmap.

    Cria um novo pixmap com fundo transparente e desenha o original
    recortado por um QPainterPath com cantos arredondados.
    """
    size = pixmap.size()
    rounded = QPixmap(size)
    rounded.fill(Qt.GlobalColor.transparent)

    painter = QPainter(rounded)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    path = QPainterPath()
    path.addRoundedRect(0, 0, size.width(), size.height(), radius, radius)
    painter.setClipPath(path)
    painter.drawPixmap(0, 0, pixmap)
    painter.end()

    return rounded


class MediaPlayerWidget(QFrame):
    """Widget de controle de mídia.

    Sinais emitidos (para o Controller conectar ao serviço):
        play_pause_clicked()
        next_clicked()
        previous_clicked()

    Slots públicos (chamados pelo Controller com dados do serviço):
        update_track(title, artist)
        update_playback_state(is_playing)
        update_navigation_caps(can_go_prev, can_go_next)
        update_art(pixmap)
        clear_art()
    """

    MEDIA_WIDTH: int = 300
    DETAILS_WIDTH: int = 192

    play_pause_clicked = Signal()
    next_clicked = Signal()
    previous_clicked = Signal()
    seek_requested = Signal(int) # Emite a posição solicitada
    player_menu_requested = Signal(QPoint)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._is_playing: bool = False
        self._overlay_visible: bool = False
        self._current_pos_s: int = 0
        self._pos_anchor_s: int = 0
        self._pos_anchor_mono: float | None = None
        self._duration_s: int = 0
        self._last_seek_time: float = 0.0  # Marcação temporal do último seek do usuário
        self._accent_color: str = "#cba6f7"
        self._full_player_name: str = ""
        self._full_artist: str = "—"
        self._visualizer_enabled: bool = False
        self._visualizer_status: str = "inactive"

        self._local_pos_timer = QTimer(self)
        self._local_pos_timer.setInterval(1000)
        self._local_pos_timer.timeout.connect(self._on_local_tick)

        self._setup_ui()
        self._connect_buttons()

    def _setup_ui(self) -> None:
        self.setObjectName("MediaPlayerWidget")
        self.setStyleSheet(self._stylesheet(self._accent_color))

        # Largura fixa para evitar esticamento horizontal com nomes/metadados longos
        self.setFixedWidth(self.MEDIA_WIDTH)
        self.setSizePolicy(
            QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Fixed,
        )

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(10, 0, 10, 12)  # Top=0 para alinhar com os sliders de volume
        main_layout.setSpacing(10)

        # ── Header de Seção ──────────────────────────────────────────
        header_row = QHBoxLayout()
        header_row.setSpacing(0)
        
        self._section_prefix = QLabel("REPRODUZINDO NO ")
        self._section_prefix.setObjectName("sectionPrefixLabel")
        self._section_prefix.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        
        # O ClickableLabel aceita formatação rich text
        self._section_player = ClickableLabel("MÍDIA ›")
        self._section_player.setObjectName("sectionPlayerLabel")
        self._section_player.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self._section_player.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self._section_player.leftClicked.connect(self._on_header_player_clicked)
        
        header_row.addWidget(self._section_prefix)
        header_row.addWidget(self._section_player)
        header_row.addStretch(1)
        
        main_layout.addLayout(header_row)

        # ── HBox de conteúdo: capa + detalhes ────────────────────────
        content_row = QHBoxLayout()
        content_row.setSpacing(8)  # Reduzido de 12→8 para ganhar 4px

        # Capa do álbum (esquerda)
        self._art_label = QLabel()
        self._art_label.setObjectName("albumArt")
        self._art_label.setFixedSize(ART_SIZE, ART_SIZE)
        self._art_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._art_label.setScaledContents(False)
        self._set_placeholder_art()
        content_row.addWidget(self._art_label, 0, Qt.AlignmentFlag.AlignTop)

        # VBox de detalhes (direita): título, artista, controles
        details_col = QVBoxLayout()
        details_col.setSpacing(4)
        details_col.setContentsMargins(0, 0, 0, 0)

        self._title_label = MarqueeLabel("Nenhum player detectado")
        self._title_label.setObjectName("trackTitle")
        self._title_label.setFixedSize(self.DETAILS_WIDTH, 20)
        details_col.addWidget(self._title_label)

        self._artist_label = QLabel("—")
        self._artist_label.setObjectName("trackArtist")
        self._artist_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self._artist_label.setWordWrap(False)
        self._artist_label.setFixedWidth(self.DETAILS_WIDTH)
        self._artist_label.setContentsMargins(0, 0, 0, 4)
        details_col.addWidget(self._artist_label)

        # ── Seek Bar ─────────────────────────────────────────────────
        self._seek_slider = _SeekSlider()
        self._seek_slider.setMaximumWidth(self.DETAILS_WIDTH)
        # sliderMoved: resposta visual imediata durante o drag (atualiza timer)
        self._seek_slider.sliderMoved.connect(self._on_slider_moved)
        # sliderReleased: único ponto de dispar o seek real (drag + clique)
        self._seek_slider.sliderReleased.connect(self._on_slider_released)
        self._seek_slider.groove_height_changed.connect(self._on_seek_groove_changed)
        details_col.addWidget(self._seek_slider)

        details_col.addSpacing(8)

        # ── Container Shield dos botões ──────────────────────────────────
        # Orçamento real (após ajuste de margens, Task #16.4):
        #   360px (sidebar) - 20px (card L+R) - 14px (mixer) - 12px (spacing)
        #   - 20px (media L+R) - 80px (art) - 8px (art→details spacing) = 206px
        #
        # Geometria escolhida:
        #   Prev(44) + gap(8) + Play(64) + gap(8) + Next(44) = 168px
        #   Folga para stretchs: 206 - 168 = 38px → 19px por lado ✓
        BTN_H: int = 28
        BTN_SIDE_W: int = 44
        BTN_PLAY_W: int = 64

        self.ctrl_container = QWidget()
        self.ctrl_container.setFixedSize(self.DETAILS_WIDTH, BTN_H + 4)
        self.ctrl_container.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )

        btn_layout = QHBoxLayout(self.ctrl_container)
        btn_layout.setSpacing(8)
        btn_layout.setContentsMargins(0, 0, 0, 0)

        self._btn_prev = QPushButton("⏮")
        self._btn_prev.setObjectName("btnPrev")
        self._btn_prev.setFixedSize(BTN_SIDE_W, BTN_H)

        self._btn_play = QPushButton("▶")
        self._btn_play.setObjectName("btnPlay")
        self._btn_play.setFixedSize(BTN_PLAY_W, BTN_H)

        self._btn_next = QPushButton("⏭")
        self._btn_next.setObjectName("btnNext")
        self._btn_next.setFixedSize(BTN_SIDE_W, BTN_H)

        btn_layout.addStretch(1)
        btn_layout.addWidget(self._btn_prev, 0, Qt.AlignmentFlag.AlignVCenter)
        btn_layout.addWidget(self._btn_play, 0, Qt.AlignmentFlag.AlignVCenter)
        btn_layout.addWidget(self._btn_next, 0, Qt.AlignmentFlag.AlignVCenter)
        btn_layout.addStretch(1)

        details_col.addWidget(self.ctrl_container)

        content_row.addLayout(details_col)
        main_layout.addLayout(content_row)

        # Visualizador opcional ancorado acima da seek bar (zero impacto na geometria)
        self._spectrum_bars = _SpectrumBars(self)
        self._spectrum_bars.set_accent_color(self._accent_color)
        self._spectrum_bars.setVisible(False)

        self.update_player_name("")

    def _connect_buttons(self) -> None:
        """Conecta cliques dos botões aos sinais internos da UI."""
        self._btn_prev.clicked.connect(self.previous_clicked)
        self._btn_play.clicked.connect(self.play_pause_clicked)
        self._btn_next.clicked.connect(self.next_clicked)

    def _format_time(self, seconds: int) -> str:
        seconds = max(0, seconds)
        h = seconds // 3600
        m = (seconds % 3600) // 60
        s = seconds % 60
        if h > 0:
            return f"{h}:{m:02d}:{s:02d}"
        return f"{m}:{s:02d}"

    # ── Helpers internos ─────────────────────────────────────────────

    def _set_placeholder_art(self) -> None:
        """Exibe um placeholder com ícone de nota musical."""
        self._art_label.setPixmap(QPixmap())
        self._art_label.setText("🎵")
        self._art_label.setStyleSheet(
            """
            #albumArt {
                background-color: #313244;
                border-radius: 12px;
                font-size: 32px;
                color: #585b70;
            }
            """
        )

    # ── Slots públicos (chamados pelo Controller) ────────────────────

    @Slot(str, str)
    def update_track(self, title: str, artist: str) -> None:
        """Atualiza título e artista exibidos sem esticar horizontalmente."""
        if not title:
            self._title_label.setText("Nenhum player detectado")
            self._full_artist = "—"
            self._artist_label.setText("—")
            self._artist_label.setToolTip("")
            self._current_pos_s = 0
            self._pos_anchor_s = 0
            self._pos_anchor_mono = None
            self._local_pos_timer.stop()
            return

        self._title_label.setText(title)
        artist_text = artist or "Artista desconhecido"
        self._full_artist = artist_text
        elided = self._artist_label.fontMetrics().elidedText(
            artist_text,
            Qt.TextElideMode.ElideRight,
            self.DETAILS_WIDTH,
        )
        self._artist_label.setText(elided)
        self._artist_label.setToolTip(artist_text if elided != artist_text else "")

    def _elide_player_name(self, name: str) -> None:
        self._full_player_name = name.strip()
        header_budget = self.MEDIA_WIDTH - 20
        prefix_fm = self._section_prefix.fontMetrics()
        prefix_text = self._section_prefix.text()
        prefix_w = max(
            self._section_prefix.sizeHint().width(),
            prefix_fm.horizontalAdvance(prefix_text) + len(prefix_text),
        )
        fm = self._section_player.fontMetrics()
        chevron = " ›"
        chevron_w = fm.horizontalAdvance(chevron) + 4
        avail_w = max(40, header_budget - prefix_w - 4)
        self._section_player.setMaximumWidth(avail_w)

        if not self._full_player_name:
            self._section_player.setText("MÍDIA ›")
            self._section_player.setToolTip("")
            return

        upper_name = self._full_player_name.upper()
        elided = fm.elidedText(
            upper_name,
            Qt.TextElideMode.ElideRight,
            max(20, avail_w - chevron_w),
        )
        self._section_player.setText(f"{elided}{chevron}")
        self._update_player_tooltip()

    @Slot(str)
    def update_player_name(self, name: str) -> None:
        """Atualiza o nome do player exibido na seção superior com elisão."""
        self._elide_player_name(name)

    @Slot(bool)
    def update_playback_state(self, is_playing: bool) -> None:
        """Atualiza ícone do botão play/pause e gerencia timer de extrapolação."""
        self._is_playing = is_playing
        self._btn_play.setText("⏸" if is_playing else "▶")

        if is_playing:
            self._pos_anchor_s = self._current_pos_s
            self._pos_anchor_mono = time.monotonic()
            if self._overlay_visible:
                self._local_pos_timer.start()
        else:
            self._pos_anchor_mono = None
            self._local_pos_timer.stop()

    def set_overlay_visible(self, visible: bool) -> None:
        """Sincroniza timers de mídia (marquee e posição local) com a visibilidade do overlay."""
        self._title_label.set_active(visible)
        if visible == self._overlay_visible:
            return
        self._overlay_visible = visible
        if visible:
            self._reposition_spectrum_bars()
            if self._is_playing and self._pos_anchor_mono is not None:
                elapsed = max(0, int(time.monotonic() - self._pos_anchor_mono))
                self._set_current_pos_internal(self._pos_anchor_s + elapsed)
            if self._is_playing and not self._local_pos_timer.isActive():
                self._local_pos_timer.start()
        else:
            self._local_pos_timer.stop()
            self._pos_anchor_s = self._current_pos_s
            self._pos_anchor_mono = time.monotonic() if self._is_playing else None
            self._spectrum_bars.clear()

    def _reposition_spectrum_bars(self) -> None:
        if not hasattr(self, "_spectrum_bars"):
            return
        pos = self._seek_slider.mapTo(self, QPoint(0, 0))
        groove_h = self._seek_slider.get_groove_height()
        groove_top = pos.y() + (self._seek_slider.height() - groove_h) // 2
        bottom_y = groove_top + 1  # Encostado na borda superior da seek bar (sem gap de 1px)
        bar_h = 14
        top_y = max(0, bottom_y - bar_h)
        self._spectrum_bars.setGeometry(
            pos.x(), top_y, self._seek_slider.width(), max(1, bottom_y - top_y)
        )

    @Slot(int)
    def _on_seek_groove_changed(self, _height: int) -> None:
        self._reposition_spectrum_bars()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._reposition_spectrum_bars()

    def set_visualizer_enabled(self, enabled: bool) -> None:
        self._visualizer_enabled = bool(enabled)
        if not self._visualizer_enabled:
            self._visualizer_status = "inactive"
            self._spectrum_bars.clear()
            self._spectrum_bars.setVisible(False)
            self._update_player_tooltip()

    @Slot(list)
    def update_spectrum(self, levels: list) -> None:
        if not self._visualizer_enabled or not self._overlay_visible:
            self._spectrum_bars.clear()
            self._spectrum_bars.setVisible(False)
            return
        self._reposition_spectrum_bars()
        self._spectrum_bars.set_levels(levels)

    @Slot(str)
    def update_visualizer_status(self, status: str) -> None:
        self._visualizer_status = status
        if status != "active":
            self._spectrum_bars.clear()
        self._update_player_tooltip()

    def _update_player_tooltip(self) -> None:
        base = self._full_player_name
        if self._visualizer_enabled and self._visualizer_status == "unavailable":
            note = "Visualizador: stream do player indisponível (sem fallback global)"
            self._section_player.setToolTip(f"{base}\n{note}" if base else note)
        else:
            self._section_player.setToolTip(base)

    @Slot(QPixmap)
    def update_art(self, pixmap: QPixmap) -> None:
        """Exibe a capa do álbum recebida como QPixmap."""
        if pixmap.isNull():
            self._set_placeholder_art()
            return

        # Escala mantendo aspect ratio e aplica cantos arredondados
        scaled = pixmap.scaled(
            ART_SIZE,
            ART_SIZE,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )

        # Crop central caso não seja quadrado
        if scaled.width() != ART_SIZE or scaled.height() != ART_SIZE:
            x = (scaled.width() - ART_SIZE) // 2
            y = (scaled.height() - ART_SIZE) // 2
            scaled = scaled.copy(x, y, ART_SIZE, ART_SIZE)

        rounded = _round_pixmap(scaled, radius=12)

        # Remove o texto do placeholder e aplica a imagem
        self._art_label.setText("")
        self._art_label.setStyleSheet(
            """
            #albumArt {
                background-color: transparent;
                border-radius: 12px;
            }
            """
        )
        self._art_label.setPixmap(rounded)

    @Slot()
    def clear_art(self) -> None:
        """Limpa a capa do álbum, voltando ao placeholder."""
        self._set_placeholder_art()

    @Slot(bool, bool)
    def update_navigation_caps(self, can_go_prev: bool, can_go_next: bool) -> None:
        """Desabilita e esmaece ⏮/⏭ quando o player MPRIS não suporta pular faixa."""
        prev_ok = bool(can_go_prev)
        next_ok = bool(can_go_next)
        self._btn_prev.setEnabled(prev_ok)
        self._btn_prev.setToolTip(
            "" if prev_ok else "Player atual não permite voltar a faixa"
        )
        self._btn_next.setEnabled(next_ok)
        self._btn_next.setToolTip(
            "" if next_ok else "Player atual não permite avançar a faixa"
        )

    @Slot(int)
    def _on_slider_moved(self, val: int) -> None:
        """Durante o drag: atualiza apenas o display de tempo — sem enviar D-Bus."""
        self._seek_slider.set_time_current(self._format_time(val))

    @Slot()
    def _on_slider_released(self) -> None:
        """Ao soltar: dispara o seek real e arma a trava anti-snapback."""
        val = self._seek_slider.value()
        self._current_pos_s = val           # Atualiza o estado interno p/ o timer local não fazer snapback
        self._pos_anchor_s = val
        self._pos_anchor_mono = time.monotonic() if self._is_playing else None
        self._last_seek_time = time.time()  # Arma a trava
        self.seek_requested.emit(val)

    @Slot("qlonglong")
    def update_position(self, pos_us: int) -> None:
        """Sincroniza a posição (vindo do backend MPRIS).
        
        A trava anti-snapback ignora o polling/sync por 1.5s após o usuário soltar a barra,
        dando tempo ao player de aplicar o seek sem que o sync sobrescreva a UI retroativamente.
        """
        if time.time() - self._last_seek_time < 1.5:
            return
            
        sec = max(0, pos_us // 1_000_000)
        self._pos_anchor_s = sec
        self._pos_anchor_mono = time.monotonic() if self._is_playing else None
        self._set_current_pos_internal(sec)

    def _on_local_tick(self) -> None:
        """Extrapolação local de tempo sem onerar o D-Bus."""
        if time.time() - self._last_seek_time < 1.5:
            return
            
        self._set_current_pos_internal(self._current_pos_s + 1)

    def _set_current_pos_internal(self, sec: int) -> None:
        """Centraliza a atualização visual da barra (usada no sync e no tick local)."""
        if sec > self._duration_s and self._duration_s > 0:
            sec = self._duration_s
            
        self._current_pos_s = sec
        self._seek_slider.set_time_current(self._format_time(sec))
        
        if not self._seek_slider.isSliderDown():
            self._seek_slider.blockSignals(True)
            self._seek_slider.setValue(sec)
            self._seek_slider.blockSignals(False)
            
    @Slot("qlonglong")
    def update_duration(self, length_us: int) -> None:
        """Atualiza o tamanho máximo da seek bar."""
        sec = max(0, length_us // 1_000_000)
        self._duration_s = sec
        self._seek_slider.set_time_total(self._format_time(sec))
        self._seek_slider.setRange(0, sec)

    def _on_header_player_clicked(self) -> None:
        pos = self._section_player.mapToGlobal(QPoint(0, self._section_player.height() + 4))
        self.player_menu_requested.emit(pos)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:  # noqa: N802
        self.player_menu_requested.emit(event.globalPos())
        event.accept()

    def apply_accent_color(self, primary_color: str) -> None:
        """Atualiza a cor de destaque do botão Play e da barra de progresso."""
        self._accent_color = primary_color
        self.setStyleSheet(self._stylesheet(primary_color))
        self._seek_slider.set_accent_color(primary_color)
        self._spectrum_bars.set_accent_color(primary_color)

    # ── Estilo ───────────────────────────────────────────────────────

    @staticmethod
    def _stylesheet(accent_color: str = "#cba6f7") -> str:
        c = QColor(accent_color)
        hover_color = c.lighter(112).name() if c.isValid() else "#b4befe"
        pressed_color = c.darker(115).name() if c.isValid() else "#89b4fa"
        return f"""
            #MediaPlayerWidget {{
                background: transparent;
            }}

            #sectionPrefixLabel, #sectionPlayerLabel {{
                color: #a6adc8;
                font-size: 11px;
                font-weight: bold;
                letter-spacing: 1px;
            }}

            #trackTitle {{
                color: #cdd6f4;
                font-size: 14px;
                font-weight: bold;
            }}

            #trackArtist {{
                color: #a6adc8;
                font-size: 12px;
            }}

            #albumArt {{
                background-color: #313244;
                border-radius: 12px;
            }}

            QPushButton {{
                background-color: #313244;
                color: #cdd6f4;
                border: none;
                outline: none;
                border-radius: 14px;   /* BTN_H/2 = 28/2 = 14 — pílula perfeita */
                font-size: 14px;
                text-align: center;
                margin: 0px;
                padding: 0px;
                /* Sem min/max-width — setFixedSize() em Python é a fonte de verdade */
            }}

            QPushButton:hover {{
                background-color: #45475a;
            }}

            QPushButton:pressed {{
                background-color: #585b70;
            }}

            #btnPrev:disabled, #btnNext:disabled {{
                background-color: rgba(49, 50, 68, 0.45);
                color: rgba(205, 214, 244, 0.28);
            }}

            #btnPlay {{
                background-color: {accent_color};
                color: #1e1e2e;
                font-size: 16px;
                border-radius: 14px;
                padding-left: 3px;  /* Alinhamento ótico do triângulo ▶ */
            }}

            #btnPlay:hover {{
                background-color: {hover_color};
            }}

            #btnPlay:pressed {{
                background-color: {pressed_color};
            }}
        """

class _SpectrumBars(QWidget):
    """Barras sutis de espectro acima da seek bar (overlay transparente sem foco)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._levels: list[float] = []
        self._accent: QColor = QColor("#cba6f7")

    def set_accent_color(self, color: str) -> None:
        c = QColor(color)
        if c.isValid():
            self._accent = c
            if self.isVisible():
                self.update()

    def set_levels(self, levels: list[float]) -> None:
        self._levels = list(levels) if levels else []
        active = any(v > 0.005 for v in self._levels)
        self.setVisible(active)
        if active:
            self.update()

    def clear(self) -> None:
        self._levels = []
        self.setVisible(False)

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802
        n = len(self._levels)
        if n == 0:
            return
        w, h = self.width(), self.height()
        if w <= 0 or h <= 0:
            return
        gap = 2.0
        bar_w = max(2.0, (w - gap * (n - 1)) / n)
        total_w = n * bar_w + (n - 1) * gap
        start_x = (w - total_w) * 0.5

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)

        for i, raw in enumerate(self._levels):
            lvl = max(0.0, min(1.0, float(raw)))
            if lvl <= 0.005:
                continue
            bh = max(2.0, lvl * h)
            alpha = int(75 + 130 * lvl)
            painter.setBrush(QColor(self._accent.red(), self._accent.green(), self._accent.blue(), alpha))
            x = start_x + i * (bar_w + gap)
            y = h - bh
            # +1.5px abaixo do limite do widget mantém topo arredondado e base reta rente à seek bar
            painter.drawRoundedRect(x, y, bar_w, bh + 1.5, 1.2, 1.2)
        painter.end()


class _SeekSlider(QSlider):
    """Barra de progresso horizontal que engrossa no hover."""

    groove_height_changed = Signal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setFixedHeight(20)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._groove_height: int = THIN_HEIGHT
        self._fill_color: str = "#cba6f7"
        self._time_current_str: str = "0:00"
        self._time_total_str: str = "0:00"
        
        self._apply_style()

        self._anim = QPropertyAnimation(self, b"grooveHeight")
        self._anim.setDuration(150)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)

    def set_time_current(self, t: str) -> None:
        self._time_current_str = t
        self.update()

    def set_time_total(self, t: str) -> None:
        self._time_total_str = t
        self.update()

    def get_groove_height(self) -> int:
        return self._groove_height

    def set_groove_height(self, h: int) -> None:
        self._groove_height = h
        self._apply_style()
        self.groove_height_changed.emit(h)

    grooveHeight = Property(int, get_groove_height, set_groove_height)

    def _animate_to(self, target_height: int) -> None:
        self._anim.stop()
        self._anim.setStartValue(self._groove_height)
        self._anim.setEndValue(target_height)
        self._anim.start()

    def enterEvent(self, event: QEnterEvent) -> None:  # noqa: N802
        self._animate_to(EXPANDED_HEIGHT)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._animate_to(THIN_HEIGHT)
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            opt = QStyleOptionSlider()
            self.initStyleOption(opt)
            val = self.style().sliderValueFromPosition(opt.minimum, opt.maximum, event.pos().x(), opt.rect.width())
            self.setValue(val)
            self.setSliderDown(True)  # Manually force the tracking state (bypasses native hit-test)
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self.isSliderDown():
            opt = QStyleOptionSlider()
            self.initStyleOption(opt)
            val = self.style().sliderValueFromPosition(opt.minimum, opt.maximum, event.pos().x(), opt.rect.width())
            self.setValue(val)
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.isSliderDown():
            self.setSliderDown(False)
            self.sliderReleased.emit()  # Manually emit the signal for our controller
        else:
            super().mouseReleaseEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        super().paintEvent(event)
        
        # Só desenha os timestamps se a barra estiver expandida
        if self._groove_height < EXPANDED_HEIGHT - 2:
            return
            
        from PySide6.QtGui import QPainter, QColor, QFont
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        
        font = painter.font()
        font.setPixelSize(9)
        font.setBold(True)
        painter.setFont(font)
        
        fm = painter.fontMetrics()
        current_w = fm.horizontalAdvance(self._time_current_str)
        
        rect = self.rect()
        rect.adjust(8, 0, -8, 0)
        
        # Posição X móvel do tempo atual (acompanha o polegar/handle)
        progress = 0.0
        if self.maximum() > 0:
            progress = self.value() / self.maximum()
            
        # Mapeia o progresso para a largura útil do rect
        x_pos = rect.left() + (rect.width() - current_w) * progress
        
        # Desenha Tempo Atual (Móvel)
        painter.setPen(QColor("#11111b"))
        painter.drawText(
            int(x_pos), 
            rect.top(), 
            current_w, 
            rect.height(), 
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, 
            self._time_current_str
        )
        
        # Desenha Tempo Total à Direita (apenas se o progresso for < 90% para evitar colisão)
        if progress < 0.90:
            painter.setPen(QColor("#a6adc8"))
            painter.drawText(rect, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self._time_total_str)

    def set_accent_color(self, color: str) -> None:
        self._fill_color = color
        self._apply_style()

    def _apply_style(self) -> None:
        h = self._groove_height
        handle_w = h if h > THIN_HEIGHT else 0
        handle_radius = h // 2

        groove_bg = "#313244"
        fill_color = self._fill_color
        handle_color = "#cdd6f4"

        self.setStyleSheet(f"""
            QSlider::groove:horizontal {{
                background: {groove_bg};
                height: {h}px;
                border-radius: {h // 2}px;
            }}

            QSlider::sub-page:horizontal {{
                background: {fill_color};
                border-radius: {h // 2}px;
            }}

            QSlider::add-page:horizontal {{
                background: {groove_bg};
                border-radius: {h // 2}px;
            }}

            QSlider::handle:horizontal {{
                background: {handle_color};
                width: {handle_w}px;
                height: {h}px;
                margin: 0 0;
                border-radius: {handle_radius}px;
            }}
        """)

class MarqueeLabel(QWidget):
    """Widget de texto deslizante (Marquee) para títulos longos, ativo apenas quando visível."""

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(parent)
        self._text = text
        self._offset = 0
        self._state = "PAUSED_START"
        self._active: bool = False

        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._update_marquee)

        self._pause_timer = QTimer(self)
        self._pause_timer.setSingleShot(True)
        self._pause_timer.setInterval(3000)
        self._pause_timer.timeout.connect(self._on_pause_timeout)

    def _needs_scroll(self) -> bool:
        if not self._text or self.width() <= 0:
            return False
        from PySide6.QtGui import QFontMetrics
        fm = QFontMetrics(self.font())
        return fm.horizontalAdvance(self._text) > self.width()

    def set_active(self, active: bool) -> None:
        """Ativa ou pausa a animação conforme a visibilidade efetiva do overlay."""
        if not active:
            self._active = False
            self._timer.stop()
            self._pause_timer.stop()
            self._offset = 0
            self._state = "PAUSED_START"
            return

        if self._active:
            return
        self._active = True
        self._offset = 0
        self._state = "PAUSED_START"
        self.update()
        if self.isVisible() and self._needs_scroll():
            self._pause_timer.start()

    def setText(self, text: str) -> None:  # noqa: N802
        if self._text != text:
            self._text = text
            self._offset = 0
            self._state = "PAUSED_START"
            self._timer.stop()
            self._pause_timer.stop()
            self.update()
            if self._active and self.isVisible() and self._needs_scroll():
                self._pause_timer.start()

    def _on_pause_timeout(self) -> None:
        if not self._active or not self.isVisible():
            self._timer.stop()
            self._pause_timer.stop()
            return
        if self._state == "PAUSED_START":
            self._start_scrolling()
        elif self._state == "PAUSED_END":
            self._reset_position()

    def _start_scrolling(self) -> None:
        if not self._active or not self.isVisible() or not self._needs_scroll():
            return
        self._state = "SCROLLING"
        if not self._timer.isActive():
            self._timer.start()

    def _update_marquee(self) -> None:
        if not self._active or not self.isVisible():
            self._timer.stop()
            self._pause_timer.stop()
            return
        if self._state == "SCROLLING":
            from PySide6.QtGui import QFontMetrics
            fm = QFontMetrics(self.font())
            text_width = fm.horizontalAdvance(self._text)

            if text_width <= self.width():
                self._timer.stop()
                self._offset = 0
                self._state = "PAUSED_START"
                self.update()
                return

            self._offset -= 1
            if abs(self._offset) > (text_width - self.width() + 20):
                self._state = "PAUSED_END"
                self._timer.stop()
                self._pause_timer.start()

            self.update()

    def _reset_position(self) -> None:
        self._offset = 0
        self._state = "PAUSED_START"
        self.update()
        if self._active and self.isVisible() and self._needs_scroll():
            self._pause_timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._timer.stop()
        self._pause_timer.stop()
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._active and self._needs_scroll():
            if not self._timer.isActive() and not self._pause_timer.isActive():
                self._offset = 0
                self._state = "PAUSED_START"
                self._pause_timer.start()
        
    def paintEvent(self, event: QPaintEvent) -> None: # noqa: N802
        from PySide6.QtGui import QPainter, QColor
        from PySide6.QtWidgets import QStyleOption, QStyle
        
        opt = QStyleOption()
        opt.initFrom(self)
        
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        
        self.style().drawPrimitive(QStyle.PrimitiveElement.PE_Widget, opt, painter, self)
        
        painter.setFont(self.font())
        painter.setPen(QColor("#cdd6f4")) # Cor clara para título
        painter.setClipRect(self.rect())
        
        fm = painter.fontMetrics()
        y_baseline = (self.height() + fm.ascent() - fm.descent()) // 2
        painter.drawText(int(self._offset), y_baseline, self._text)
