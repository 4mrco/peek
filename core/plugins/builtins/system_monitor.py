"""Peeklet A — Monitor do Sistema (telemetria pura via /proc e /sys, sem polling oculto)."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import QRect, QTimer, Qt
from PySide6.QtWidgets import QGridLayout, QLabel, QVBoxLayout, QWidget, QWidgetAction
from shiboken6 import isValid

from core.plugins.base import BasePlugin, PluginContext, PluginDescriptor
from ui.components.clickable_icon import PluginIcon

_DISK_NAME_RE = re.compile(r"^(?:sd[a-z]+|nvme\d+n\d+|vd[a-z]+|mmcblk\d+)$")


@dataclass
class SystemSnapshot:
    cpu_pct: float | None
    cpu_temp_c: float | None
    gpu_pct: float | None
    gpu_temp_c: float | None
    ram_used_gib: float | None
    ram_total_gib: float | None
    disk_read_mb_s: float
    disk_write_mb_s: float
    bat_pct: int | None
    bat_status: str | None
    bat_watts: float | None
    bat_eta_min: int | None
    fan_rpm: int | None
    uptime_s: int | None
    top_procs: list[tuple[str, float, float]]  # (name, cpu_pct, rss_mib)
    swap_used_gib: float | None = None
    swap_total_gib: float | None = None


def parse_proc_stat_cpu(text: str) -> tuple[int, int] | None:
    """Retorna (active_jiffies, total_jiffies) da linha agregada cpu de /proc/stat."""
    for line in text.splitlines():
        if line.startswith("cpu "):
            parts = line.split()
            if len(parts) < 5:
                return None
            vals = [int(x) for x in parts[1:] if x.isdigit()]
            if len(vals) < 4:
                return None
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            total = sum(vals)
            return total - idle, total
    return None


def parse_proc_meminfo(text: str) -> tuple[float, float] | None:
    """Retorna (used_gib, total_gib) usando MemTotal e MemAvailable (sem Swap)."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        if key in ("MemTotal", "MemAvailable"):
            num = rest.strip().split()[0]
            if num.isdigit():
                values[key] = int(num)
    if "MemTotal" not in values:
        return None
    total_kb = values["MemTotal"]
    avail_kb = values.get("MemAvailable", 0)
    used_kb = max(0, total_kb - avail_kb)
    gib = 1024.0 * 1024.0
    return used_kb / gib, total_kb / gib


