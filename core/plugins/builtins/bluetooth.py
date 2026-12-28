"""Peeklet F — Bluetooth (org.bluez via busctl, bateria e conexão rápida)."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QProcess, QRect
from PySide6.QtWidgets import QLabel, QWidget

from core.plugins.base import BasePlugin, PluginContext, PluginDescriptor
from ui.components.clickable_icon import PluginIcon


@dataclass
class BluetoothDeviceInfo:
    path: str
    name: str
    connected: bool
    paired: bool
    battery_pct: int | None


def _unwrap_variant(val: Any) -> Any:
    if isinstance(val, dict) and "data" in val and "type" in val:
        return val["data"]
    return val


def parse_bluez_objects(raw_json: str) -> tuple[str | None, bool, list[BluetoothDeviceInfo]]:
    """Extrai (adapter_path, powered, paired_devices) de GetManagedObjects --json=short."""
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError:
        return None, False, []
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        return None, False, []
    objects = data[0]
    if not isinstance(objects, dict):
        return None, False, []

    adapter_path: str | None = None
    powered = False
    devices: list[BluetoothDeviceInfo] = []

    for obj_path, ifaces in objects.items():
        if not isinstance(ifaces, dict):
            continue
        if "org.bluez.Adapter1" in ifaces and adapter_path is None:
            adapter_path = str(obj_path)
            props = ifaces["org.bluez.Adapter1"]
            if isinstance(props, dict):
                powered = bool(_unwrap_variant(props.get("Powered")))
        if "org.bluez.Device1" in ifaces:
            dprops = ifaces["org.bluez.Device1"]
            if not isinstance(dprops, dict):
                continue
            paired = bool(_unwrap_variant(dprops.get("Paired")))
            if not paired:
                continue
            name = str(
                _unwrap_variant(dprops.get("Alias"))
                or _unwrap_variant(dprops.get("Name"))
                or _unwrap_variant(dprops.get("Address"))
                or obj_path
            )
            connected = bool(_unwrap_variant(dprops.get("Connected")))
            bat_pct: int | None = None
            bat_iface = ifaces.get("org.bluez.Battery1")
            if isinstance(bat_iface, dict) and "Percentage" in bat_iface:
                raw_pct = _unwrap_variant(bat_iface.get("Percentage"))
                if isinstance(raw_pct, (int, float)):
                    bat_pct = int(raw_pct)
            devices.append(
                BluetoothDeviceInfo(
                    path=str(obj_path),
                    name=name,
                    connected=connected,
                    paired=paired,
                    battery_pct=bat_pct,
                )
            )

    devices.sort(key=lambda d: (not d.connected, d.name.lower()))
    return adapter_path, powered, devices


class BluetoothPlugin(BasePlugin):
    """Controle rápido de Bluetooth (ligar/desligar, dispositivos pareados e bateria)."""

    def __init__(self, descriptor: PluginDescriptor, ctx: PluginContext) -> None:
        super().__init__(descriptor, ctx)
        self._icon: PluginIcon | None = None
        self._powered: bool = False
        self._active_procs: set[QProcess] = set()
        self._torn_down: bool = False

    def create_icon(self, parent: QWidget) -> PluginIcon:
        icon = PluginIcon(parent)
        icon.set_icon_source(self.descriptor.icon, fallback="bluetooth")
        self._icon = icon
        return icon

    @staticmethod
    def _query_bluez() -> tuple[str | None, bool, list[BluetoothDeviceInfo]]:
        try:
            res = subprocess.run(
                [
                    "busctl",
                    "--system",
                    "call",
                    "org.bluez",
                    "/",
                    "org.freedesktop.DBus.ObjectManager",
                    "GetManagedObjects",
                    "--json=short",
                ],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if res.returncode == 0:
                return parse_bluez_objects(res.stdout)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass
        return None, False, []

    def on_overlay_shown(self) -> None:
        _adapter, powered, _devs = self._query_bluez()
        self._powered = powered
        if self._icon is not None:
            self._icon.set_active_state(powered, self.ctx.accent_color)
            self._icon.set_dimmed(not powered)

    def on_accent_color_changed(self, accent_color: str) -> None:
        if self._icon is not None and self._powered:
            self._icon.set_active_state(True, accent_color)

    def on_hover_enter(self, anchor_rect: QRect) -> None:
        _adapter, powered, devs = self._query_bluez()
        self._powered = powered
        if not powered:
            text = "Bluetooth: Desligado"
        else:
            connected = [d for d in devs if d.connected]
            if not connected:
                text = "Bluetooth: Ligado (nenhum conectado)"
            else:
                lines = ["Bluetooth: Ligado"]
                for d in connected[:4]:
                    bat = f" ({d.battery_pct}%)" if d.battery_pct is not None else ""
                    lines.append(f"• {d.name}{bat}")
                text = "\n".join(lines)
        lbl = QLabel(text)
        lbl.setStyleSheet("color: #cdd6f4; font-size: 11px;")
        self.ctx.show_hover_popup(lbl, anchor_rect)

    def on_left_click(self, anchor_rect: QRect) -> None:
        self._open_menu(anchor_rect)

    def on_right_click(self, anchor_rect: QRect) -> None:
        self._open_menu(anchor_rect)

    def _open_menu(self, anchor_rect: QRect) -> None:
        adapter, powered, devs = self._query_bluez()
        self._powered = powered
        if self._icon is not None:
            self._icon.set_active_state(powered, self.ctx.accent_color)
            self._icon.set_dimmed(not powered)

        menu = self.ctx.build_menu()
        header = menu.addAction("Bluetooth")
        header.setEnabled(False)
        menu.addSeparator()

        if adapter is None:
            empty = menu.addAction("Adaptador Bluetooth não encontrado")
            empty.setEnabled(False)
        else:
            act_power = menu.addAction("Desligar Bluetooth" if powered else "Ligar Bluetooth")
            act_power.triggered.connect(
                lambda _chk=False, a=adapter, p=powered, r=anchor_rect: self._toggle_power(a, not p, r)
            )
            menu.addSeparator()
            if devs:
                for dev in devs:
                    bat = f" · {dev.battery_pct}%" if dev.battery_pct is not None else ""
                    act = menu.addAction(f"{dev.name}{bat}")
                    act.setCheckable(True)
                    act.setChecked(dev.connected)
                    method = "Disconnect" if dev.connected else "Connect"
                    act.triggered.connect(
                        lambda _chk=False, p=dev.path, m=method: self._device_call(p, m)
                    )
            else:
                none_act = menu.addAction("Nenhum dispositivo pareado")
                none_act.setEnabled(False)

        pos = anchor_rect.bottomLeft()
        pos.setY(pos.y() + 4)
        self.ctx.popup_menu(menu, pos)

    def _toggle_power(self, adapter_path: str, target: bool, anchor_rect: QRect | None = None) -> None:
        if not isinstance(adapter_path, str) or not adapter_path.startswith("/"):
            return

        def _refresh_and_maybe_reopen() -> None:
            if self._torn_down:
                return
            _adapter, powered, _devs = self._query_bluez()
            self._powered = powered
            if self._icon is not None:
                self._icon.set_active_state(powered, self.ctx.accent_color)
                self._icon.set_dimmed(not powered)
            if anchor_rect is not None and self.ctx.is_overlay_visible():
                # Só reabre o menu se a sidebar ainda estiver visível.
                self._open_menu(anchor_rect)

        def _start_busctl() -> None:
            if self._torn_down:
                return
            proc = QProcess(self._icon)
            self._active_procs.add(proc)
            proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
            state = {"handled": False}

            def _cleanup() -> None:
                self._active_procs.discard(proc)
                proc.deleteLater()

            def _done(code: int, _status=None) -> None:
                if state["handled"]:
                    return
                state["handled"] = True
                if code != 0:
                    out = bytes(proc.readAll()).decode(errors="replace").strip()
                    print(f"[PEEK:Bluetooth] ERRO ao {'ligar' if target else 'desligar'} (exit {code}): {out}")
                _cleanup()
                _refresh_and_maybe_reopen()

            def _err(err: QProcess.ProcessError) -> None:
                print(f"[PEEK:Bluetooth] ERRO ao iniciar busctl: {err}")
                if err == QProcess.ProcessError.FailedToStart and not state["handled"]:
                    state["handled"] = True
                    _cleanup()
                    _refresh_and_maybe_reopen()

            proc.finished.connect(_done)
            proc.errorOccurred.connect(_err)
            proc.start(
                "busctl",
                [
                    "--system",
                    "set-property",
                    "org.bluez",
                    adapter_path,
                    "org.bluez.Adapter1",
                    "Powered",
                    "b",
                    "true" if target else "false",
                ],
            )

        if target:
            # Adaptador soft-blocked (rfkill) rejeita Powered=true: desbloqueia antes (sem sh -c).
            rfkill_proc = QProcess(self._icon)
            self._active_procs.add(rfkill_proc)
            rfkill_proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
            rf_state = {"done": False}

            def _rf_cleanup() -> None:
                self._active_procs.discard(rfkill_proc)
                rfkill_proc.deleteLater()

            def _rf_done(code: int, _status=None) -> None:
                _rf_cleanup()
                if self._torn_down or rf_state["done"]:
                    return
                rf_state["done"] = True
                if code == 0:
                    _start_busctl()
                else:
                    out = bytes(rfkill_proc.readAll()).decode(errors="replace").strip()
                    print(f"[PEEK:Bluetooth] ERRO ao desbloquear rfkill (exit {code}): {out}")
                    _refresh_and_maybe_reopen()

            def _rf_err(err: QProcess.ProcessError) -> None:
                print(f"[PEEK:Bluetooth] ERRO ao iniciar rfkill: {err}")
                if err == QProcess.ProcessError.FailedToStart and not rf_state["done"]:
                    _rf_cleanup()
                    if not self._torn_down:
                        rf_state["done"] = True
                        _start_busctl()

            rfkill_proc.finished.connect(_rf_done)
            rfkill_proc.errorOccurred.connect(_rf_err)
            rfkill_proc.start("rfkill", ["unblock", "bluetooth"])
        else:
            _start_busctl()

    @staticmethod
    def _device_call(device_path: str, method: str) -> None:
        QProcess.startDetached(
            "busctl",
            ["--system", "call", "org.bluez", device_path, "org.bluez.Device1", method],
        )

    def teardown(self) -> None:
        self._torn_down = True
        for proc in list(self._active_procs):
            if proc.state() != QProcess.ProcessState.NotRunning:
                proc.kill()
            proc.deleteLater()
        self._active_procs.clear()
        self._icon = None
