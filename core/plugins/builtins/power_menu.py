"""Peeklet D — Energia (Lock, DPMS off, Suspender, Reiniciar, Desligar e Agendamento)."""

from __future__ import annotations

import time

from PySide6.QtCore import QProcess, QRect, QSize, QTimer, Qt
from PySide6.QtDBus import QDBusConnection, QDBusInterface
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from core.plugins.base import BasePlugin, PluginContext, PluginDescriptor
from shiboken6 import isValid
from ui.components.clickable_icon import PluginIcon


class PowerMenuPlugin(BasePlugin):
    """Menu de energia independente do Inibidor de Suspensão."""

    def __init__(self, descriptor: PluginDescriptor, ctx: PluginContext) -> None:
        super().__init__(descriptor, ctx)
        self._icon: PluginIcon | None = None
        self._scheduled_action: str | None = None
        self._scheduled_at: float | None = None

        self._sched_timer = QTimer(ctx.qt_parent)
        self._sched_timer.setSingleShot(True)
        self._sched_timer.timeout.connect(self._execute_scheduled)

    def create_icon(self, parent: QWidget) -> PluginIcon:
        icon = PluginIcon(parent)
        icon.set_icon_source(self.descriptor.icon, fallback="system-shutdown")
        self._icon = icon
        return icon

    @staticmethod
    def _lock_screen() -> None:
        iface = QDBusInterface(
            "org.freedesktop.ScreenSaver",
            "/ScreenSaver",
            "org.freedesktop.ScreenSaver",
            QDBusConnection.sessionBus(),
        )
        if iface.isValid():
            iface.call("Lock")

    @staticmethod
    def _dpms_off() -> None:
        # Pequeno atraso anti-wake para evitar que o próprio clique reative o monitor
        QTimer.singleShot(500, lambda: QProcess.startDetached("kscreen-doctor", ["--dpms", "off"]))

    @staticmethod
    def _login1_call(method: str) -> None:
        iface = QDBusInterface(
            "org.freedesktop.login1",
            "/org/freedesktop/login1",
            "org.freedesktop.login1.Manager",
            QDBusConnection.systemBus(),
        )
        if iface.isValid():
            iface.call(method, True)

    def _schedule(self, action_method: str, label: str, minutes: int) -> None:
        self._cancel_schedule()
        self._scheduled_action = action_method
        self._scheduled_at = time.monotonic() + minutes * 60.0
        self._sched_timer.start(minutes * 60 * 1000)
        if self._icon is not None:
            self._icon.set_active_state(True, self.ctx.accent_color)

    def _cancel_schedule(self) -> None:
        if isValid(self._sched_timer):
            self._sched_timer.stop()
        self._scheduled_action = None
        self._scheduled_at = None
        if self._icon is not None:
            self._icon.set_active_state(False, self.ctx.accent_color)

    def _execute_scheduled(self) -> None:
        method = self._scheduled_action
        self._cancel_schedule()
        if method:
            self._login1_call(method)

    def _status_text(self) -> str:
        if self._scheduled_action and self._scheduled_at is not None:
            rem = max(1, int((self._scheduled_at - time.monotonic() + 59) // 60))
            name = "Suspender" if self._scheduled_action == "Suspend" else "Desligar"
            return f"Agendado: {name} em {rem} min"
        return "Energia — clique para opções"

    def on_accent_color_changed(self, accent_color: str) -> None:
        if self._icon is not None and self._scheduled_action is not None:
            self._icon.set_active_state(True, accent_color)

    def on_hover_enter(self, anchor_rect: QRect) -> None:
        lbl = QLabel(self._status_text())
        lbl.setStyleSheet("color: #cdd6f4; font-size: 11px;")
        self.ctx.show_hover_popup(lbl, anchor_rect)

    def on_left_click(self, anchor_rect: QRect) -> None:
        self._open_menu(anchor_rect)

    def on_right_click(self, anchor_rect: QRect) -> None:
        self._open_menu(anchor_rect)

    def _open_menu(self, anchor_rect: QRect) -> None:
        menu = self.ctx.build_menu()
        header = menu.addAction("Energia")
        header.setEnabled(False)
        menu.addSeparator()

        act_lock = menu.addAction(QIcon.fromTheme("system-lock-screen"), "Bloquear Tela")
        act_lock.triggered.connect(self._lock_screen)

        act_dpms = menu.addAction(
            QIcon.fromTheme("preferences-desktop-display"), "Desligar Tela (DPMS)"
        )
        act_dpms.triggered.connect(self._dpms_off)

        menu.addSeparator()

        # Barra compacta de ícones do sistema (Suspender, Reiniciar, Desligar) com confirmação em 2 cliques
        bar_box = QWidget(menu)
        bar_layout = QVBoxLayout(bar_box)
        bar_layout.setContentsMargins(10, 6, 10, 6)
        bar_layout.setSpacing(6)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(8)

        caption = QLabel("Suspender · Reiniciar · Desligar")
        caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        caption.setStyleSheet("color: #a6adc8; font-size: 11px;")

        armed_state: dict[str, str | None] = {"method": None}
        arm_timer = QTimer(menu)
        arm_timer.setSingleShot(True)
        arm_timer.setInterval(4000)

        buttons: dict[str, QPushButton] = {}
        base_btn_css = (
            "QPushButton { background-color: #313244; border: 1px solid #45475a; "
            "border-radius: 8px; padding: 4px; }"
            "QPushButton:hover { background-color: #45475a; }"
        )
        armed_btn_css = (
            "QPushButton { background-color: rgba(243, 139, 168, 0.20); "
            "border: 1px solid #f38ba8; border-radius: 8px; padding: 4px; }"
        )

        def _reset_arm() -> None:
            armed_state["method"] = None
            caption.setText("Suspender · Reiniciar · Desligar")
            caption.setStyleSheet("color: #a6adc8; font-size: 11px;")
            for b in buttons.values():
                b.setStyleSheet(base_btn_css)

        arm_timer.timeout.connect(_reset_arm)

        for title, icon_name, method in (
            ("Suspender", "system-suspend", "Suspend"),
            ("Reiniciar", "system-reboot", "Reboot"),
            ("Desligar", "system-shutdown", "PowerOff"),
        ):
            btn = QPushButton()
            btn.setFixedSize(40, 32)
            btn.setIconSize(QSize(18, 18))
            btn.setIcon(QIcon.fromTheme(icon_name))
            btn.setToolTip(title)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(base_btn_css)
            buttons[method] = btn

            def _on_power_btn(_chk: bool = False, m: str = method, t: str = title) -> None:
                if armed_state["method"] == m:
                    arm_timer.stop()
                    menu.close()
                    self._login1_call(m)
                else:
                    _reset_arm()
                    armed_state["method"] = m
                    buttons[m].setStyleSheet(armed_btn_css)
                    caption.setText(f"Clique novamente para {t}")
                    caption.setStyleSheet("color: #f38ba8; font-size: 11px; font-weight: bold;")
                    arm_timer.start()

            btn.clicked.connect(_on_power_btn)
            btn_row.addWidget(btn)

        bar_layout.addLayout(btn_row)
        bar_layout.addWidget(caption)

        bar_action = QWidgetAction(menu)
        bar_action.setDefaultWidget(bar_box)
        menu.addAction(bar_action)

        menu.addSeparator()
        sched_sub = menu.addMenu("Agendar Ação")
        sched_sub.setStyleSheet(menu.styleSheet())
        for action_label, method in (("Suspender", "Suspend"), ("Desligar", "PowerOff")):
            for mins in (15, 30, 60, 120):
                lbl = f"{action_label} em {mins} min" if mins < 60 else f"{action_label} em {mins // 60}h"
                act = sched_sub.addAction(lbl)
                act.triggered.connect(
                    lambda _chk=False, m=method, al=action_label, mn=mins: self._schedule(m, al, mn)
                )

        if self._scheduled_action is not None:
            act_cancel = menu.addAction(f"Cancelar ({self._status_text()})")
            act_cancel.triggered.connect(self._cancel_schedule)

        pos = anchor_rect.bottomLeft()
        pos.setY(pos.y() + 4)
        self.ctx.popup_menu(menu, pos)

    def teardown(self) -> None:
        self._cancel_schedule()
        if isValid(self._sched_timer):
            self._sched_timer.deleteLater()
        self._icon = None
