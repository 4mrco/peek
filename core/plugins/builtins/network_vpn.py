"""Peeklet B — Rede & VPN (nmcli + /proc/net/dev ao vivo somente enquanto aberto)."""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QProcess, QRect, QTimer
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget, QWidgetAction
from shiboken6 import isValid

from core.plugins.base import BasePlugin, PluginContext, PluginDescriptor
from ui.components.clickable_icon import PluginIcon


@dataclass
class NetworkSummary:
    conn_name: str
    conn_type: str
    device: str
    ssid: str | None
    signal: int | None
    local_ip: str | None
    active_vpn: str | None


def parse_proc_net_dev(text: str) -> tuple[int, int]:
    """Soma (rx_bytes, tx_bytes) de todas as interfaces não-loopback."""
    rx_total = 0
    tx_total = 0
    for line in text.splitlines()[2:]:
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        if iface.strip() == "lo":
            continue
        cols = rest.split()
        if len(cols) >= 9 and cols[0].isdigit() and cols[8].isdigit():
            rx_total += int(cols[0])
            tx_total += int(cols[8])
    return rx_total, tx_total


def format_rate_bps(bytes_per_s: float) -> str:
    if bytes_per_s >= 1024 * 1024:
        return f"{bytes_per_s / (1024 * 1024):.1f} MB/s"
    if bytes_per_s >= 1024:
        return f"{bytes_per_s / 1024:.0f} KB/s"
    return f"{bytes_per_s:.0f} B/s"


def parse_nmcli_wifi_list(output: str) -> list[tuple[bool, str, int, str]]:
    """Retorna lista de (in_use, ssid, signal, security) ordenada por sinal."""
    seen: set[str] = set()
    nets: list[tuple[bool, str, int, str]] = []
    for line in output.splitlines():
        parts = line.split(":")
        if len(parts) < 4:
            continue
        in_use = parts[0].strip() == "*"
        ssid = parts[1].strip()
        if not ssid or ssid in seen:
            continue
        seen.add(ssid)
        sig = int(parts[2].strip()) if parts[2].strip().isdigit() else 0
        sec = parts[3].strip()
        nets.append((in_use, ssid, sig, sec))
    nets.sort(key=lambda x: (not x[0], -x[2], x[1].lower()))
    return nets


