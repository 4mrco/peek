"""Peeklet E — Inibidor de Suspensão (org.freedesktop.PowerManagement.Inhibit)."""

from __future__ import annotations

import json
import subprocess
import time

from PySide6.QtCore import Q_ARG, QMetaObject, QRect, QTimer, Qt
from PySide6.QtDBus import QDBusConnection, QDBusInterface
from PySide6.QtWidgets import QLabel, QWidget

from core.plugins.base import BasePlugin, PluginContext, PluginDescriptor
from shiboken6 import isValid
from ui.components.clickable_icon import PluginIcon

_INHIBIT_SERVICE = "org.freedesktop.PowerManagement.Inhibit"
_INHIBIT_PATH = "/org/freedesktop/PowerManagement/Inhibit"
_INHIBIT_IFACE = "org.freedesktop.PowerManagement.Inhibit"


def parse_login1_inhibitors(raw_json: str) -> list[tuple[str, str, str]]:
    """Extrai (who, what, mode) de busctl ListInhibitors --json=short."""
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError:
        return []
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        return []
    rows = data[0] if isinstance(data[0], list) else []
    result: list[tuple[str, str, str]] = []
    for row in rows:
        if isinstance(row, list) and len(row) >= 4:
            what, who, _why, mode = str(row[0]), str(row[1]), str(row[2]), str(row[3])
            result.append((who, what, mode))
    return result


class SleepInhibitorPlugin(BasePlugin):
    """Controla inibição temporária ou indefinida de suspensão de forma independente."""

    def __init__(self, descriptor: PluginDescriptor, ctx: PluginContext) -> None:
        super().__init__(descriptor, ctx)
        self._icon: PluginIcon | None = None
        self._cookie: int | None = None
        self._expires_at: float | None = None

        self._timer = QTimer(ctx.qt_parent)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._uninhibit)

    def create_icon(self, parent: QWidget) -> PluginIcon:
        icon = PluginIcon(parent)
        icon.set_icon_source(self.descriptor.icon, fallback="preferences-desktop-screensaver")
        self._icon = icon
        return icon

    def _iface(self) -> QDBusInterface:
        return QDBusInterface(
            _INHIBIT_SERVICE,
            _INHIBIT_PATH,
            _INHIBIT_IFACE,
            QDBusConnection.sessionBus(),
        )

    def _inhibit(self, minutes: int | None = None) -> None:
        self._uninhibit()
        iface = self._iface()
        if not iface.isValid():
            return
        reason = "Inibição ativa pelo PEEK" if minutes is None else f"PEEK ({minutes} min)"
        reply = iface.call("Inhibit", "PEEK", reason)
        args = reply.arguments()
        if not args:
            return
        self._cookie = int(args[0])
        if minutes is not None and minutes > 0:
            self._expires_at = time.monotonic() + minutes * 60.0
            self._timer.start(minutes * 60 * 1000)
        else:
            self._expires_at = None
        self._update_icon_state()

    def _uninhibit(self) -> None:
        if isValid(self._timer):
            self._timer.stop()
        self._expires_at = None
        if self._cookie is not None:
            iface = self._iface()
            if iface.isValid():
                QMetaObject.invokeMethod(
                    iface,
                    "UnInhibit",
                    Qt.ConnectionType.DirectConnection,
                    Q_ARG("uint", self._cookie),
                )
            self._cookie = None
        self._update_icon_state()

    def _update_icon_state(self) -> None:
        if self._icon is not None:
            self._icon.set_active_state(self._cookie is not None, self.ctx.accent_color)

    def _status_text(self) -> str:
        if self._cookie is None:
            return "Caffeine: Inativo"
        if self._expires_at is None:
            return "Caffeine: Ativo (indefinido)"
        rem_min = max(1, int((self._expires_at - time.monotonic() + 59) // 60))
        return f"Caffeine: Ativo (restam {rem_min} min)"

    def on_accent_color_changed(self, accent_color: str) -> None:
        if self._icon is not None and self._cookie is not None:
            self._icon.set_active_state(True, accent_color)

    def on_hover_enter(self, anchor_rect: QRect) -> None:
        lbl = QLabel(self._status_text())
        lbl.setStyleSheet("color: #cdd6f4; font-size: 11px;")
        self.ctx.show_hover_popup(lbl, anchor_rect)

    def on_left_click(self, anchor_rect: QRect) -> None:
        if self._cookie is not None:
            self._uninhibit()
        else:
            self._inhibit(None)

    def on_right_click(self, anchor_rect: QRect) -> None:
        menu = self.ctx.build_menu()
        header = menu.addAction(self._status_text())
        header.setEnabled(False)
        menu.addSeparator()

        act_indef = menu.addAction("Manter ligado (Indefinido)")
        act_indef.triggered.connect(lambda: self._inhibit(None))

        for mins, label in ((15, "15 minutos"), (30, "30 minutos"), (60, "1 hora"), (120, "2 horas")):
            act = menu.addAction(f"Manter ligado por {label}")
            act.triggered.connect(lambda _chk=False, m=mins: self._inhibit(m))

        if self._cookie is not None:
            menu.addSeparator()
            act_off = menu.addAction("Desativar inibição")
            act_off.triggered.connect(self._uninhibit)

        # Inibidores ativos do sistema (org.freedesktop.login1.ListInhibitors)
        try:
            res = subprocess.run(
                [
                    "busctl",
                    "--system",
                    "call",
                    "org.freedesktop.login1",
                    "/org/freedesktop/login1",
                    "org.freedesktop.login1.Manager",
                    "ListInhibitors",
                    "--json=short",
                ],
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            inhibitors = parse_login1_inhibitors(res.stdout) if res.returncode == 0 else []
        except (FileNotFoundError, subprocess.TimeoutExpired):
            inhibitors = []

        if inhibitors:
            menu.addSeparator()
            sub = menu.addMenu(f"Inibidores do Sistema ({len(inhibitors)})")
            sub.setStyleSheet(menu.styleSheet())
            for who, what, mode in inhibitors[:10]:
                item = sub.addAction(f"{who} [{mode}: {what[:24]}]")
                item.setEnabled(False)

        pos = anchor_rect.bottomLeft()
        pos.setY(pos.y() + 4)
        self.ctx.popup_menu(menu, pos)

    def teardown(self) -> None:
        self._uninhibit()
        if isValid(self._timer):
            self._timer.deleteLater()
        self._icon = None
