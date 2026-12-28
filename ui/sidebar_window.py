"""Painel lateral (sidebar) com animação de slide.

O painel começa fora da tela e desliza para dentro via QPropertyAnimation.
Emite sinais de mouse_entered/mouse_left para que o Controller saiba
quando o cursor está sobre ele.

Auto-hide robusto:
  - leaveEvent emite mouse_left normalmente (saída pela esquerda).
  - mouseMoveEvent detecta se o usuário desceu o mouse além do conteúdo visível,
    contornando o bug do Wayland onde o mouse fica preso no limite físico da tela.

Wayland/KDE Plasma:
  - FramelessWindowHint + Tool + WindowStaysOnTopHint: remove decoração,
    não aparece no alt-tab nem taskbar, fica acima das outras janelas.
  - desktopFileName("peek") no main.py define o app_id para matching
    de KWin Rules (caso as flags sejam insuficientes no seu setup).
  - Se o KWin não respeitar o setGeometry() para posicionamento,
    forneça uma KWin Rule para forçar a posição (veja scripts/).
"""

import os
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QObject,
    QPropertyAnimation,
    QPoint,
    QRect,
    Qt,
    QTimer,
    Signal,
    Slot
)
from PySide6.QtGui import QAction, QColor, QEnterEvent, QGuiApplication, QIcon, QLinearGradient, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStyleFactory,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)
from shiboken6 import isValid

from core.layer_shell import LayerShellSurface
from services.app_icon_resolver import AppIconResolver
from ui.components.clickable_icon import ClickableIcon, ClickableLabel
from ui.components.hover_popup import AnchoredHoverPopup
from ui.components.media_player import MediaPlayerWidget
from ui.components.volume_slider import VolumeSlider