def parse_proc_swapinfo(text: str) -> tuple[float, float] | None:
    """Retorna (used_gib, total_gib) de SwapTotal/SwapFree, ou None se sem Swap."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        if key in ("SwapTotal", "SwapFree"):
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                values[key] = int(parts[0])
    total_kb = values.get("SwapTotal", 0)
    if total_kb <= 0:
        return None
    free_kb = min(total_kb, max(0, values.get("SwapFree", 0)))
    used_kb = total_kb - free_kb
    gib = 1024.0 * 1024.0
    return used_kb / gib, total_kb / gib


def parse_proc_diskstats(text: str) -> tuple[int, int]:
    """Retorna soma de (sectors_read, sectors_written) para discos físicos."""
    read_sec = 0
    write_sec = 0
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 10:
            continue
        dev = parts[2]
        if not _DISK_NAME_RE.match(dev):
            continue
        try:
            read_sec += int(parts[5])
            write_sec += int(parts[9])
        except ValueError:
            continue
    return read_sec, write_sec


def format_uptime(seconds: int | None) -> str:
    if seconds is None or seconds < 0:
        return "—"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"


class SystemTelemetry:
    """Coletor leve de telemetria Linux (/proc + /sys) baseado em deltas."""

    def __init__(self) -> None:
        self._prev_cpu: tuple[int, int] | None = None
        self._prev_disk: tuple[int, int, float] | None = None
        self._prev_proc_ticks: dict[int, int] = {}
        self._prev_proc_total: int | None = None
        self._cpu_count: int = max(1, os.cpu_count() or 1)
        self._page_size_mib: float = os.sysconf("SC_PAGE_SIZE") / (1024.0 * 1024.0)

    @staticmethod
    def _read_text(path: Path) -> str | None:
        try:
            return path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return None

    def _read_cpu_pct(self) -> float | None:
        text = self._read_text(Path("/proc/stat"))
        if not text:
            return None
        cur = parse_proc_stat_cpu(text)
        if cur is None:
            return None
        prev = self._prev_cpu
        self._prev_cpu = cur
        if prev is None:
            return None
        d_active = cur[0] - prev[0]
        d_total = cur[1] - prev[1]
        if d_total <= 0:
            return 0.0
        return max(0.0, min(100.0, (d_active / d_total) * 100.0))

    def _read_hwmon_temps_and_fans(
        self,
    ) -> tuple[float | None, float | None, int | None]:
        cpu_temp: float | None = None
        fallback_cpu: float | None = None
        gpu_temp: float | None = None
        fan_rpm: int | None = None

        hwmon_root = Path("/sys/class/hwmon")
        if not hwmon_root.is_dir():
            return None, None, None

        for hw in sorted(hwmon_root.iterdir()):
            name = (self._read_text(hw / "name") or "").strip().lower()
            if name in ("k10temp", "coretemp", "zenpower", "cpu_thermal") and cpu_temp is None:
                raw = self._read_text(hw / "temp1_input")
                if raw and raw.strip().lstrip("-").isdigit():
                    cpu_temp = int(raw.strip()) / 1000.0
            elif name == "acpitz" and fallback_cpu is None:
                raw = self._read_text(hw / "temp1_input")
                if raw and raw.strip().lstrip("-").isdigit():
                    fallback_cpu = int(raw.strip()) / 1000.0
            elif name in ("amdgpu", "nouveau", "i915", "xe") and gpu_temp is None:
                raw = self._read_text(hw / "temp1_input")
                if raw and raw.strip().lstrip("-").isdigit():
                    gpu_temp = int(raw.strip()) / 1000.0

            if fan_rpm is None:
                for fan_file in sorted(hw.glob("fan*_input")):
                    raw = self._read_text(fan_file)
                    if raw and raw.strip().isdigit():
                        rpm = int(raw.strip())
                        if rpm > 0:
                            fan_rpm = rpm
                            break

        return (cpu_temp if cpu_temp is not None else fallback_cpu), gpu_temp, fan_rpm

    def _read_gpu_pct(self) -> float | None:
        drm = Path("/sys/class/drm")
        if not drm.is_dir():
            return None
        for card in sorted(drm.glob("card[0-9]")):
            raw = self._read_text(card / "device" / "gpu_busy_percent")
            if raw and raw.strip().isdigit():
                return float(max(0, min(100, int(raw.strip()))))
        return None

    def _read_disk_rw(self) -> tuple[float, float]:
        text = self._read_text(Path("/proc/diskstats"))
        now = time.monotonic()
        if not text:
            return 0.0, 0.0
        r_sec, w_sec = parse_proc_diskstats(text)
        prev = self._prev_disk
        self._prev_disk = (r_sec, w_sec, now)
        if prev is None:
            return 0.0, 0.0
        dt = now - prev[2]
        if dt <= 0.05:
            return 0.0, 0.0
        r_mbs = max(0.0, ((r_sec - prev[0]) * 512.0) / (1024.0 * 1024.0 * dt))
        w_mbs = max(0.0, ((w_sec - prev[1]) * 512.0) / (1024.0 * 1024.0 * dt))
        return r_mbs, w_mbs

    def _read_battery(self) -> tuple[int | None, str | None, float | None, int | None]:
        ps_root = Path("/sys/class/power_supply")
        if not ps_root.is_dir():
            return None, None, None, None
        bats = sorted(ps_root.glob("BAT*"))
        if not bats:
            return None, None, None, None
        bat = bats[0]

        cap_s = (self._read_text(bat / "capacity") or "").strip()
        cap = int(cap_s) if cap_s.isdigit() else None
        status = (self._read_text(bat / "status") or "").strip() or None

        watts: float | None = None
        p_s = (self._read_text(bat / "power_now") or "").strip()
        if p_s.isdigit():
            watts = int(p_s) / 1_000_000.0
        else:
            c_s = (self._read_text(bat / "current_now") or "").strip()
            v_s = (self._read_text(bat / "voltage_now") or "").strip()
            if c_s.isdigit() and v_s.isdigit():
                watts = (int(c_s) * int(v_s)) / 1e12

        eta_min: int | None = None
        if status == "Discharging" and watts and watts > 0.2:
            e_s = (self._read_text(bat / "energy_now") or "").strip()
            if e_s.isdigit():
                wh = int(e_s) / 1_000_000.0
                eta_min = max(1, int((wh / watts) * 60))

        return cap, status, watts, eta_min

    def _read_uptime(self) -> int | None:
        raw = self._read_text(Path("/proc/uptime"))
        if not raw:
            return None
        try:
            return int(float(raw.split()[0]))
        except (ValueError, IndexError):
            return None

    def _read_top_processes(self, limit: int = 5) -> list[tuple[str, float, float]]:
        stat_text = self._read_text(Path("/proc/stat"))
        cur_cpu = parse_proc_stat_cpu(stat_text or "")
        total_jiffies = cur_cpu[1] if cur_cpu else None

        prev_total = self._prev_proc_total
        d_total = (total_jiffies - prev_total) if (total_jiffies and prev_total) else 0
        self._prev_proc_total = total_jiffies

        new_ticks: dict[int, int] = {}
        results: list[tuple[str, float, float]] = []

        proc_dir = Path("/proc")
        for entry in proc_dir.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            st = self._read_text(entry / "stat")
            if not st:
                continue
            rparen = st.rfind(")")
            lparen = st.find("(")
            if lparen < 0 or rparen <= lparen:
                continue
            name = st[lparen + 1 : rparen]
            rest = st[rparen + 2 :].split()
            if len(rest) < 15:
                continue
            try:
                ticks = int(rest[11]) + int(rest[12])
            except ValueError:
                continue
            new_ticks[pid] = ticks

            cpu_pct = 0.0
            if d_total > 0 and pid in self._prev_proc_ticks:
                delta_p = max(0, ticks - self._prev_proc_ticks[pid])
                cpu_pct = (delta_p / d_total) * 100.0 * self._cpu_count

            rss_mib = 0.0
            statm = self._read_text(entry / "statm")
            if statm:
                parts = statm.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    rss_mib = int(parts[1]) * self._page_size_mib

            results.append((name, cpu_pct, rss_mib))

        self._prev_proc_ticks = new_ticks
        results.sort(key=lambda x: (x[1], x[2]), reverse=True)
        return results[:limit]

    def sample(self, include_processes: bool = False) -> SystemSnapshot:
        cpu_pct = self._read_cpu_pct()
        cpu_temp, gpu_temp, fan_rpm = self._read_hwmon_temps_and_fans()
        gpu_pct = self._read_gpu_pct()
        mem_text = self._read_text(Path("/proc/meminfo")) or ""
        mem = parse_proc_meminfo(mem_text)
        ram_used = mem[0] if mem else None
        ram_total = mem[1] if mem else None
        swap = parse_proc_swapinfo(mem_text)
        swap_used = swap[0] if swap else None
        swap_total = swap[1] if swap else None
        r_mbs, w_mbs = self._read_disk_rw()
        bat_pct, bat_status, bat_watts, bat_eta = self._read_battery()
        uptime_s = self._read_uptime()
        top_procs = self._read_top_processes() if include_processes else []
        return SystemSnapshot(
            cpu_pct=cpu_pct,
            cpu_temp_c=cpu_temp,
            gpu_pct=gpu_pct,
            gpu_temp_c=gpu_temp,
            ram_used_gib=ram_used,
            ram_total_gib=ram_total,
            swap_used_gib=swap_used,
            swap_total_gib=swap_total,
            disk_read_mb_s=r_mbs,
            disk_write_mb_s=w_mbs,
            bat_pct=bat_pct,
            bat_status=bat_status,
            bat_watts=bat_watts,
            bat_eta_min=bat_eta,
            fan_rpm=fan_rpm,
            uptime_s=uptime_s,
            top_procs=top_procs,
        )


def format_hover_summary(snap: SystemSnapshot) -> str:
    cpu_s = f"{snap.cpu_pct:.0f}%" if snap.cpu_pct is not None else "—"
    ct_s = f" ({snap.cpu_temp_c:.0f}°C)" if snap.cpu_temp_c is not None else ""
    gpu_s = f"{snap.gpu_pct:.0f}%" if snap.gpu_pct is not None else "—"
    gt_s = f" ({snap.gpu_temp_c:.0f}°C)" if snap.gpu_temp_c is not None else ""
    ram_s = (
        f"{snap.ram_used_gib:.1f}/{snap.ram_total_gib:.1f} GiB"
        if snap.ram_used_gib is not None and snap.ram_total_gib is not None
        else "—"
    )
    has_swap = (
        snap.swap_used_gib is not None
        and snap.swap_total_gib is not None
        and snap.swap_total_gib > 0
    )
    mem_line = (
        f"RAM: {ram_s}  ·  Swap: {snap.swap_used_gib:.1f}/{snap.swap_total_gib:.1f} GiB"
        if has_swap
        else f"RAM: {ram_s}"
    )
    lines = [
        f"CPU: {cpu_s}{ct_s}  ·  GPU: {gpu_s}{gt_s}",
        mem_line,
        f"Disco: R {snap.disk_read_mb_s:.1f} / W {snap.disk_write_mb_s:.1f} MB/s",
    ]
    extra: list[str] = []
    if snap.bat_pct is not None:
        w_part = f" {snap.bat_watts:.1f}W" if snap.bat_watts is not None else ""
        extra.append(f"Bat: {snap.bat_pct}%{w_part}")
    if snap.fan_rpm is not None:
        extra.append(f"Fan: {snap.fan_rpm} RPM")
    extra.append(f"Up: {format_uptime(snap.uptime_s)}")
    lines.append("  ·  ".join(extra))
    return "\n".join(lines)


class SystemMonitorPlugin(BasePlugin):
    """Peeklet de telemetria ao vivo (somente enquanto hover ou painel aberto)."""

    def __init__(self, descriptor: PluginDescriptor, ctx: PluginContext) -> None:
        super().__init__(descriptor, ctx)
        self._icon: PluginIcon | None = None
        self._telemetry = SystemTelemetry()

        self._hover_label: QLabel | None = None
        self._hover_timer = QTimer(ctx.qt_parent)
        self._hover_timer.setInterval(1000)
        self._hover_timer.timeout.connect(self._refresh_hover)

        self._panel_label: QLabel | None = None
        self._proc_rows: list[tuple[QLabel, QLabel, QLabel]] = []
        self._panel_timer = QTimer(ctx.qt_parent)
        self._panel_timer.setInterval(1000)
        self._panel_timer.timeout.connect(self._refresh_panel)

    def create_icon(self, parent: QWidget) -> PluginIcon:
        icon = PluginIcon(parent)
        icon.set_icon_source(self.descriptor.icon, fallback="utilities-system-monitor")
        self._icon = icon
        return icon

    def on_hover_enter(self, anchor_rect: QRect) -> None:
        self._telemetry.sample(include_processes=False)
        lbl = QLabel("Coletando métricas...")
        lbl.setStyleSheet("color: #cdd6f4; font-size: 11px; font-family: monospace;")
        self._hover_label = lbl
        self.ctx.show_hover_popup(lbl, anchor_rect)
        self._refresh_hover()
        self._hover_timer.start()

    def _refresh_hover(self) -> None:
        if self._hover_label is None:
            self._hover_timer.stop()
            return
        snap = self._telemetry.sample(include_processes=False)
        self._hover_label.setText(format_hover_summary(snap))

    def on_hover_leave(self) -> None:
        self._hover_timer.stop()
        self._hover_label = None

    def on_left_click(self, anchor_rect: QRect) -> None:
        self._telemetry.sample(include_processes=True)
        menu = self.ctx.build_menu()
        header = menu.addAction("Monitor do Sistema")
        header.setEnabled(False)
        menu.addSeparator()

        container = QWidget(menu)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(12, 6, 12, 8)
        layout.setSpacing(8)

        lbl = QLabel("Carregando...")
        lbl.setStyleSheet("color: #cdd6f4; font-size: 11px; font-family: monospace;")
        layout.addWidget(lbl)
        self._panel_label = lbl

        proc_grid = QGridLayout()
        proc_grid.setContentsMargins(0, 2, 0, 0)
        proc_grid.setHorizontalSpacing(14)
        proc_grid.setVerticalSpacing(3)
        proc_grid.setColumnStretch(0, 1)

        hdr_style = "color: #a6adc8; font-size: 10px; font-weight: bold; font-family: monospace;"
        h_proc = QLabel("Processo")
        h_proc.setStyleSheet(hdr_style)
        h_cpu = QLabel("CPU")
        h_cpu.setStyleSheet(hdr_style)
        h_cpu.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        h_ram = QLabel("RAM")
        h_ram.setStyleSheet(hdr_style)
        h_ram.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        proc_grid.addWidget(h_proc, 0, 0)
        proc_grid.addWidget(h_cpu, 0, 1)
        proc_grid.addWidget(h_ram, 0, 2)

        row_style = "color: #cdd6f4; font-size: 11px; font-family: monospace;"
        self._proc_rows = []
        for row_idx in range(1, 6):
            c_name = QLabel("—")
            c_name.setStyleSheet(row_style)
            c_cpu = QLabel("—")
            c_cpu.setStyleSheet(row_style)
            c_cpu.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            c_ram = QLabel("—")
            c_ram.setStyleSheet(row_style)
            c_ram.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            proc_grid.addWidget(c_name, row_idx, 0)
            proc_grid.addWidget(c_cpu, row_idx, 1)
            proc_grid.addWidget(c_ram, row_idx, 2)
            self._proc_rows.append((c_name, c_cpu, c_ram))

        layout.addLayout(proc_grid)

        act = QWidgetAction(menu)
        act.setDefaultWidget(container)
        menu.addAction(act)

        def _stop_panel() -> None:
            self._panel_timer.stop()
            self._panel_label = None
            self._proc_rows = []

        menu.aboutToHide.connect(_stop_panel)
        menu.destroyed.connect(_stop_panel)

        self._refresh_panel()
        self._panel_timer.start()

        pos = anchor_rect.bottomLeft()
        pos.setY(pos.y() + 4)
        self.ctx.popup_menu(menu, pos)

    def _refresh_panel(self) -> None:
        if self._panel_label is None:
            self._panel_timer.stop()
            return
        snap = self._telemetry.sample(include_processes=True)
        lines = [format_hover_summary(snap)]
        if snap.bat_eta_min is not None:
            h, m = divmod(snap.bat_eta_min, 60)
            lines.append(f"Autonomia estimada: {h}h {m:02d}m ({snap.bat_status})")
        elif snap.bat_status:
            lines.append(f"Bateria: {snap.bat_status}")
        self._panel_label.setText("\n".join(lines))

        for idx, (c_name, c_cpu, c_ram) in enumerate(self._proc_rows):
            if idx < len(snap.top_procs):
                name, cpu_p, rss_m = snap.top_procs[idx]
                c_name.setText(name[:18])
                c_cpu.setText(f"{cpu_p:4.1f}%")
                c_ram.setText(f"{rss_m:.0f} MiB")
            else:
                c_name.setText("—")
                c_cpu.setText("—")
                c_ram.setText("—")

    def on_overlay_hidden(self) -> None:
        if isValid(self._hover_timer):
            self._hover_timer.stop()
        if isValid(self._panel_timer):
            self._panel_timer.stop()
        self._hover_label = None
        self._panel_label = None
        self._proc_rows = []

    def teardown(self) -> None:
        self.on_overlay_hidden()
        for timer in (self._hover_timer, self._panel_timer):
            if isValid(timer):
                timer.deleteLater()
        self._icon = None
