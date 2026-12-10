"""Peeklet C — Controle de Tela (org.kde.ScreenBrightness + kscreen-doctor)."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import Q_ARG, QMetaObject, QProcess, QRect, Qt
from PySide6.QtDBus import QDBusConnection, QDBusInterface, QDBusMessage
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QSlider,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from core.plugins.base import BasePlugin, PluginContext, PluginDescriptor
from ui.components.clickable_icon import PluginIcon

_SB_SERVICE = "org.kde.ScreenBrightness"
_SB_PATH = "/org/kde/ScreenBrightness"
_SB_IFACE = "org.kde.ScreenBrightness"
_SB_DISPLAY_IFACE = "org.kde.ScreenBrightness.Display"


@dataclass
class DisplayBrightnessInfo:
    dbus_name: str
    label: str
    brightness: int
    max_brightness: int
    is_internal: bool

    @property
    def percent(self) -> int:
        if self.max_brightness <= 0:
            return 0
        return max(0, min(100, round((self.brightness / self.max_brightness) * 100)))


def parse_kscreen_outputs(raw_json: str) -> list[dict[str, Any]]:
    """Extrai saídas conectadas do JSON de kscreen-doctor -j."""
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return []
    outputs = data.get("outputs")
    if not isinstance(outputs, list):
        return []
    result: list[dict[str, Any]] = []
    for out in outputs:
        if not isinstance(out, dict) or not out.get("connected"):
            continue
        result.append(
            {
                "name": str(out.get("name") or ""),
                "enabled": bool(out.get("enabled")),
                "scale": float(out.get("scale") or 1.0),
                "currentModeId": str(out.get("currentModeId") or ""),
                "modes": out.get("modes") if isinstance(out.get("modes"), list) else [],
            }
        )
    return result


class BrightnessBackend:
    """Leitura e escrita nativa de brilho via org.kde.ScreenBrightness (com fallback sysfs)."""

    @staticmethod
    def _get_prop(service: str, path: str, iface: str, prop: str) -> Any:
        bus = QDBusConnection.sessionBus()
        msg = QDBusMessage.createMethodCall(
            service, path, "org.freedesktop.DBus.Properties", "Get"
        )
        msg.setArguments([iface, prop])
        reply = bus.call(msg)
        args = reply.arguments()
        if not args:
            return None
        val = args[0]
        return val.variant() if hasattr(val, "variant") else val

    def list_displays(self) -> list[DisplayBrightnessInfo]:
        names = self._get_prop(_SB_SERVICE, _SB_PATH, _SB_IFACE, "DisplaysDBusNames")
        if isinstance(names, list) and names:
            displays: list[DisplayBrightnessInfo] = []
            for dname in names:
                dpath = f"{_SB_PATH}/{dname}"
                label = str(self._get_prop(_SB_SERVICE, dpath, _SB_DISPLAY_IFACE, "Label") or dname)
                cur = int(self._get_prop(_SB_SERVICE, dpath, _SB_DISPLAY_IFACE, "Brightness") or 0)
                mx = int(self._get_prop(_SB_SERVICE, dpath, _SB_DISPLAY_IFACE, "MaxBrightness") or 100)
                internal = bool(self._get_prop(_SB_SERVICE, dpath, _SB_DISPLAY_IFACE, "IsInternal"))
                displays.append(
                    DisplayBrightnessInfo(
                        dbus_name=str(dname),
                        label=label,
                        brightness=cur,
                        max_brightness=max(1, mx),
                        is_internal=internal,
                    )
                )
            return displays

        # Fallback sysfs (/sys/class/backlight/*)
        bl_root = Path("/sys/class/backlight")
        if bl_root.is_dir():
            for bl in sorted(bl_root.iterdir()):
                try:
                    cur = int((bl / "brightness").read_text(encoding="utf-8").strip())
                    mx = int((bl / "max_brightness").read_text(encoding="utf-8").strip())
                    return [
                        DisplayBrightnessInfo(
                            dbus_name=f"sysfs:{bl.name}",
                            label=bl.name,
                            brightness=cur,
                            max_brightness=max(1, mx),
                            is_internal=True,
                        )
                    ]
                except OSError:
                    continue
        return []

    def set_percent(self, display: DisplayBrightnessInfo, percent: int) -> None:
        pct = max(1 if display.is_internal else 0, min(100, int(percent)))
        target = round((pct / 100.0) * display.max_brightness)
        if display.dbus_name.startswith("sysfs:"):
            bl_name = display.dbus_name.split(":", 1)[1]
            try:
                (Path("/sys/class/backlight") / bl_name / "brightness").write_text(
                    str(target), encoding="utf-8"
                )
            except OSError:
                pass
            return

        iface = QDBusInterface(
            _SB_SERVICE,
            f"{_SB_PATH}/{display.dbus_name}",
            _SB_DISPLAY_IFACE,
            QDBusConnection.sessionBus(),
        )
        if iface.isValid():
            # Flags=0 (uint32) via Q_ARG("uint", 0) evita erro de assinatura 'i' no PySide6
            QMetaObject.invokeMethod(
                iface,
                "SetBrightness",
                Qt.ConnectionType.DirectConnection,
                Q_ARG(int, target),
                Q_ARG("uint", 0),
            )


class DisplayControlPlugin(BasePlugin):
    """Controle de brilho no hover/wheel e modos/escala via kscreen-doctor."""

    def __init__(self, descriptor: PluginDescriptor, ctx: PluginContext) -> None:
        super().__init__(descriptor, ctx)
        self._icon: PluginIcon | None = None
        self._backend = BrightnessBackend()
        self._hover_slider: QSlider | None = None
        self._hover_pct_lbl: QLabel | None = None
        self._hover_display: DisplayBrightnessInfo | None = None

    def create_icon(self, parent: QWidget) -> PluginIcon:
        icon = PluginIcon(parent)
        icon.set_icon_source(self.descriptor.icon, fallback="video-display")
        self._icon = icon
        return icon

    def _primary_display(self) -> DisplayBrightnessInfo | None:
        displays = self._backend.list_displays()
        if not displays:
            return None
        for d in displays:
            if d.is_internal:
                return d
        return displays[0]

    def on_hover_enter(self, anchor_rect: QRect) -> None:
        display = self._primary_display()
        self._hover_display = display

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(6)

        if display is None:
            lbl = QLabel("Brilho\nindisponível")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setStyleSheet("color: #a6adc8; font-size: 11px;")
            layout.addWidget(lbl)
            self.ctx.show_hover_popup(container, anchor_rect, animate_expand=True)
            return

        accent = self.ctx.accent_color
        pct = display.percent

        pct_lbl = QLabel(f"{pct}%")
        pct_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pct_lbl.setStyleSheet("color: #cdd6f4; font-size: 11px; font-weight: bold;")
        layout.addWidget(pct_lbl)
        self._hover_pct_lbl = pct_lbl

        slider = QSlider(Qt.Orientation.Vertical)
        slider.setRange(1 if display.is_internal else 0, 100)
        slider.setValue(pct)
        slider.setFixedSize(26, 110)
        slider.setCursor(Qt.CursorShape.PointingHandCursor)
        slider.setStyleSheet(
            f"""
            QSlider::groove:vertical {{
                background: #313244;
                width: 6px;
                border-radius: 3px;
            }}
            QSlider::sub-page:vertical {{
                background: #313244;
                border-radius: 3px;
            }}
            QSlider::add-page:vertical {{
                background: {accent};
                border-radius: 3px;
            }}
            QSlider::handle:vertical {{
                background: #cdd6f4;
                height: 12px;
                width: 12px;
                margin: 0 -3px;
                border-radius: 6px;
            }}
            """
        )

        def _on_val(val: int) -> None:
            pct_lbl.setText(f"{val}%")
            self._backend.set_percent(display, val)

        slider.valueChanged.connect(_on_val)
        layout.addWidget(slider, 0, Qt.AlignmentFlag.AlignHCenter)
        self._hover_slider = slider

        popup = self.ctx.show_hover_popup(container, anchor_rect, animate_expand=True)
        if popup is not None:
            popup.wheel_scrolled.connect(lambda dy: self.on_wheel(dy, anchor_rect))

    def on_hover_leave(self) -> None:
        self._hover_slider = None
        self._hover_pct_lbl = None
        self._hover_display = None

    def on_wheel(self, delta_y: int, anchor_rect: QRect) -> None:
        display = self._hover_display or self._primary_display()
        if display is None:
            return
        step = 5 if delta_y > 0 else -5
        new_pct = max(1 if display.is_internal else 0, min(100, display.percent + step))
        self._backend.set_percent(display, new_pct)
        display.brightness = round((new_pct / 100.0) * display.max_brightness)
        if self._hover_slider is not None:
            self._hover_slider.blockSignals(True)
            self._hover_slider.setValue(new_pct)
            self._hover_slider.blockSignals(False)
        if self._hover_pct_lbl is not None:
            self._hover_pct_lbl.setText(f"{new_pct}%")

    def on_left_click(self, anchor_rect: QRect) -> None:
        self._open_display_menu(anchor_rect)

    def on_right_click(self, anchor_rect: QRect) -> None:
        self._open_display_menu(anchor_rect)

    def _open_display_menu(self, anchor_rect: QRect) -> None:
        menu = self.ctx.build_menu()
        header = menu.addAction("Controle de Tela")
        header.setEnabled(False)
        menu.addSeparator()

        displays = self._backend.list_displays()
        accent = self.ctx.accent_color
        for disp in displays:
            box = QWidget(menu)
            bl = QVBoxLayout(box)
            bl.setContentsMargins(12, 4, 12, 4)
            bl.setSpacing(4)

            top = QHBoxLayout()
            name_lbl = QLabel(disp.label)
            name_lbl.setStyleSheet("color: #cdd6f4; font-size: 11px; font-weight: bold;")
            val_lbl = QLabel(f"{disp.percent}%")
            val_lbl.setStyleSheet("color: #a6adc8; font-size: 11px;")
            top.addWidget(name_lbl)
            top.addStretch()
            top.addWidget(val_lbl)
            bl.addLayout(top)

            sl = QSlider(Qt.Orientation.Horizontal, box)
            sl.setRange(1 if disp.is_internal else 0, 100)
            sl.setValue(disp.percent)
            sl.setFixedWidth(180)
            sl.setCursor(Qt.CursorShape.PointingHandCursor)
            sl.setStyleSheet(
                f"""
                QSlider::groove:horizontal {{ background: #313244; height: 5px; border-radius: 2px; }}
                QSlider::sub-page:horizontal {{ background: {accent}; border-radius: 2px; }}
                QSlider::handle:horizontal {{ background: #cdd6f4; width: 12px; height: 12px; margin: -4px 0; border-radius: 6px; }}
                """
            )
            sl.valueChanged.connect(
                lambda v, d=disp, vl=val_lbl: (
                    vl.setText(f"{v}%"),
                    self._backend.set_percent(d, v),
                )
            )
            bl.addWidget(sl)
            act = QWidgetAction(menu)
            act.setDefaultWidget(box)
            menu.addAction(act)

        try:
            res = subprocess.run(
                ["kscreen-doctor", "-j"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            outputs = parse_kscreen_outputs(res.stdout) if res.returncode == 0 else []
        except (FileNotFoundError, subprocess.TimeoutExpired):
            outputs = []

        if outputs:
            menu.addSeparator()
            enabled_count = sum(1 for o in outputs if o["enabled"])
            for out in outputs:
                sub = menu.addMenu(f"{out['name']} ({'Ativo' if out['enabled'] else 'Inativo'})")
                sub.setStyleSheet(menu.styleSheet())

                modes_menu = sub.addMenu("Resolução & Hz")
                modes_menu.setStyleSheet(menu.styleSheet())
                seen_labels: set[str] = set()
                for mode in out["modes"][:12]:
                    sz = mode.get("size") or {}
                    w, h = sz.get("width"), sz.get("height")
                    hz = round(float(mode.get("refreshRate") or 0))
                    mid = str(mode.get("id") or "")
                    if not (w and h and mid):
                        continue
                    label = f"{w}×{h} @ {hz}Hz"
                    if label in seen_labels:
                        continue
                    seen_labels.add(label)
                    m_act = modes_menu.addAction(label)
                    m_act.setCheckable(True)
                    m_act.setChecked(mid == out["currentModeId"])
                    m_act.triggered.connect(
                        lambda _chk=False, oname=out["name"], m=mid: self._run_kscreen(
                            [f"output.{oname}.mode.{m}"]
                        )
                    )

                scale_menu = sub.addMenu("Escala")
                scale_menu.setStyleSheet(menu.styleSheet())
                for sc in (1.0, 1.25, 1.5, 1.75, 2.0):
                    s_act = scale_menu.addAction(f"{int(sc * 100)}%")
                    s_act.setCheckable(True)
                    s_act.setChecked(abs(out["scale"] - sc) < 0.03)
                    s_act.triggered.connect(
                        lambda _chk=False, oname=out["name"], s=sc: self._run_kscreen(
                            [f"output.{oname}.scale.{s}"]
                        )
                    )

                toggle_act = sub.addAction("Desativar" if out["enabled"] else "Ativar")
                toggle_act.setEnabled(not out["enabled"] or enabled_count > 1)
                cmd = f"output.{out['name']}.{'disable' if out['enabled'] else 'enable'}"
                toggle_act.triggered.connect(lambda _chk=False, c=cmd: self._run_kscreen([c]))

        pos = anchor_rect.bottomLeft()
        pos.setY(pos.y() + 4)
        self.ctx.popup_menu(menu, pos)

    @staticmethod
    def _run_kscreen(args: list[str]) -> None:
        QProcess.startDetached("kscreen-doctor", args)

    def on_overlay_hidden(self) -> None:
        self.on_hover_leave()

    def teardown(self) -> None:
        self.on_hover_leave()
        self._icon = None