class _VerticalGradientDivider(QWidget):
    """Divisor vertical sutil de 1 px com fade gradual no topo e na base."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("sectionDivider")
        self.setFixedWidth(1)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setStyleSheet("background: transparent;")
        self._base_rgb: tuple[int, int, int] = (205, 214, 244)
        self._peak_alpha: int = 44

    def set_theme_colors(self, bg_color: str, primary_color: str, bg_opacity: int) -> None:
        bg = QColor(bg_color)
        if not bg.isValid():
            bg = QColor("#1e1e2e")
        accent = QColor(primary_color)
        if not accent.isValid():
            accent = QColor("#cba6f7")

        # Contraste neutro suave conforme luminância do fundo + leve matiz do accent
        luma = 0.2126 * bg.red() + 0.7152 * bg.green() + 0.0722 * bg.blue()
        neutral = QColor("#11111b") if luma > 165 else QColor("#cdd6f4")
        r = round(neutral.red() * 0.80 + accent.red() * 0.20)
        g = round(neutral.green() * 0.80 + accent.green() * 0.20)
        b = round(neutral.blue() * 0.80 + accent.blue() * 0.20)
        self._base_rgb = (r, g, b)

        op_factor = max(0.30, min(1.0, int(bg_opacity) / 100.0))
        self._peak_alpha = round(28 + 22 * op_factor)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        h = self.height()
        if h <= 4:
            return
        inset = max(4, round(h * 0.12))
        draw_h = h - 2 * inset
        if draw_h <= 4:
            return

        r, g, b = self._base_rgb
        edge_col = QColor(r, g, b, 0)
        mid_col = QColor(r, g, b, self._peak_alpha)

        grad = QLinearGradient(0, inset, 0, inset + draw_h)
        grad.setColorAt(0.0, edge_col)
        grad.setColorAt(0.24, mid_col)
        grad.setColorAt(0.76, mid_col)
        grad.setColorAt(1.0, edge_col)

        painter = QPainter(self)
        painter.fillRect(0, inset, 1, draw_h, grad)
        painter.end()


class SidebarWindow(QWidget):
    """Painel que desliza da borda direita da tela."""

    mouse_entered      = Signal()
    mouse_left         = Signal()
    hidden_fully       = Signal()
    menu_opened        = Signal()
    menu_closed        = Signal()
    app_volume_changed = Signal(int, int)
    app_mute_toggled   = Signal(int)  # index do stream PulseAudio
    master_mute_requested = Signal()  # toggle do volume master global
    mic_mute_requested = Signal()     # toggle do microfone global
    mic_gain_adjusted  = Signal(int)  # ajuste relativo do ganho do microfone (delta %)
    output_cycle_requested = Signal() # toggle de saída de áudio
    output_menu_requested = Signal(QPoint)
    mic_menu_requested    = Signal(QPoint)
    player_menu_requested = Signal(QPoint)
    sink_selected         = Signal(str)
    source_selected       = Signal(str)
    player_selected       = Signal(str)
    balance_changed       = Signal(float)
    mono_toggled          = Signal(bool)

    WIDTH: int = 360
    ANIMATION_DURATION_MS: int = 250
    LEFT_HOVER_MARGIN: int = 20
    RIGHT_HOVER_MARGIN: int = 20
    TOP_OFFSET: int = 24
    MAX_STRIP_ICONS: int = 11
    POPUP_HOVER_TOLERANCE_PX: int = 20
    MENU_AWAY_DELAY_MS: int = 550
    MENU_OPEN_GRACE_SEC: float = 0.25

    def __init__(self, parent: QWidget | None = None, use_layer_shell: bool = False) -> None:
        # Recupera o parent (âncora) passado pelo Controller no modo fallback
        # (Qt.ToolTip); no modo LayerShell, parent é None.
        super().__init__(parent)
        self._use_layer_shell: bool = use_layer_shell
        self._layer_shell: LayerShellSurface | None = None
        self._layer_window_ptr: int = 0
        self._icon_resolver = AppIconResolver()
        self._is_visible: bool = False
        self._trigger_edge: str = "TopRight"
        self._bg_color: str = "#1e1e2e"
        self._primary_color: str = "#cba6f7"
        self._bg_opacity: int = 92
        self._active_popups: int = 0
        self._popup_closed_at: float = 0.0
        self._active_hover_popup: AnchoredHoverPopup | None = None
        self._window_pointer_inside: bool = False
        self._observed_window_id: int = 0
        self._overflow_btn: ClickableIcon | None = None
        self._popup_source_widget: QWidget | None = None
        self._tracked_menus: list[QMenu] = []
        self._hovered_menus: set[int] = set()
        self._menu_window_map: dict[int, QMenu] = {}
        self._menu_requested_pos: dict[int, QPoint] = {}
        self._menu_opened_at: float = 0.0
        self._menu_away_timer = QTimer(self)
        self._menu_away_timer.setSingleShot(True)
        self._menu_away_timer.setInterval(self.MENU_AWAY_DELAY_MS)
        self._menu_away_timer.timeout.connect(self._on_menu_away_timeout)
        self._menu_grace_timer = QTimer(self)
        self._menu_grace_timer.setSingleShot(True)
        self._menu_grace_timer.timeout.connect(self._check_menu_away)

        # Ativa o rastreamento nativo do mouse + HoverMove (p/ guarda pós-QMenu no Wayland)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

        self._app_sliders: dict[int, VolumeSlider] = {}

        self._setup_window_flags()

        # ── Early Severing (Wayland) ──────────────────────────────────
        # WA_NativeWindow força a criação imediata do QWindow nativo ANTES do
        # primeiro show().
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)

        # Título distinto: o KWin faz cache de geometria por WM_CLASS/title.
        # "PeekSidebar" isola completamente o cache da sidebar do Control Center.
        self.setWindowTitle("PeekSidebar")

        self._setup_ui()
        self._setup_animation()
        self._ensure_layer_shell()
        self._install_window_pointer_filter()

    # ── Properties ───────────────────────────────────────────────────

    @property
    def is_visible(self) -> bool:
        return self._is_visible

    @property
    def accent_color(self) -> str:
        return self._primary_color

    @property
    def trigger_edge(self) -> str:
        return self._trigger_edge

    def is_pointer_inside_surface(self) -> bool:
        """Retorna True se o ponteiro está confirmado dentro da superfície da sidebar."""
        return self._window_pointer_inside

    def has_open_menu(self) -> bool:
        """Retorna True se houver algum QMenu (Subtle Panel) aberto ou rastreado."""
        return any(m.isVisible() for m in self._tracked_menus) or bool(self._tracked_menus)

    def _install_window_pointer_filter(self) -> None:
        self.winId()
        handle = self.windowHandle()
        if handle is not None and id(handle) != self._observed_window_id:
            handle.installEventFilter(self)
            self._observed_window_id = id(handle)

    def set_popup_source(self, widget: QWidget | None) -> None:
        """Registra o widget que originou o popup/menu atual para troca sem reabrir o mesmo."""
        self._popup_source_widget = widget

    @staticmethod
    def _find_clickable_ancestor(widget: QWidget | None) -> QWidget | None:
        cur = widget
        while cur is not None:
            if isinstance(cur, (ClickableIcon, ClickableLabel)):
                return cur
            cur = cur.parentWidget()
        return None

    def _replay_click_on_target(self, target: QWidget, button: Qt.MouseButton) -> None:
        if not self._is_visible or not target.isVisible():
            return
        self._window_pointer_inside = True
        self._menu_away_timer.stop()
        self.mouse_entered.emit()
        if button == Qt.MouseButton.LeftButton:
            target.leftClicked.emit()
        elif button == Qt.MouseButton.RightButton:
            target.rightClicked.emit()

    def _apply_no_shadow_menu_style(
        self,
        menu: QMenu,
        fallback_qss: str = "",
        override_qss: str | None = None,
    ) -> None:
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        menu.setWindowFlag(Qt.WindowType.NoDropShadowWindowHint, True)
        if not menu.property("_peek_no_shadow_styled"):
            style = QStyleFactory.create("Fusion")
            if style is not None:
                style.setParent(menu)
                target_qss = (
                    override_qss
                    if override_qss is not None
                    else (menu.styleSheet() or fallback_qss)
                )
                if target_qss:
                    menu.setStyleSheet("")
                app_style = QApplication.style()
                if app_style is not None:
                    app_style.unpolish(menu)
                menu.setStyle(style)
                if target_qss:
                    menu.setStyleSheet(target_qss)
            menu.setProperty("_peek_no_shadow_styled", True)
        elif override_qss is not None:
            menu.setStyleSheet(override_qss)
        elif fallback_qss and not menu.styleSheet():
            menu.setStyleSheet(fallback_qss)

    def _menu_visible_rect(self, menu: QMenu) -> QRect:
        margin_prop = menu.property("_peek_margin_px")
        tol = int(margin_prop) if margin_prop is not None else self.POPUP_HOVER_TOLERANCE_PX
        if tol > 0 and menu.width() > 2 * tol and menu.height() > 2 * tol:
            return menu.rect().adjusted(tol, tol, -tol, -tol)
        return menu.rect()

    def _is_layer_shell_menu_coords_reliable(
        self, menu_obj: QMenu, local_menu: QPoint, local_sb: QPoint
    ) -> bool:
        """Verifica se QMenu e SidebarWindow compartilham o mesmo referencial sob LayerShell."""
        if not self._use_layer_shell:
            return True
        requested = self._menu_requested_pos.get(id(menu_obj))
        if requested is None:
            return False
        actual = menu_obj.geometry().topLeft()
        if (actual - requested).manhattanLength() > 2:
            return False
        if (local_sb - (requested + local_menu)).manhattanLength() > 2:
            return False
        return True

    def _install_menu_window_filter(self, menu: QMenu) -> None:
        handle = menu.windowHandle()
        if handle is not None and id(handle) not in self._menu_window_map:
            handle.installEventFilter(self)
            self._menu_window_map[id(handle)] = menu

    def _close_tracked_menus(self) -> None:
        for m in list(self._tracked_menus):
            if isValid(m):
                m.close()

    def _schedule_menu_away_check(self) -> None:
        if not self._tracked_menus:
            self._menu_away_timer.stop()
            self._menu_grace_timer.stop()
            return
        valid_ids = {id(m) for m in self._tracked_menus if isValid(m)}
        self._hovered_menus &= valid_ids
        if self._window_pointer_inside or self._hovered_menus:
            return
        elapsed = time.monotonic() - self._menu_opened_at
        if elapsed < self.MENU_OPEN_GRACE_SEC:
            remaining_ms = max(10, int((self.MENU_OPEN_GRACE_SEC - elapsed) * 1000) + 10)
            if not self._menu_grace_timer.isActive():
                self._debug_menu(f"away grace DEFERRED {remaining_ms}ms")
                self._menu_grace_timer.start(remaining_ms)
            return
        self._check_menu_away()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if watched is self.windowHandle():
            etype = event.type()
            if etype == QEvent.Type.Enter:
                self._window_pointer_inside = True
                self._hovered_menus.clear()
                self._menu_away_timer.stop()
                self._menu_grace_timer.stop()
                self._debug_menu("sidebar windowHandle ENTER")
                if self._is_visible:
                    self.mouse_entered.emit()
            elif etype == QEvent.Type.Leave:
                self._window_pointer_inside = False
                self._debug_menu("sidebar windowHandle LEAVE")
                if self._tracked_menus:
                    self._schedule_menu_away_check()
                if (
                    self._active_hover_popup is not None
                    and isValid(self._active_hover_popup)
                    and not self._active_hover_popup.is_pointer_inside()
                ):
                    self._active_hover_popup.pointer_left.emit()
        else:
            is_widget_target = isinstance(watched, QMenu) and watched in self._tracked_menus
            menu_obj = watched if is_widget_target else self._menu_window_map.get(id(watched))
            if menu_obj is not None and menu_obj in self._tracked_menus and isValid(menu_obj):
                etype = event.type()
                if is_widget_target and etype == QEvent.Type.Show:
                    self._install_menu_window_filter(menu_obj)
                elif etype == QEvent.Type.Enter:
                    self._hovered_menus.add(id(menu_obj))
                    self._window_pointer_inside = False
                    self._menu_away_timer.stop()
                    self._menu_grace_timer.stop()
                    self._debug_menu(
                        f"menu {id(menu_obj):x} ENTER src={'widget' if is_widget_target else 'window'}"
                    )
                elif etype == QEvent.Type.Leave:
                    self._hovered_menus.discard(id(menu_obj))
                    self._debug_menu(
                        f"menu {id(menu_obj):x} LEAVE src={'widget' if is_widget_target else 'window'} "
                        f"sidebar_inside={self._window_pointer_inside} hovered={len(self._hovered_menus)}"
                    )
                    self._schedule_menu_away_check()
                elif is_widget_target and etype == QEvent.Type.Hide:
                    self._hovered_menus.discard(id(menu_obj))
                    self._debug_menu(f"menu {id(menu_obj):x} HIDE hovered={len(self._hovered_menus)}")
                    if any(isValid(m) and m.isVisible() for m in self._tracked_menus):
                        self._schedule_menu_away_check()
                elif is_widget_target and etype in (QEvent.Type.MouseMove, QEvent.Type.HoverMove):
                    gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else None
                    if gpos is not None:
                        inside_any_menu = any(
                            isValid(m) and m.isVisible() and m.rect().contains(m.mapFromGlobal(gpos))
                            for m in self._tracked_menus
                        )
                        if inside_any_menu:
                            self._window_pointer_inside = False
                            for m in self._tracked_menus:
                                if (
                                    isValid(m)
                                    and m.isVisible()
                                    and m.rect().contains(m.mapFromGlobal(gpos))
                                ):
                                    self._hovered_menus.add(id(m))
                            self._menu_away_timer.stop()
                            self._menu_grace_timer.stop()
                        else:
                            local_menu = (
                                event.position().toPoint()
                                if hasattr(event, "position")
                                else menu_obj.mapFromGlobal(gpos)
                            )
                            local_sb = self.mapFromGlobal(gpos)
                            if self._is_layer_shell_menu_coords_reliable(
                                menu_obj, local_menu, local_sb
                            ) and self.rect().contains(local_sb):
                                self._hovered_menus.clear()
                                self._window_pointer_inside = True
                                self._menu_away_timer.stop()
                                self._menu_grace_timer.stop()
                            else:
                                self._hovered_menus.clear()
                                self._window_pointer_inside = False
                                self._schedule_menu_away_check()
                elif is_widget_target and etype == QEvent.Type.MouseButtonRelease:
                    if not self._window_pointer_inside and not self._hovered_menus:
                        self._schedule_menu_away_check()
                elif is_widget_target and etype == QEvent.Type.MouseButtonPress:
                    gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else None
                    if gpos is not None:
                        inside_visible_menu = any(
                            isValid(m)
                            and m.isVisible()
                            and self._menu_visible_rect(m).contains(m.mapFromGlobal(gpos))
                            for m in self._tracked_menus
                        )
                        inside_margin_surface = (not inside_visible_menu) and any(
                            isValid(m) and m.isVisible() and m.rect().contains(m.mapFromGlobal(gpos))
                            for m in self._tracked_menus
                        )
                        if not inside_visible_menu:
                            local_menu = (
                                event.position().toPoint()
                                if hasattr(event, "position")
                                else menu_obj.mapFromGlobal(gpos)
                            )
                            local_sb = self.mapFromGlobal(gpos)
                            coords_reliable = self._is_layer_shell_menu_coords_reliable(
                                menu_obj, local_menu, local_sb
                            )
                            if not coords_reliable:
                                self._window_pointer_inside = False
                                self._hovered_menus.clear()
                                if inside_margin_surface:
                                    self._close_tracked_menus()
                                    return True
                                return super().eventFilter(watched, event)
                            inside_sb = self.rect().contains(local_sb)
                            self._debug_menu(
                                f"menu {id(menu_obj):x} PRESS outside_visible margin={inside_margin_surface} "
                                f"inside_sb={inside_sb}"
                            )
                            if inside_sb:
                                self._window_pointer_inside = True
                                self._hovered_menus.clear()
                                self._menu_away_timer.stop()
                                self._menu_grace_timer.stop()
                                if self._is_visible:
                                    self.mouse_entered.emit()
                                target = self._find_clickable_ancestor(self.childAt(local_sb))
                                btn = event.button()
                                if (
                                    target is not None
                                    and target is not self._popup_source_widget
                                    and btn in (Qt.MouseButton.LeftButton, Qt.MouseButton.RightButton)
                                ):
                                    QTimer.singleShot(
                                        0,
                                        lambda t=target, b=btn: self._replay_click_on_target(t, b),
                                    )
                                if inside_margin_surface:
                                    self._close_tracked_menus()
                                    return True
                            else:
                                self._window_pointer_inside = False
                                self._hovered_menus.clear()
                                if inside_margin_surface:
                                    self._close_tracked_menus()
                                    return True
        return super().eventFilter(watched, event)

    def _debug_menu(self, msg: str) -> None:
        """Log de diagnóstico opcional (PEEK_DEBUG_MENU=1) do ciclo de auto-retração de menus."""
        if os.environ.get("PEEK_DEBUG_MENU"):
            print(f"[PEEK:MenuDbg {time.monotonic():.3f}] {msg}", flush=True)

    def _check_menu_away(self, force: bool = False) -> None:
        if not self._tracked_menus:
            self._menu_away_timer.stop()
            self._menu_grace_timer.stop()
            return
        if QApplication.mouseButtons() != Qt.MouseButton.NoButton:
            return
        if force or (not self._window_pointer_inside and not self._hovered_menus):
            if not self._menu_away_timer.isActive():
                self._debug_menu(
                    f"away timer ARMED force={force} sidebar_inside={self._window_pointer_inside} "
                    f"hovered={len(self._hovered_menus)} menus={len(self._tracked_menus)}"
                )
                self._menu_away_timer.start()

    def _on_menu_away_timeout(self) -> None:
        if not self._tracked_menus:
            return
        if QApplication.mouseButtons() != Qt.MouseButton.NoButton:
            self._menu_away_timer.start()
            return
        if self._window_pointer_inside or self._hovered_menus:
            self._debug_menu("away timeout IGNORED (pointer back inside)")
            return
        self._debug_menu("away timeout FIRED -> closing menus + slide_out")
        self.slide_out()

    # ── Setup ────────────────────────────────────────────────────────

    def _setup_window_flags(self) -> None:
        """Configura as flags Wayland da sidebar.

        No modo LayerShell, usa apenas FramelessWindowHint + WindowDoesNotAcceptFocus
        para promover a QWindow diretamente a zwlr_layer_surface_v1 (LayerOverlay).
        No modo fallback, mantém ToolTip + BypassWindowManagerHint.
        """
        if self._use_layer_shell:
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
        else:
            self.setWindowFlags(
                Qt.WindowType.ToolTip
                | Qt.WindowType.BypassWindowManagerHint
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

    def _ensure_layer_shell(self) -> None:
        """Anexa e configura LayerShellQt::Window antes do mapeamento Wayland."""
        if not self._use_layer_shell:
            return
        self.winId()
        handle = self.windowHandle()
        if handle is None:
            return
        handle_id = id(handle)
        if self._layer_shell is None or self._layer_window_ptr != handle_id:
            self._layer_shell = LayerShellSurface(handle)
            self._layer_window_ptr = handle_id
        self._layer_shell.configure_overlay(self._trigger_edge, self.TOP_OFFSET)
        if self.width() > 0 and self.height() > 0:
            self._layer_shell.set_desired_size(self.width(), self.height())

    def _setup_ui(self) -> None:
        """Layout principal da sidebar com widgets de funcionalidade."""
        # O SidebarWindow em si fica transparente
        self.setStyleSheet("SidebarWindow { background: transparent; }")

        # ── Card Principal Unificado (QFrame) ──
        self.main_card = QFrame(self)
        self.main_card.setObjectName("mainCard")
        self.main_card.setMouseTracking(True)
        self._apply_card_style()

        # O layout interno do card principal (contém Mixer na esq. e Player na dir.)
        card_layout = QHBoxLayout(self.main_card)
        card_layout.setContentsMargins(10, 16, 10, 16)  # L/R reduzido de 16→10 (+12px úteis)
        card_layout.setSpacing(6)  # 6px + 1px divisor + 6px = 13px balanceados
        card_layout.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)

        # ── Área do Mixer (Esquerda): sliders + controles globais ──
        mixer_col = QVBoxLayout()
        mixer_col.setContentsMargins(0, 0, 0, 0)
        mixer_col.setSpacing(8)

        # Sliders de app (row horizontal)
        self._mixer_layout = QHBoxLayout()
        self._mixer_layout.setContentsMargins(0, 0, 0, 0)
        self._mixer_layout.setSpacing(8)

        # Slider de volume master (sempre presente)
        self.volume_slider = VolumeSlider()
        self.volume_slider.setMouseTracking(True)
        self.volume_slider.master_mute_toggled.connect(self.master_mute_requested.emit)
        self.volume_slider.context_menu_requested.connect(self.output_menu_requested.emit)
        self._mixer_layout.addWidget(
            self.volume_slider,
            0,
            Qt.AlignmentFlag.AlignVCenter,
        )

        mixer_col.addLayout(self._mixer_layout)
        mixer_col.addStretch()
        mixer_col.addLayout(self._build_global_controls())

        card_layout.addLayout(mixer_col, 0)

        self._section_divider = _VerticalGradientDivider(self.main_card)
        self._section_divider.set_theme_colors(
            self._bg_color, self._primary_color, self._bg_opacity
        )
        card_layout.addWidget(self._section_divider, 0)

        # ── Coluna Direita: Media Player + Faixa de Peeklets ──
        right_col = QVBoxLayout()
        right_col.setContentsMargins(0, 0, 0, 0)
        right_col.setSpacing(6)

        self.media_player = MediaPlayerWidget()
        self.media_player.setMouseTracking(True)
        self.media_player.player_menu_requested.connect(
            lambda pos: (
                self.set_popup_source(self.media_player._section_player),
                self.player_menu_requested.emit(pos),
            )
        )
        right_col.addWidget(self.media_player, 0, Qt.AlignmentFlag.AlignTop)
        right_col.addStretch(1)

        self._plugin_strip = QWidget(self.main_card)
        self._plugin_strip.setObjectName("pluginStrip")
        self._plugin_strip.setStyleSheet("background: transparent;")
        self._plugin_strip.setFixedWidth(MediaPlayerWidget.MEDIA_WIDTH)
        self._plugin_strip_layout = QHBoxLayout(self._plugin_strip)
        self._plugin_strip_layout.setContentsMargins(7, 0, 7, 0)
        self._plugin_strip_layout.setSpacing(2)
        self._plugin_strip.setVisible(False)
        right_col.addWidget(self._plugin_strip, 0, Qt.AlignmentFlag.AlignBottom)

        card_layout.addLayout(right_col, 0)

        if self._use_layer_shell:
            # Sem layout externo: main_card desliza via pos dentro da layer surface fixa
            self._sync_layout_geometry()
        else:
            main_layout = QVBoxLayout(self)
            main_layout.setContentsMargins(self.LEFT_HOVER_MARGIN, 0, 0, 0)
            main_layout.setSpacing(0)
            main_layout.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)
            main_layout.addWidget(self.main_card)

    def _setup_animation(self) -> None:
        if self._use_layer_shell:
            self._animation = QPropertyAnimation(self.main_card, b"pos")
        else:
            self._animation = QPropertyAnimation(self, b"geometry")
        self._animation.setDuration(self.ANIMATION_DURATION_MS)
        self._animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._animation.finished.connect(self._on_animation_finished)

    # ── Helpers ──────────────────────────────────────────────────────

    def _build_global_controls(self) -> QHBoxLayout:
        """Linha de controles globais (Mic + Speaker) ancorada ao fundo esquerdo."""
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(2)

        # ── Microfone ──
        self._mic_icon = ClickableIcon(hover_bg=True)
        self._mic_icon.setFixedSize(24, 24)
        self._mic_icon.set_hover_bg(True)
        self._mic_icon.setPixmap(self._load_global_icon("mic.svg", "microphone-sensitivity-high", "audio-input-microphone"))
        self._mic_icon.setToolTip("")  # O KDE as vezes injeta o nome do ícone, forçamos vazio
        self._mic_icon.leftClicked.connect(self._on_mic_left_click)
        self._mic_icon.rightClicked.connect(
            lambda: (
                self.set_popup_source(self._mic_icon),
                self.mic_menu_requested.emit(
                    self._mic_icon.mapToGlobal(QPoint(0, self._mic_icon.height() + 4))
                ),
            )
        )

        # ── Saída de Áudio (Speaker) ──
        self._speaker_icon = ClickableIcon(hover_bg=True)
        self._speaker_icon.setFixedSize(24, 24)
        self._speaker_icon.set_hover_bg(True)
        self._speaker_icon.setPixmap(self._load_global_icon("speaker.svg", "audio-volume-high", "audio-card"))
        self._speaker_icon.setToolTip("")  # Extermínio de tooltip
        self._speaker_icon.leftClicked.connect(self.output_cycle_requested.emit)
        self._speaker_icon.rightClicked.connect(
            lambda: (
                self.set_popup_source(self._speaker_icon),
                self.output_menu_requested.emit(
                    self._speaker_icon.mapToGlobal(QPoint(0, self._speaker_icon.height() + 4))
                ),
            )
        )

        row.addWidget(self._mic_icon,     0, Qt.AlignmentFlag.AlignBottom)
        row.addWidget(self._speaker_icon, 0, Qt.AlignmentFlag.AlignBottom)
        row.addStretch()
        return row

    def _load_global_icon(self, svg_name: str, theme_name: str, fallback_theme: str):
        """Carrega ícone SVG dual-tone (padrão Glimpses) com fallback para tema do sistema."""
        from ui.components.clickable_icon import render_svg_pixmap

        svg_path = Path(__file__).resolve().parent.parent / "assets" / "icons" / "glimpses" / svg_name
        pm = render_svg_pixmap(svg_path, size=18)
        if not pm.isNull():
            return pm
        px = QIcon.fromTheme(theme_name).pixmap(18, 18, QIcon.Mode.Normal, QIcon.State.On)
        if px.isNull():
            px = QIcon.fromTheme(fallback_theme).pixmap(18, 18, QIcon.Mode.Normal, QIcon.State.On)
        return px

    def _on_mic_left_click(self) -> None:
        """Otimismo visual para o microfone global e emissão do sinal real."""
        effect = self._mic_icon.graphicsEffect()
        from PySide6.QtWidgets import QGraphicsOpacityEffect
        current_opacity = effect.opacity() if isinstance(effect, QGraphicsOpacityEffect) else 1.0
        
        # Otimismo: Se opacidade atual é >= 0.5 (ativo), finge que mutou (passa True), senão False.
        self.on_mic_mute_changed(current_opacity > 0.5)
        self._mic_icon.update()
        self._mic_icon.repaint()
        
        self.mic_mute_requested.emit()


    def _screen_geometry(self) -> QRect:
        """Retorna a geometria disponível do monitor onde a janela está (ou primário).

        Prefere self.screen() para respeitar multi-monitor quando
        wantsToBeOnActiveScreen=True no LayerShellQt; fallback para primaryScreen().
        """
        screen = self.screen() or QGuiApplication.primaryScreen()
        assert screen is not None, "Nenhum monitor detectado"
        return screen.availableGeometry()

    def _hover_margin(self) -> int:
        return self.RIGHT_HOVER_MARGIN if self._trigger_edge == "TopLeft" else self.LEFT_HOVER_MARGIN

    def _card_onscreen_pos(self) -> QPoint:
        if self._trigger_edge == "TopLeft":
            return QPoint(0, 0)
        return QPoint(self.LEFT_HOVER_MARGIN, 0)

    def _card_offscreen_pos(self, card_w: int, win_w: int) -> QPoint:
        if self._trigger_edge == "TopLeft":
            return QPoint(-card_w, 0)
        return QPoint(win_w, 0)

    def set_trigger_edge(self, edge: str) -> None:
        """Alterna ancoragem e espelhamento de borda entre TopRight e TopLeft."""
        normalized = "TopLeft" if edge == "TopLeft" else "TopRight"
        self._trigger_edge = normalized
        if self._use_layer_shell:
            self._ensure_layer_shell()
        elif self.layout():
            if normalized == "TopLeft":
                self.layout().setContentsMargins(0, 0, self.RIGHT_HOVER_MARGIN, 0)
            else:
                self.layout().setContentsMargins(self.LEFT_HOVER_MARGIN, 0, 0, 0)
        self._apply_card_style()
        self._sync_layout_geometry()
        if self._is_visible:
            self._reanchor_edge()

    def apply_appearance(self, bg_color: str, primary_color: str, bg_opacity: int) -> None:
        """Aplica cor de fundo, cor principal, transparência e Magic Gradient."""
        if QColor(bg_color).isValid():
            self._bg_color = bg_color
        if QColor(primary_color).isValid():
            self._primary_color = primary_color
        self._bg_opacity = max(30, min(100, int(bg_opacity)))

        self._apply_card_style()
        if hasattr(self, "_section_divider"):
            self._section_divider.set_theme_colors(
                self._bg_color, self._primary_color, self._bg_opacity
            )
        if hasattr(self, "media_player"):
            self.media_player.apply_accent_color(self._primary_color)
        if hasattr(self, "volume_slider"):
            self.volume_slider.apply_accent_color(self._primary_color)
        for slider in self._app_sliders.values():
            slider.apply_accent_color(self._primary_color)

    def _apply_card_style(self) -> None:
        """Gera QSS do main_card com Magic Gradient RGBA e bordas espelhadas."""
        base = QColor(self._bg_color)
        if not base.isValid():
            base = QColor("#1e1e2e")
        accent = QColor(self._primary_color)
        if not accent.isValid():
            accent = QColor("#cba6f7")

        # Mistura sutil da cor de destaque no topo (6%) para dar profundidade estilo Breeze/Qt6
        top_lifted = base.lighter(118)
        top_r = round(top_lifted.red() * 0.94 + accent.red() * 0.06)
        top_g = round(top_lifted.green() * 0.94 + accent.green() * 0.06)
        top_b = round(top_lifted.blue() * 0.94 + accent.blue() * 0.06)
        bottom = base.darker(115)

        alpha = round(self._bg_opacity / 100.0, 3)
        alpha_bottom = round(min(1.0, alpha + 0.04), 3)

        stop_top = f"rgba({top_r}, {top_g}, {top_b}, {alpha})"
        stop_mid = f"rgba({base.red()}, {base.green()}, {base.blue()}, {alpha})"
        stop_bot = f"rgba({bottom.red()}, {bottom.green()}, {bottom.blue()}, {alpha_bottom})"

        if self._trigger_edge == "TopLeft":
            radius_css = (
                "border-top-left-radius: 0px;\n"
                "border-bottom-left-radius: 0px;\n"
                "border-top-right-radius: 16px;\n"
                "border-bottom-right-radius: 16px;\n"
                "border: 1px solid rgba(255, 255, 255, 0.08);\n"
                "border-left: none;"
            )
        else:
            radius_css = (
                "border-top-left-radius: 16px;\n"
                "border-bottom-left-radius: 16px;\n"
                "border-top-right-radius: 0px;\n"
                "border-bottom-right-radius: 0px;\n"
                "border: 1px solid rgba(255, 255, 255, 0.08);\n"
                "border-right: none;"
            )

        self.main_card.setStyleSheet(
            f"""
            #mainCard {{
                background-color: qlineargradient(
                    x1:0, y1:0, x2:0.25, y2:1,
                    stop:0 {stop_top},
                    stop:0.55 {stop_mid},
                    stop:1 {stop_bot}
                );
                {radius_css}
            }}
            """
        )

    def _sync_layout_geometry(self) -> None:
        """Força recálculo síncrono do layout e sizeHint mesmo com a janela oculta."""
        if self._use_layer_shell:
            self.main_card.updateGeometry()
            if self.main_card.layout():
                self.main_card.layout().invalidate()
                self.main_card.layout().activate()
            card_sz = self.main_card.sizeHint()
            win_w = card_sz.width() + self._hover_margin()
            win_h = card_sz.height()
            self.main_card.resize(card_sz)
            self.setFixedSize(win_w, win_h)
            if self._layer_shell is not None:
                self._layer_shell.set_desired_size(win_w, win_h)
            if not hasattr(self, "_animation") or self._animation.state() != self._animation.State.Running:
                pos = (
                    self._card_onscreen_pos()
                    if self._is_visible
                    else self._card_offscreen_pos(card_sz.width(), win_w)
                )
                self.main_card.move(pos)
            return

        if (self.layout() and
                self.layout().sizeConstraint() != QLayout.SizeConstraint.SetFixedSize):
            self.layout().setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)
        self.main_card.updateGeometry()
        self.updateGeometry()
        if self.main_card.layout():
            self.main_card.layout().activate()
        if self.layout():
            self.layout().activate()

    def _reanchor_edge(self) -> None:
        """Mantém a borda ativa (TopRight ou TopLeft) colada na margem da tela."""
        if self._use_layer_shell:
            return
        geo = self._screen_geometry()
        parent_pos = self.parentWidget().pos() if self.parentWidget() else QPoint(0, 0)
        if self._trigger_edge == "TopLeft":
            new_x = geo.x() - parent_pos.x()
        else:
            new_x = geo.x() + geo.width() - self.width() - parent_pos.x()
        if self.x() != new_x:
            self.move(new_x, self.y())

    def _reanchor_right(self) -> None:
        """Alias legado mantido para compatibilidade."""
        self._reanchor_edge()

    def _offscreen_rect(self) -> QRect:
        """Retângulo posicionado fora da tela conforme a borda ativa."""
        if (self.layout() and
                self.layout().sizeConstraint() != QLayout.SizeConstraint.SetFixedSize):
            self.layout().setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)
        geo = self._screen_geometry()
        w   = self.sizeHint().width()
        h   = self.sizeHint().height()
        parent_pos = self.parentWidget().pos() if self.parentWidget() else QPoint(0, 0)
        if self._trigger_edge == "TopLeft":
            x = geo.x() - w - parent_pos.x()
        else:
            x = geo.x() + geo.width() - parent_pos.x()
        return QRect(
            x,
            geo.y() + self.TOP_OFFSET - parent_pos.y(),
            w, h,
        )

    def _onscreen_rect(self) -> QRect:
        """Retângulo posicionado na borda ativa da tela (TopRight ou TopLeft)."""
        if (self.layout() and
                self.layout().sizeConstraint() != QLayout.SizeConstraint.SetFixedSize):
            self.layout().setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)
        geo = self._screen_geometry()
        w   = self.sizeHint().width()
        h   = self.sizeHint().height()
        parent_pos = self.parentWidget().pos() if self.parentWidget() else QPoint(0, 0)
        if self._trigger_edge == "TopLeft":
            x = geo.x() - parent_pos.x()
        else:
            x = geo.x() + geo.width() - w - parent_pos.x()
        return QRect(
            x,
            geo.y() + self.TOP_OFFSET - parent_pos.y(),
            w, h,
        )

    # ── Public API ───────────────────────────────────────────────────

    def slide_in(self) -> None:
        """Desliza o painel para dentro da tela."""
        if self._is_visible:
            return
        self._is_visible = True

        self._sync_layout_geometry()

        if self._use_layer_shell:
            self._ensure_layer_shell()
            card_w = self.main_card.width()
            win_w = self.width()
            off_pos = self._card_offscreen_pos(card_w, win_w)
            on_pos = self._card_onscreen_pos()

            self.main_card.move(off_pos)
            self.show()

            self._animation.stop()
            self._animation.setStartValue(off_pos)
            self._animation.setEndValue(on_pos)
            self._animation.start()
            return

        off_rect = self._offscreen_rect()
        on_rect = self._onscreen_rect()

        # Posiciona fora da tela ANTES de mostrar, para evitar flash visual
        self.setGeometry(off_rect)
        self.show()

        self._animation.stop()
        self._animation.setStartValue(off_rect)
        self._animation.setEndValue(on_rect)
        self._animation.start()

    def slide_out(self) -> None:
        """Desliza o painel para fora da tela."""
        self.close_hover_popup()
        self._menu_away_timer.stop()
        self._menu_grace_timer.stop()
        if not self._is_visible:
            self._close_tracked_menus()
            return
        self._is_visible = False
        self._window_pointer_inside = False
        self._close_tracked_menus()

        if self._use_layer_shell:
            off_pos = self._card_offscreen_pos(self.main_card.width(), self.width())
            self._animation.stop()
            self._animation.setStartValue(self.main_card.pos())
            self._animation.setEndValue(off_pos)
            self._animation.start()
            return

        self._animation.stop()
        self._animation.setStartValue(self.geometry())
        self._animation.setEndValue(self._offscreen_rect())
        self._animation.start()

    # ── Events / Slots ───────────────────────────────────────────────

    @Slot(list)
    def update_app_sliders(self, apps: list[dict[str, Any]]) -> None:
        """Instancia ou limpa dinamicamente os sliders dos aplicativos, mantendo o drag intacto."""
        current_indices = {app["index"] for app in apps}
        layout_changed: bool = False
        
        # Remove sliders de apps que foram fechados
        for idx in list(self._app_sliders.keys()):
            if idx not in current_indices:
                slider = self._app_sliders.pop(idx)
                self._mixer_layout.removeWidget(slider)
                slider.hide()
                slider.setParent(None)
                slider.deleteLater()
                layout_changed = True
                
        # Atualiza ou instancia novos sliders
        for app in apps:
            idx  = app["index"]
            name = app["name"]
            vol  = app["volume"]
            mute = app["mute"]
            cache_key, resolved_icon = self._icon_resolver.resolve_with_key(app)
            
            if idx in self._app_sliders:
                slider = self._app_sliders[idx]
                slider.set_resolved_icon(cache_key, resolved_icon, name)
                slider.set_muted(mute)
                # Só atualiza o volume visual se o usuário NÃO estiver segurando o slider
                if not slider.is_dragging():
                    slider.set_volume(vol)
            else:
                slider = VolumeSlider()
                slider.set_resolved_icon(cache_key, resolved_icon, name)
                slider.set_volume(vol)
                slider.set_muted(mute)
                slider.setMouseTracking(True)
                slider.set_stream_index(idx)
                slider.apply_accent_color(self._primary_color)
                
                # Usando default argument (idx=idx) para capturar o valor no loop
                slider.volume_changed.connect(lambda v, idx=idx: self.app_volume_changed.emit(idx, v))
                slider.mute_toggled.connect(self.app_mute_toggled)
                
                self._app_sliders[idx] = slider
                self._mixer_layout.addWidget(slider, 0, Qt.AlignmentFlag.AlignVCenter)
                if self._is_visible:
                    slider.show()
                layout_changed = True

        if layout_changed:
            self._sync_layout_geometry()

    def _on_animation_finished(self) -> None:
        """Esconde a janela depois da animação de saída e sinaliza o controlador."""
        if not self._is_visible:
            self.hide()
            self.hidden_fully.emit()
        elif self._use_layer_shell:
            self.main_card.move(self._card_onscreen_pos())
        else:
            self._reanchor_edge()

    def set_plugin_icons(self, entries: list[dict[str, Any]]) -> None:
        """Popula a faixa inferior de Peeklets sem esticar o card."""
        while self._plugin_strip_layout.count():
            item = self._plugin_strip_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                if w is self._overflow_btn:
                    w.setParent(None)
                    w.deleteLater()
                    self._overflow_btn = None

        if not entries:
            self._plugin_strip.setVisible(False)
            self._sync_layout_geometry()
            return

        if len(entries) <= self.MAX_STRIP_ICONS:
            visible_entries = entries
            overflow_entries: list[dict[str, Any]] = []
        else:
            visible_entries = entries[: self.MAX_STRIP_ICONS - 1]
            overflow_entries = entries[self.MAX_STRIP_ICONS - 1 :]

        for entry in visible_entries:
            icon_widget = entry["icon"]
            icon_widget.setParent(self._plugin_strip)
            icon_widget.show()
            self._plugin_strip_layout.addWidget(
                icon_widget, 0, Qt.AlignmentFlag.AlignBottom
            )

        if overflow_entries:
            from pathlib import Path

            btn = ClickableIcon(self._plugin_strip, hover_bg=True)
            btn.setFixedSize(24, 24)
            btn.set_hover_bg(True)
            btn.setToolTip("Mais Glimpses")
            ov_svg = Path(__file__).resolve().parent.parent / "assets" / "icons" / "glimpses" / "overflow.svg"
            ov_icon = QIcon(str(ov_svg)) if ov_svg.is_file() else QIcon.fromTheme("view-more-symbolic")
            if not ov_icon.isNull():
                btn.setPixmap(ov_icon.pixmap(18, 18, QIcon.Mode.Normal, QIcon.State.On))
            else:
                btn.setText("…")
            btn.leftClicked.connect(
                lambda ov=overflow_entries, b=btn: self._show_plugin_overflow_menu(ov, b)
            )
            self._overflow_btn = btn
            self._plugin_strip_layout.addWidget(btn, 0, Qt.AlignmentFlag.AlignBottom)

        self._plugin_strip_layout.addStretch(1)
        self._plugin_strip.setVisible(True)
        self._sync_layout_geometry()

    def _show_plugin_overflow_menu(
        self, overflow_entries: list[dict[str, Any]], anchor: QWidget
    ) -> None:
        menu = self.build_context_menu()
        header = menu.addAction("Mais Glimpses")
        header.setEnabled(False)
        menu.addSeparator()
        for entry in overflow_entries:
            name = str(entry.get("name") or entry.get("id") or "Glimpse")
            on_left = entry.get("on_left_click")
            act = menu.addAction(name)
            if callable(on_left):
                rect = QRect(
                    anchor.mapToGlobal(QPoint(0, 0)),
                    anchor.size(),
                )
                act.triggered.connect(lambda _chk=False, fn=on_left, r=rect: fn(r))
        pos = anchor.mapToGlobal(QPoint(0, anchor.height() + 4))
        self.popup_menu(menu, pos)

    # ── Menus de Contexto & Popups Ancorados ─────────────────────────

    def build_context_menu(self) -> QMenu:
        """Cria QMenu nativo estilizado e não-bloqueante com guarda de auto-hide."""
        return self._build_context_menu()

    def popup_menu(self, menu: QMenu, global_pos: QPoint) -> None:
        """Exibe QMenu garantindo que qualquer hover popup anterior seja fechado."""
        self.close_hover_popup()
        self._popup_menu(menu, global_pos)

    def show_hover_popup(
        self,
        content: QWidget,
        anchor_rect: QRect,
        *,
        animate_expand: bool = False,
    ) -> AnchoredHoverPopup | None:
        """Abre um AnchoredHoverPopup único ancorado ao retângulo do ícone (ignorado se há QMenu aberto)."""
        if self._tracked_menus:
            content.deleteLater()
            return None
        self.close_hover_popup()
        popup = AnchoredHoverPopup(self)
        popup.set_content(content)

        state = {"open": True}

        def _on_closed() -> None:
            if state["open"]:
                state["open"] = False
                if self._active_hover_popup is popup:
                    self._active_hover_popup = None
                self._on_menu_about_to_hide()
                popup.deleteLater()

        popup.closed.connect(_on_closed)
        popup.destroyed.connect(_on_closed)
        self._active_hover_popup = popup
        self._on_menu_about_to_show()
        popup.anchor_to(anchor_rect, self._trigger_edge, animate_expand=animate_expand)
        return popup

    def close_hover_popup(self) -> None:
        """Fecha o AnchoredHoverPopup ativo, se houver."""
        popup = self._active_hover_popup
        if popup is not None:
            self._active_hover_popup = None
            popup.close_popup()

    def _context_menu_qss(self, margin_px: int) -> str:
        return f"""
            QMenu {{
                background-color: #181825;
                color: #cdd6f4;
                border: 1px solid #313244;
                border-radius: 10px;
                padding: 6px;
                margin: {margin_px}px;
                font-size: 12px;
            }}
            QMenu::item {{
                padding: 6px 14px;
                border-radius: 6px;
            }}
            QMenu::item:selected {{
                background-color: #313244;
                color: {self._primary_color};
            }}
            QMenu::item:disabled {{
                color: #6c7086;
            }}
            QMenu::separator {{
                height: 1px;
                background: #313244;
                margin: 4px 8px;
            }}
            """

    def _build_context_menu(self) -> QMenu:
        """Cria QMenu nativo estilizado e não-bloqueante com guarda de auto-hide."""
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._apply_no_shadow_menu_style(menu)
        menu.setStyleSheet(self._context_menu_qss(self.POPUP_HOVER_TOLERANCE_PX))
        return menu

    def _popup_menu(self, menu: QMenu, global_pos: QPoint) -> None:
        self.close_hover_popup()
        source_widget = self._popup_source_widget
        self._menu_away_timer.stop()
        self._menu_grace_timer.stop()
        # Fecha qualquer menu anterior ainda rastreado antes de abrir o novo
        for old_m in list(self._tracked_menus):
            if isValid(old_m) and old_m is not menu and old_m.parent() is not menu:
                old_m.close()
        self._popup_source_widget = source_widget
        self._hovered_menus.clear()
        self._menu_opened_at = time.monotonic()

        tracked = [menu, *menu.findChildren(QMenu)]
        root_qss = menu.styleSheet()
        sub_qss = self._context_menu_qss(0)
        for m in tracked:
            # Margem de tolerância (QSS margin) fica apenas no menu raiz; submenus usam
            # margin 0px para evitar vão transparente de 40px entre pai e filho.
            if m is menu:
                m.setProperty("_peek_margin_px", self.POPUP_HOVER_TOLERANCE_PX)
                self._apply_no_shadow_menu_style(m, fallback_qss=root_qss)
            else:
                m.setProperty("_peek_margin_px", 0)
                self._apply_no_shadow_menu_style(m, override_qss=sub_qss)
            if m not in self._tracked_menus:
                self._tracked_menus.append(m)
                m.installEventFilter(self)
                self._install_menu_window_filter(m)

        state = {"open": False}

        def _on_show() -> None:
            if not isValid(self):
                return
            if not state["open"]:
                state["open"] = True
                self._on_menu_about_to_show()

        def _on_close() -> None:
            if not isValid(self):
                return
            for m in tracked:
                self._hovered_menus.discard(id(m))
                self._menu_requested_pos.pop(id(m), None)
                if m in self._tracked_menus:
                    self._tracked_menus.remove(m)
                for wh_id, mapped_m in list(self._menu_window_map.items()):
                    if mapped_m is m:
                        self._menu_window_map.pop(wh_id, None)
            if not self._tracked_menus:
                if isValid(self._menu_away_timer):
                    self._menu_away_timer.stop()
                if isValid(self._menu_grace_timer):
                    self._menu_grace_timer.stop()
                if self._popup_source_widget is source_widget:
                    self._popup_source_widget = None
            if state["open"]:
                state["open"] = False
                self._on_menu_about_to_hide()

        menu.aboutToShow.connect(_on_show)
        menu.aboutToHide.connect(_on_close)
        menu.destroyed.connect(_on_close)
        # O cartão visível começa após a margem de tolerância: compensa para alinhar ao ícone
        tol = self.POPUP_HOVER_TOLERANCE_PX
        popup_pos = global_pos - QPoint(tol, tol)
        if self._use_layer_shell:
            menu_sz = menu.sizeHint()
            if self.width() >= menu_sz.width():
                clamped_x = max(0, min(popup_pos.x(), self.width() - menu_sz.width()))
            else:
                clamped_x = (
                    0
                    if self._trigger_edge == "TopLeft"
                    else (self.width() - menu_sz.width())
                )
            popup_pos.setX(clamped_x)
            screen = self.screen() or QGuiApplication.primaryScreen()
            if screen is not None:
                max_y = screen.availableGeometry().height() - self.TOP_OFFSET - menu_sz.height()
                if popup_pos.y() > max_y:
                    popup_pos.setY(max(-self.TOP_OFFSET, max_y))
            self._menu_requested_pos[id(menu)] = QPoint(popup_pos)
        menu.popup(popup_pos)
        self._install_menu_window_filter(menu)

    def _on_menu_about_to_show(self) -> None:
        self._active_popups += 1
        self.menu_opened.emit()

    def _on_menu_about_to_hide(self) -> None:
        self._active_popups = max(0, self._active_popups - 1)
        if self._active_popups == 0:
            self._popup_closed_at = time.monotonic()
            self._debug_menu(
                f"menu_closed sidebar_inside={self._window_pointer_inside} visible={self._is_visible}"
            )
            self.menu_closed.emit()

    @staticmethod
    def _format_balance_text(val: int) -> str:
        if abs(val) < 3:
            return "Balanço: Centro"
        if val < 0:
            return f"Balanço: L {abs(val)}%"
        return f"Balanço: R {val}%"

    def show_output_menu(
        self,
        sinks: list[dict[str, Any]],
        master_muted: bool,
        balance: float,
        mono_enabled: bool,
        global_pos: QPoint,
    ) -> None:
        """Abre menu de contexto da saída de áudio (sinks, balanço, mono/estéreo e mute)."""
        menu = self._build_context_menu()
        header = menu.addAction("Saída de Áudio")
        header.setEnabled(False)
        menu.addSeparator()

        if sinks:
            for sink in sinks:
                desc = str(sink.get("description") or sink.get("name") or "Desconhecido")
                name = str(sink.get("name") or "")
                action = QAction(desc, menu)
                action.setCheckable(True)
                action.setChecked(bool(sink.get("is_default")))
                action.triggered.connect(lambda _chk=False, n=name: self.sink_selected.emit(n))
                menu.addAction(action)
        else:
            empty = menu.addAction("Nenhuma saída detectada")
            empty.setEnabled(False)

        menu.addSeparator()

        # Controle inline de Balanço L/R (clique no título centraliza em 0)
        bal_container = QWidget(menu)
        bal_layout = QVBoxLayout(bal_container)
        bal_layout.setContentsMargins(12, 6, 12, 6)
        bal_layout.setSpacing(4)

        init_val = max(-100, min(100, round(float(balance) * 100)))

        bal_header = QHBoxLayout()
        bal_header.setContentsMargins(0, 0, 0, 0)
        lbl_l = QLabel("L")
        lbl_l.setStyleSheet("color: #a6adc8; font-size: 11px; font-weight: bold;")
        lbl_center = ClickableIcon()
        lbl_center.setText(self._format_balance_text(init_val))
        lbl_center.setStyleSheet("color: #cdd6f4; font-size: 11px;")
        lbl_r = QLabel("R")
        lbl_r.setStyleSheet("color: #a6adc8; font-size: 11px; font-weight: bold;")
        bal_header.addWidget(lbl_l)
        bal_header.addStretch()
        bal_header.addWidget(lbl_center)
        bal_header.addStretch()
        bal_header.addWidget(lbl_r)
        bal_layout.addLayout(bal_header)

        bal_slider = QSlider(Qt.Orientation.Horizontal, bal_container)
        bal_slider.setObjectName("balanceMenuSlider")
        bal_slider.setRange(-100, 100)
        bal_slider.setSingleStep(5)
        bal_slider.setValue(init_val)
        bal_slider.setFixedWidth(180)
        bal_slider.setCursor(Qt.CursorShape.PointingHandCursor)
        bal_slider.setStyleSheet(
            f"""
            QSlider::groove:horizontal {{
                background: #313244;
                height: 5px;
                border-radius: 2px;
            }}
            QSlider::handle:horizontal {{
                background: {self._primary_color};
                width: 12px;
                height: 12px;
                margin: -4px 0;
                border-radius: 6px;
            }}
            """
        )

        def _on_bal_changed(val: int) -> None:
            lbl_center.setText(self._format_balance_text(val))
            self.balance_changed.emit(val / 100.0)

        bal_slider.valueChanged.connect(_on_bal_changed)
        lbl_center.leftClicked.connect(lambda: bal_slider.setValue(0))
        bal_layout.addWidget(bal_slider)

        bal_action = QWidgetAction(menu)
        bal_action.setDefaultWidget(bal_container)
        menu.addAction(bal_action)

        act_mono = QAction("Áudio Mono (Downmix)", menu)
        act_mono.setCheckable(True)
        act_mono.setChecked(bool(mono_enabled))
        act_mono.triggered.connect(lambda checked=False: self.mono_toggled.emit(bool(checked)))
        menu.addAction(act_mono)

        menu.addSeparator()
        act_mute_out = menu.addAction("Desmutar Saída Master" if master_muted else "Mutar Saída Master")
        act_mute_out.triggered.connect(self.master_mute_requested.emit)

        self._popup_menu(menu, global_pos)

    MIC_GAIN_STEP: int = 5
    MIC_GAIN_MAX: int = 150

    def show_mic_menu(
        self,
        sources: list[dict[str, Any]],
        mic_muted: bool,
        global_pos: QPoint,
        mic_volume: int = 100,
    ) -> None:
        """Abre menu de contexto com seleção direta de entrada (microfone) e ajuste de ganho."""
        menu = self._build_context_menu()
        header = menu.addAction("Entrada (Microfone)")
        header.setEnabled(False)
        menu.addSeparator()

        if sources:
            for src in sources:
                desc = str(src.get("description") or src.get("name") or "Desconhecido")
                name = str(src.get("name") or "")
                action = QAction(desc, menu)
                action.setCheckable(True)
                action.setChecked(bool(src.get("is_default")))
                action.triggered.connect(lambda _chk=False, n=name: self.source_selected.emit(n))
                menu.addAction(action)
        else:
            empty = menu.addAction("Nenhum microfone detectado")
            empty.setEnabled(False)

        menu.addSeparator()

        # Controle inline de ganho (- / +) no estilo Subtle Menu
        gain_state = {"vol": max(0, min(self.MIC_GAIN_MAX, int(mic_volume)))}
        gain_container = QWidget(menu)
        gain_layout = QHBoxLayout(gain_container)
        gain_layout.setContentsMargins(12, 4, 12, 4)
        gain_layout.setSpacing(6)

        btn_style = f"""
            QPushButton {{
                background-color: #313244;
                color: #cdd6f4;
                border: 1px solid #45475a;
                border-radius: 6px;
                font-size: 13px;
                font-weight: bold;
                padding: 0px;
            }}
            QPushButton:hover {{
                background-color: #45475a;
                color: {self._primary_color};
                border-color: {self._primary_color};
            }}
        """

        btn_minus = QPushButton("−", gain_container)
        btn_minus.setObjectName("micGainMinus")
        btn_minus.setFixedSize(24, 22)
        btn_minus.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_minus.setStyleSheet(btn_style)

        lbl_gain = QLabel(f"Ganho: {gain_state['vol']}%", gain_container)
        lbl_gain.setObjectName("micGainLabel")
        lbl_gain.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_gain.setMinimumWidth(84)
        lbl_gain.setStyleSheet("color: #cdd6f4; font-size: 11px;")

        btn_plus = QPushButton("+", gain_container)
        btn_plus.setObjectName("micGainPlus")
        btn_plus.setFixedSize(24, 22)
        btn_plus.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_plus.setStyleSheet(btn_style)

        def _adjust(delta: int) -> None:
            new_vol = max(0, min(self.MIC_GAIN_MAX, gain_state["vol"] + delta))
            gain_state["vol"] = new_vol
            lbl_gain.setText(f"Ganho: {new_vol}%")
            self.mic_gain_adjusted.emit(delta)

        btn_minus.clicked.connect(lambda: _adjust(-self.MIC_GAIN_STEP))
        btn_plus.clicked.connect(lambda: _adjust(self.MIC_GAIN_STEP))

        gain_layout.addWidget(btn_minus)
        gain_layout.addWidget(lbl_gain, 1)
        gain_layout.addWidget(btn_plus)

        gain_action = QWidgetAction(menu)
        gain_action.setDefaultWidget(gain_container)
        menu.addAction(gain_action)

        menu.addSeparator()
        act_mute_mic = menu.addAction("Desmutar Microfone" if mic_muted else "Mutar Microfone")
        act_mute_mic.triggered.connect(self.mic_mute_requested.emit)

        self._popup_menu(menu, global_pos)

    def show_player_menu(self, players: list[dict[str, Any]], global_pos: QPoint) -> None:
        """Abre menu de contexto com seleção direta do player MPRIS ativo."""
        menu = self._build_context_menu()
        header = menu.addAction("Players MPRIS")
        header.setEnabled(False)
        menu.addSeparator()

        if players:
            for p in players:
                identity = str(p.get("identity") or "Player")
                status = str(p.get("status") or "")
                service = str(p.get("service") or "")
                suffix = " (▶)" if status == "Playing" else " (⏸)" if status == "Paused" else ""
                action = QAction(f"{identity}{suffix}", menu)
                action.setCheckable(True)
                action.setChecked(bool(p.get("is_active")))
                action.triggered.connect(lambda _chk=False, s=service: self.player_selected.emit(s))
                menu.addAction(action)
        else:
            empty = menu.addAction("Nenhum player ativo")
            empty.setEnabled(False)

        self._popup_menu(menu, global_pos)

    @Slot(bool)
    def on_mic_mute_changed(self, muted: bool) -> None:
        """Atualiza o visual do botão do Mic quando o estado de mute mudar.

        Mutado  → ativo com ícone muted + opacidade 0.4
        Ativo   → ícone normal + opacidade 1.0
        """
        if muted:
            svg_name  = "mic_muted.svg"
            icon_name = "microphone-sensitivity-muted"
            fallback  = "audio-input-microphone-muted"
            opacity   = 0.4
        else:
            svg_name  = "mic.svg"
            icon_name = "microphone-sensitivity-high"
            fallback  = "audio-input-microphone"
            opacity   = 1.0

        px = self._load_global_icon(svg_name, icon_name, fallback)
        if not px.isNull():
            self._mic_icon.setPixmap(px)

        from PySide6.QtWidgets import QGraphicsOpacityEffect
        effect = self._mic_icon.graphicsEffect()
        if not isinstance(effect, QGraphicsOpacityEffect):
            effect = QGraphicsOpacityEffect(self._mic_icon)
            self._mic_icon.setGraphicsEffect(effect)
        effect.setOpacity(opacity)
        self._mic_icon.update()
        self._mic_icon.repaint()

    def resizeEvent(self, event) -> None:  # noqa: N802
        """Reancora a borda direita quando o layout expande dinamicamente.

        Só age quando o painel está visível e a animação não está rodando,
        evitando conflito com os setGeometry() frame-a-frame da QPropertyAnimation.
        """
        super().resizeEvent(event)
        if not getattr(self, '_is_visible', False):
            return
        if hasattr(self, '_animation') and self._animation.state() == self._animation.State.Running:
            return
        self._reanchor_edge()

    def event(self, event: QEvent) -> bool:  # noqa: N802
        if (
            event.type() in (
                QEvent.Type.HoverMove,
                QEvent.Type.MouseButtonPress,
                QEvent.Type.MouseButtonRelease,
                QEvent.Type.Wheel,
            )
            and self._is_visible
            and not self._tracked_menus
        ):
            self._window_pointer_inside = True
            self._menu_away_timer.stop()
            if self._active_popups == 0 or event.type() in (
                QEvent.Type.MouseButtonPress,
                QEvent.Type.MouseButtonRelease,
            ):
                self.mouse_entered.emit()
        return super().event(event)

    def enterEvent(self, event: QEnterEvent) -> None:  # noqa: N802
        # Ignora Enter sintético disparado pelo Wayland/Qt logo após fechar um popup,
        # exceto quando o QWindow nativo confirmou que o ponteiro está dentro.
        if self._window_pointer_inside or (time.monotonic() - self._popup_closed_at) >= 0.15:
            self.mouse_entered.emit()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802
        self._window_pointer_inside = False
        if self._tracked_menus:
            self._schedule_menu_away_check()
        if self._active_popups == 0:
            self.mouse_left.emit()
        super().leaveEvent(event)

