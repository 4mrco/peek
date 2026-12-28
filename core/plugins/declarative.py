"""Adaptador para Peeklets declarativos definidos em JSON (~/.config/peek/plugins/*.json)."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QProcess, QRect, QTimer, Qt
from PySide6.QtWidgets import QLabel, QWidget

from core.plugins.base import BasePlugin, PluginContext, PluginDescriptor
from core.plugins.registry import (
    BUILTIN_DESCRIPTORS,
    MAX_MANIFEST_BYTES,
    read_regular_file_bytes,
    validate_declarative_manifest,
)
from ui.components.clickable_icon import PluginIcon

MIN_TIMEOUT_MS = 100
MAX_TIMEOUT_MS = 5000
DEFAULT_TIMEOUT_MS = 1500
MAX_STDOUT_BYTES = 2048


def clamp_timeout_ms(raw: Any) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_MS
    return max(MIN_TIMEOUT_MS, min(MAX_TIMEOUT_MS, val))


def truncate_stdout(raw_bytes: bytes) -> str:
    clipped = raw_bytes[:MAX_STDOUT_BYTES]
    return clipped.decode("utf-8", errors="replace").strip()


class DeclarativePlugin(BasePlugin):
    """Executa ações declarativas via QProcess (shell=False) sem bloquear a UI."""

    def __init__(self, descriptor: PluginDescriptor, ctx: PluginContext) -> None:
        super().__init__(descriptor, ctx)
        if descriptor.manifest is not None:
            self._manifest = self._validate_manifest_dict(
                descriptor.manifest, expected_id=descriptor.id
            )
        else:
            self._manifest = self._load_manifest(
                Path(descriptor.entry_point), expected_id=descriptor.id
            )
        self._icon: PluginIcon | None = None
        self._processes: set[QProcess] = set()
        self._hover_proc: QProcess | None = None
        self._hover_label: QLabel | None = None
        self._wheel_proc: QProcess | None = None
        self._status_proc: QProcess | None = None

    @staticmethod
    def _validate_manifest_dict(
        data: Any, expected_id: str | None = None
    ) -> dict[str, Any]:
        builtin_ids = {d.id for d in BUILTIN_DESCRIPTORS}
        manifest, err = validate_declarative_manifest(data, builtin_ids, set())
        if manifest is None:
            print(f"[PEEK:Plugins] Manifesto declarativo inválido: {err}")
            return {}
        if expected_id is not None and manifest.get("id") != expected_id:
            print(
                f"[PEEK:Plugins] ID divergente no manifesto: '{manifest.get('id')}' != '{expected_id}'"
            )
            return {}
        return copy.deepcopy(manifest)

    @classmethod
    def _load_manifest(
        cls, path: Path, expected_id: str | None = None
    ) -> dict[str, Any]:
        try:
            raw_bytes = read_regular_file_bytes(path, MAX_MANIFEST_BYTES)
            data = json.loads(raw_bytes.decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(f"[PEEK:Plugins] Erro ao ler '{path.name}': {exc}")
            return {}
        return cls._validate_manifest_dict(data, expected_id=expected_id)

    def create_icon(self, parent: QWidget) -> PluginIcon:
        icon = PluginIcon(parent)
        default_svg = str(
            Path(__file__).resolve().parent.parent.parent
            / "assets"
            / "icons"
            / "glimpses"
            / "declarative_default.svg"
        )
        icon.set_icon_source(self.descriptor.icon, fallback=default_svg)
        tooltip = self._manifest.get("tooltip")
        icon.setToolTip(str(tooltip) if isinstance(tooltip, str) and tooltip else "")
        self._icon = icon
        return icon

    def _run_argv(
        self,
        argv: list[str],
        timeout_ms: int,
        on_done: Callable[[int, str], None] | None = None,
    ) -> QProcess:
        proc = QProcess()
        proc.setStandardErrorFile(os.devnull)
        self._processes.add(proc)
        timer = QTimer(proc)
        timer.setSingleShot(True)
        timer.setInterval(clamp_timeout_ms(timeout_ms))

        stdout_buf = bytearray()
        state = {
            "cleaned": False,
            "killed_overflow": False,
            "killed_timeout": False,
        }

        def _cleanup_proc() -> None:
            if state["cleaned"]:
                return
            state["cleaned"] = True
            timer.stop()
            self._processes.discard(proc)
            if proc is self._hover_proc:
                self._hover_proc = None
            if proc is self._wheel_proc:
                self._wheel_proc = None
            if proc is self._status_proc:
                self._status_proc = None
            proc.deleteLater()

        def _on_ready_read_stdout() -> None:
            chunk = bytes(proc.readAllStandardOutput())
            if not chunk:
                return
            remaining = (MAX_STDOUT_BYTES + 1) - len(stdout_buf)
            if remaining > 0:
                stdout_buf.extend(chunk[:remaining])
            if len(stdout_buf) > MAX_STDOUT_BYTES:
                state["killed_overflow"] = True
                if proc.state() != QProcess.ProcessState.NotRunning:
                    proc.kill()

        def _on_timeout() -> None:
            state["killed_timeout"] = True
            if proc.state() != QProcess.ProcessState.NotRunning:
                proc.kill()

        def _on_finished(exit_code: int, exit_status: QProcess.ExitStatus) -> None:
            remaining = (MAX_STDOUT_BYTES + 1) - len(stdout_buf)
            if remaining > 0:
                tail = bytes(proc.read(remaining))
                if tail:
                    stdout_buf.extend(tail)
            if len(stdout_buf) > MAX_STDOUT_BYTES:
                state["killed_overflow"] = True
            cancelled = bool(proc.property("peek_cancelled"))
            _cleanup_proc()
            if (
                on_done is not None
                and not cancelled
                and not state["killed_timeout"]
                and not state["killed_overflow"]
                and exit_status == QProcess.ExitStatus.NormalExit
            ):
                on_done(exit_code, truncate_stdout(bytes(stdout_buf)))

        timer.timeout.connect(_on_timeout)
        proc.readyReadStandardOutput.connect(_on_ready_read_stdout)
        proc.finished.connect(_on_finished)
        proc.errorOccurred.connect(lambda _err: _cleanup_proc())

        proc.start(argv[0], argv[1:])
        timer.start()
        return proc

    def _cancel_status_proc(self) -> None:
        if self._status_proc is not None:
            proc = self._status_proc
            self._status_proc = None
            proc.setProperty("peek_cancelled", True)
            self._processes.discard(proc)
            if proc.state() != QProcess.ProcessState.NotRunning:
                proc.kill()

    def _refresh_status(self) -> None:
        status_cfg = self._manifest.get("status")
        if not isinstance(status_cfg, dict):
            return
        argv = status_cfg.get("argv")
        if not isinstance(argv, list) or not argv:
            return
        timeout_ms = clamp_timeout_ms(status_cfg.get("timeout_ms"))
        expected = status_cfg.get("active_stdout")

        def _done(code: int, stdout: str) -> None:
            if self._icon is None:
                return
            if isinstance(expected, str):
                active = code == 0 and stdout == expected.strip()
            else:
                active = code == 0 and bool(stdout)
            self._icon.set_active_state(active, self.ctx.accent_color)

        self._cancel_status_proc()
        self._status_proc = self._run_argv(argv, timeout_ms, _done)

    def on_overlay_shown(self) -> None:
        status_cfg = self._manifest.get("status")
        if isinstance(status_cfg, dict) and status_cfg.get("on_overlay_shown", True):
            self._refresh_status()

    def on_overlay_hidden(self) -> None:
        self._cancel_hover_proc()
        self._cancel_status_proc()
        self._hover_label = None

    def _cancel_hover_proc(self) -> None:
        if self._hover_proc is not None:
            proc = self._hover_proc
            self._hover_proc = None
            proc.setProperty("peek_cancelled", True)
            self._processes.discard(proc)
            if proc.state() != QProcess.ProcessState.NotRunning:
                proc.kill()

    def on_hover_enter(self, anchor_rect: QRect) -> None:
        hover_cfg = self._manifest.get("hover")
        if not isinstance(hover_cfg, dict):
            return

        static_text = hover_cfg.get("text")
        cmd_argv = hover_cfg.get("cmd_argv")
        initial_text = (
            str(static_text)
            if isinstance(static_text, str) and static_text
            else f"{self.descriptor.name}\nCarregando..."
        )

        lbl = QLabel(initial_text)
        lbl.setStyleSheet("color: #cdd6f4; font-size: 11px;")
        lbl.setWordWrap(True)
        lbl.setMaximumWidth(240)
        self._hover_label = lbl
        self.ctx.show_hover_popup(lbl, anchor_rect)

        if isinstance(cmd_argv, list) and cmd_argv:
            self._cancel_hover_proc()
            timeout_ms = clamp_timeout_ms(hover_cfg.get("timeout_ms"))

            def _on_hover_out(code: int, stdout: str) -> None:
                if self._hover_label is None:
                    return
                if code == 0 and stdout:
                    text = f"{static_text}\n{stdout}" if isinstance(static_text, str) and static_text else stdout
                    self._hover_label.setText(text)
                elif not isinstance(static_text, str) or not static_text:
                    self._hover_label.setText(f"{self.descriptor.name}: sem saída")

            self._hover_proc = self._run_argv(cmd_argv, timeout_ms, _on_hover_out)

    def on_hover_leave(self) -> None:
        self._cancel_hover_proc()
        self._hover_label = None

    def on_left_click(self, anchor_rect: QRect) -> None:
        left_cfg = self._manifest.get("left_click")
        if not isinstance(left_cfg, dict):
            return
        argv = left_cfg.get("argv")
        if not isinstance(argv, list) or not argv:
            return
        timeout_ms = clamp_timeout_ms(left_cfg.get("timeout_ms"))
        self._run_argv(argv, timeout_ms, lambda _c, _o: self._refresh_status())

    def on_right_click(self, anchor_rect: QRect) -> None:
        right_cfg = self._manifest.get("right_click")
        if not isinstance(right_cfg, dict):
            return
        items = right_cfg.get("menu")
        if not isinstance(items, list) or not items:
            return

        menu = self.ctx.build_menu()
        header = menu.addAction(self.descriptor.name)
        header.setEnabled(False)
        menu.addSeparator()

        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("separator") is True:
                menu.addSeparator()
                continue
            label = str(item.get("label") or "")
            argv = item.get("argv")
            if not label or not isinstance(argv, list) or not argv:
                continue
            timeout_ms = clamp_timeout_ms(item.get("timeout_ms"))
            act = menu.addAction(label)
            act.triggered.connect(
                lambda _chk=False, a=argv, t=timeout_ms: self._run_argv(
                    a, t, lambda _c, _o: self._refresh_status()
                )
            )

        pos = anchor_rect.bottomLeft()
        pos.setY(pos.y() + 4)
        self.ctx.popup_menu(menu, pos)

    def on_wheel(self, delta_y: int, anchor_rect: QRect) -> None:
        wheel_cfg = self._manifest.get("wheel")
        if not isinstance(wheel_cfg, dict) or self._wheel_proc is not None:
            return
        argv = wheel_cfg.get("up_argv") if delta_y > 0 else wheel_cfg.get("down_argv")
        if not isinstance(argv, list) or not argv:
            return
        timeout_ms = clamp_timeout_ms(wheel_cfg.get("timeout_ms"))
        self._wheel_proc = self._run_argv(argv, timeout_ms, lambda _c, _o: self._refresh_status())

    def on_accent_color_changed(self, accent_color: str) -> None:
        if self._icon is not None and self._icon._active:
            self._icon.set_active_state(True, accent_color)

    def teardown(self) -> None:
        self._cancel_hover_proc()
        self._cancel_status_proc()
        self._hover_label = None
        for proc in list(self._processes):
            proc.setProperty("peek_cancelled", True)
            if proc.state() != QProcess.ProcessState.NotRunning:
                proc.kill()
            proc.deleteLater()
        self._processes.clear()
        self._icon = None