class NetworkVpnPlugin(BasePlugin):
    """Rede & VPN: status, throughput ao vivo (/proc/net/dev), Wi-Fi, VPN e hotspot."""

    def __init__(self, descriptor: PluginDescriptor, ctx: PluginContext) -> None:
        super().__init__(descriptor, ctx)
        self._icon: PluginIcon | None = None
        self._prev_net: tuple[int, int, float] | None = None

        self._hover_lbl: QLabel | None = None
        self._hover_timer = QTimer(ctx.qt_parent)
        self._hover_timer.setInterval(1000)
        self._hover_timer.timeout.connect(self._refresh_hover)

        self._panel_lbl: QLabel | None = None
        self._panel_timer = QTimer(ctx.qt_parent)
        self._panel_timer.setInterval(1000)
        self._panel_timer.timeout.connect(self._refresh_panel)

    def create_icon(self, parent: QWidget) -> PluginIcon:
        icon = PluginIcon(parent)
        icon.set_icon_source(self.descriptor.icon, fallback="network-wireless")
        self._icon = icon
        return icon

    @staticmethod
    def _run_nmcli(args: list[str], timeout: float = 1.5) -> str:
        try:
            res = subprocess.run(
                ["nmcli", *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return res.stdout if res.returncode == 0 else ""
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return ""

    def _read_throughput(self) -> tuple[float, float]:
        try:
            raw = Path("/proc/net/dev").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return 0.0, 0.0
        rx, tx = parse_proc_net_dev(raw)
        now = time.monotonic()
        prev = self._prev_net
        self._prev_net = (rx, tx, now)
        if prev is None:
            return 0.0, 0.0
        dt = now - prev[2]
        if dt <= 0.05:
            return 0.0, 0.0
        return max(0.0, (rx - prev[0]) / dt), max(0.0, (tx - prev[1]) / dt)

    def _query_summary(self) -> NetworkSummary:
        active_out = self._run_nmcli(
            ["-t", "-f", "NAME,TYPE,DEVICE,STATE", "connection", "show", "--active"]
        )
        conn_name = "Desconectado"
        conn_type = "none"
        device = ""
        active_vpn: str | None = None

        for line in active_out.splitlines():
            parts = line.split(":")
            if len(parts) < 4:
                continue
            name, ctype, dev, _st = parts[0], parts[1], parts[2], parts[3]
            if ctype in ("vpn", "wireguard"):
                active_vpn = name
            elif ctype != "loopback" and conn_type == "none":
                conn_name, conn_type, device = name, ctype, dev

        ssid: str | None = None
        signal: int | None = None
        if "wireless" in conn_type:
            wifi_out = self._run_nmcli(["-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", "no"])
            for in_use, s_name, sig, _sec in parse_nmcli_wifi_list(wifi_out):
                if in_use:
                    ssid, signal = s_name, sig
                    break

        local_ip: str | None = None
        if device:
            ip_out = self._run_nmcli(["-g", "IP4.ADDRESS", "device", "show", device])
            first_ip = ip_out.splitlines()[0].strip() if ip_out.splitlines() else ""
            if first_ip:
                local_ip = first_ip.split("/")[0]

        return NetworkSummary(
            conn_name=conn_name,
            conn_type=conn_type,
            device=device,
            ssid=ssid,
            signal=signal,
            local_ip=local_ip,
            active_vpn=active_vpn,
        )

    def _format_live_text(self, summary: NetworkSummary) -> str:
        rx_s, tx_s = self._read_throughput()
        lines = [f"Rede: {summary.conn_name} ({summary.conn_type})"]
        if summary.ssid:
            sig = f" · {summary.signal}%" if summary.signal is not None else ""
            lines.append(f"Wi-Fi: {summary.ssid}{sig}")
        if summary.local_ip:
            lines.append(f"IP local: {summary.local_ip}")
        lines.append(f"VPN: {summary.active_vpn or 'Inativa'}")
        lines.append(f"↓ {format_rate_bps(rx_s)}   ↑ {format_rate_bps(tx_s)}")
        return "\n".join(lines)

    def on_hover_enter(self, anchor_rect: QRect) -> None:
        self._read_throughput()
        self._cached_summary = self._query_summary()
        lbl = QLabel(self._format_live_text(self._cached_summary))
        lbl.setStyleSheet("color: #cdd6f4; font-size: 11px; font-family: monospace;")
        self._hover_lbl = lbl
        self.ctx.show_hover_popup(lbl, anchor_rect)
        self._hover_timer.start()

    def _refresh_hover(self) -> None:
        if self._hover_lbl is None:
            self._hover_timer.stop()
            return
        self._hover_lbl.setText(self._format_live_text(self._cached_summary))

    def on_hover_leave(self) -> None:
        self._hover_timer.stop()
        self._hover_lbl = None

    def on_left_click(self, anchor_rect: QRect) -> None:
        self._open_menu(anchor_rect)

    def on_right_click(self, anchor_rect: QRect) -> None:
        self._open_menu(anchor_rect)

    def _open_menu(self, anchor_rect: QRect) -> None:
        self._read_throughput()
        summary = self._query_summary()
        self._panel_summary = summary

        menu = self.ctx.build_menu()
        header = menu.addAction("Rede & VPN")
        header.setEnabled(False)
        menu.addSeparator()

        box = QWidget(menu)
        bl = QVBoxLayout(box)
        bl.setContentsMargins(12, 4, 12, 4)
        lbl = QLabel(self._format_live_text(summary))
        lbl.setStyleSheet("color: #cdd6f4; font-size: 11px; font-family: monospace;")
        bl.addWidget(lbl)
        self._panel_lbl = lbl
        w_act = QWidgetAction(menu)
        w_act.setDefaultWidget(box)
        menu.addAction(w_act)
        menu.addSeparator()

        # Wi-Fi toggle
        wifi_on = self._run_nmcli(["radio", "wifi"]).strip() == "enabled"
        act_wifi = menu.addAction("Desligar Wi-Fi" if wifi_on else "Ligar Wi-Fi")
        act_wifi.triggered.connect(
            lambda _chk=False, target="off" if wifi_on else "on": QProcess.startDetached(
                "nmcli", ["radio", "wifi", target]
            )
        )

        # Submenu Redes Wi-Fi
        if wifi_on:
            wifi_sub = menu.addMenu("Redes Wi-Fi")
            wifi_sub.setStyleSheet(menu.styleSheet())
            wifi_out = self._run_nmcli(
                ["-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", "no"]
            )
            for in_use, ssid, sig, sec in parse_nmcli_wifi_list(wifi_out)[:12]:
                lock = " 🔒" if sec and sec != "--" else ""
                item = wifi_sub.addAction(f"{ssid} ({sig}%){lock}")
                item.setCheckable(True)
                item.setChecked(in_use)
                item.triggered.connect(
                    lambda _chk=False, s=ssid: QProcess.startDetached(
                        "nmcli", ["device", "wifi", "connect", s]
                    )
                )
            wifi_sub.addSeparator()
            rescan = wifi_sub.addAction("↻ Atualizar redes")
            rescan.triggered.connect(
                lambda: QProcess.startDetached("nmcli", ["device", "wifi", "rescan"])
            )

        # VPNs configuradas
        all_conns = self._run_nmcli(["-t", "-f", "NAME,TYPE,DEVICE", "connection", "show"])
        vpns: list[tuple[str, bool]] = []
        for line in all_conns.splitlines():
            parts = line.split(":")
            if len(parts) >= 3 and parts[1] in ("vpn", "wireguard"):
                vpns.append((parts[0], bool(parts[2].strip())))

        if vpns:
            vpn_sub = menu.addMenu("VPN")
            vpn_sub.setStyleSheet(menu.styleSheet())
            for vname, active in vpns:
                act = vpn_sub.addAction(vname)
                act.setCheckable(True)
                act.setChecked(active)
                cmd = "down" if active else "up"
                act.triggered.connect(
                    lambda _chk=False, c=cmd, n=vname: QProcess.startDetached(
                        "nmcli", ["connection", c, "id", n]
                    )
                )

        # Hotspot
        if summary.device:
            is_hotspot = summary.conn_name == "Hotspot"
            act_hs = menu.addAction("Desativar Hotspot" if is_hotspot else "Ativar Hotspot")
            if is_hotspot:
                act_hs.triggered.connect(
                    lambda: QProcess.startDetached("nmcli", ["connection", "down", "Hotspot"])
                )
            else:
                act_hs.triggered.connect(
                    lambda _chk=False, dev=summary.device: QProcess.startDetached(
                        "nmcli", ["device", "wifi", "hotspot", "ifname", dev]
                    )
                )

        if summary.conn_name != "Desconectado":
            menu.addSeparator()
            act_reconn = menu.addAction(f"Reconectar ({summary.conn_name})")
            act_reconn.triggered.connect(
                lambda _chk=False, n=summary.conn_name: QProcess.startDetached(
                    "nmcli", ["connection", "up", "id", n]
                )
            )

        def _stop_panel() -> None:
            self._panel_timer.stop()
            self._panel_lbl = None

        menu.aboutToHide.connect(_stop_panel)
        menu.destroyed.connect(_stop_panel)
        self._panel_timer.start()

        pos = anchor_rect.bottomLeft()
        pos.setY(pos.y() + 4)
        self.ctx.popup_menu(menu, pos)

    def _refresh_panel(self) -> None:
        if self._panel_lbl is None:
            self._panel_timer.stop()
            return
        self._panel_lbl.setText(self._format_live_text(self._panel_summary))

    def on_overlay_hidden(self) -> None:
        if isValid(self._hover_timer):
            self._hover_timer.stop()
        if isValid(self._panel_timer):
            self._panel_timer.stop()
        self._hover_lbl = None
        self._panel_lbl = None

    def teardown(self) -> None:
        self.on_overlay_hidden()
        for timer in (self._hover_timer, self._panel_timer):
            if isValid(timer):
                timer.deleteLater()
        self._icon = None
