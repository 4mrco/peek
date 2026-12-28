"""Regression tests for the 4 P0 findings in docs/AUDITORIA_2026-12-26.md."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
from PySide6.QtCore import QEventLoop, QPoint, QRect, QThread, QTimer
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from core.plugins.base import PluginContext, PluginDescriptor
from core.plugins.declarative import DeclarativePlugin, MAX_STDOUT_BYTES
from core.plugins.manager import PluginManager
from core.plugins.registry import discover_declarative
from services.audio_client import AudioClient, _AudioWorker
from services.audio_visualizer import AudioVisualizer
from services.mpris_client import MprisClient
from ui.components.hover_popup import AnchoredHoverPopup

_APP = QApplication.instance() or QApplication([])


def _wait_ms(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def _wait_until(predicate, timeout_ms: int = 2000, step_ms: int = 20) -> bool:
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        _APP.processEvents()
        if predicate():
            return True
        _wait_ms(step_ms)
    _APP.processEvents()
    return bool(predicate())


class TestP001AudioVisualizerStaleBuffer(unittest.TestCase):
    def test_frame_tick_clears_fresh_flag_and_decays_without_new_audio(self) -> None:
        vis = AudioVisualizer()
        vis._enabled = True
        vis._overlay_visible = True
        vis._is_playing = True
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        vis._proc = fake_proc

        t = np.linspace(0, 2048 / 48000, 2048, endpoint=False, dtype=np.float32)
        tone = (0.3 * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)
        with vis._buf_lock:
            vis._ring[:] = tone
            vis._has_fresh_audio = True
            vis._last_audio_mono = time.monotonic()

        vis._on_frame_tick()
        self.assertFalse(vis._has_fresh_audio)
        peak_first = max(vis._levels)
        self.assertGreater(peak_first, 0.0)

        # Sem novos chunks, próximos ticks devem decair em direção a zero
        vis._on_frame_tick()
        peak_second = max(vis._levels)
        self.assertLess(peak_second, peak_first)
        vis._proc = None
        vis.stop()

    def test_reader_loop_updates_timestamp_and_stale_capture_stops(self) -> None:
        vis = AudioVisualizer()
        vis._enabled = True
        vis._overlay_visible = True
        vis._is_playing = True

        # 512 frames stereo float32
        pcm = np.full(512 * 2, 0.25, dtype=np.float32).tobytes()
        fake_proc = MagicMock()
        fake_proc.stdout = io.BytesIO(pcm)
        vis._stop_event.clear()
        vis._reader_loop(fake_proc)

        self.assertTrue(vis._has_fresh_audio)
        self.assertGreater(vis._last_audio_mono, 0.0)
        self.assertGreater(float(np.max(np.abs(vis._ring))), 0.0)

        # Simula stream ativo que ficou > 1.0s sem novos chunks
        active_proc = MagicMock()
        active_proc.poll.return_value = None
        active_proc.stdout = None
        vis._proc = active_proc
        with vis._buf_lock:
            vis._has_fresh_audio = False
            vis._last_audio_mono = time.monotonic() - 1.5

        with patch.object(vis, "_stop_capture", wraps=vis._stop_capture) as stop_mock:
            vis._on_frame_tick()
            stop_mock.assert_called_once()
        self.assertFalse(vis.is_capturing)
        vis.stop()


class _ThreadRecordingPulse:
    """Fake pulsectl.Pulse que registra thread de chamada e mutações."""

    def __init__(self, name: str = "fake", recorder: dict | None = None) -> None:
        self.name = name
        self._rec = recorder

    def __enter__(self):
        if self._rec is not None and self.name != "peek-volume":
            self._rec["writer_threads"].append(QThread.currentThread())
            self._rec["writer_names"].append(self.name)
        return self

    def __exit__(self, *args) -> None:
        pass

    def close(self) -> None:
        pass

    def server_info(self):
        return SimpleNamespace(default_sink_name="sink_a", default_source_name="src_a")

    def sink_list(self):
        return [
            SimpleNamespace(
                index=0,
                name="sink_a",
                description="Speaker A",
                mute=0,
                volume=SimpleNamespace(values=[0.5, 0.5]),
            ),
            SimpleNamespace(
                index=1,
                name="sink_b",
                description="Speaker B",
                mute=0,
                volume=SimpleNamespace(values=[0.5, 0.5]),
            ),
        ]

    def sink_input_list(self):
        return [
            SimpleNamespace(
                index=7,
                name="Brave",
                mute=0,
                volume=SimpleNamespace(values=[0.5, 0.5]),
                proplist={"application.name": "Brave"},
            )
        ]

    def source_list(self):
        return [
            SimpleNamespace(
                index=0,
                name="src_a",
                description="Mic A",
                mute=0,
                monitor_of_sink_name=None,
                volume=SimpleNamespace(values=[0.8, 0.8]),
            )
        ]

    def source_output_list(self):
        return []

    def module_list(self):
        return []

    def volume_set(self, obj, vol) -> None:
        if self._rec is not None:
            self._rec["volume_sets"].append((self.name, list(vol.values)))

    def mute(self, obj, val) -> None:
        if self._rec is not None:
            self._rec["mutes"].append((self.name, bool(val)))

    def default_set(self, obj) -> None:
        if self._rec is not None:
            self._rec["defaults"].append(obj.name)

    def sink_input_move(self, idx, sink_idx) -> None:
        pass

    def source_output_move(self, idx, src_idx) -> None:
        pass


class TestP002AudioThreadingAndMprisDebounce(unittest.TestCase):
    def test_mutations_run_on_audio_thread_and_sliders_coalesce(self) -> None:
        rec = {
            "writer_threads": [],
            "writer_names": [],
            "volume_sets": [],
            "mutes": [],
            "defaults": [],
        }

        def pulse_factory(name: str = "peek"):
            return _ThreadRecordingPulse(name, rec)

        with patch("services.audio_client.pulsectl.Pulse", side_effect=pulse_factory):
            client = AudioClient()
            _wait_ms(80)

            # Burst de slider master + app + balance deve coalescer para último valor na AudioThread
            for v in range(10, 81, 10):
                client.set_master_volume(v)
                client.set_app_volume(7, v)
            client.set_master_balance(-0.5)
            client.set_master_balance(0.4)

            client.toggle_master_mute()
            client.toggle_mic_mute()
            client.set_mic_volume(110)
            client.adjust_mic_volume(5)
            client.set_default_sink("sink_b")
            client.set_default_source("src_a")

            ok = _wait_until(lambda: "src_a" in rec["defaults"], timeout_ms=1500)
            self.assertTrue(ok, msg=f"Observed defaults: {rec['defaults']}")

            # Todas as escritas devem ter rodado na AudioThread, nunca na MainThread
            main_thread = _APP.thread()
            self.assertGreater(len(rec["writer_threads"]), 0)
            for t in rec["writer_threads"]:
                self.assertEqual(t, client._thread)
                self.assertNotEqual(t, main_thread)

            # Coalescência: menos chamadas que os 8 valores enviados no burst
            master_writes = [vals for name, vals in rec["volume_sets"] if name == "peek-writer"]
            self.assertLess(len(master_writes), 16)
            client.stop()

    def test_snapshot_getters_thread_safe_under_concurrent_poll(self) -> None:
        with patch("services.audio_client.pulsectl.Pulse", _ThreadRecordingPulse):
            worker = _AudioWorker()
            worker._pulse = _ThreadRecordingPulse("peek-volume")
            errors: list[Exception] = []
            stop = threading.Event()

            def reader() -> None:
                try:
                    while not stop.is_set():
                        worker.get_sinks()
                        worker.get_sources()
                        worker.get_stream_name(7)
                        worker.get_mic_volume()
                        worker.get_master_balance()
                        worker.is_mono_enabled()
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            th = threading.Thread(target=reader, daemon=True)
            th.start()
            for _ in range(30):
                worker._poll()
            stop.set()
            th.join(timeout=1.0)
            self.assertEqual(errors, [])

    def test_mpris_set_volume_debounces_and_cancels_on_clear(self) -> None:
        with patch.object(MprisClient, "_discover_player"):
            client = MprisClient()
        client._player_service = "org.mpris.MediaPlayer2.spotify"

        with patch("services.mpris_client.subprocess.run") as run_mock:
            client.set_volume(0.1)
            client.set_volume(0.35)
            client.set_volume(0.72)
            # Ainda não disparou antes dos ~80ms
            self.assertEqual(run_mock.call_count, 0)

            ok = _wait_until(lambda: run_mock.call_count == 1, timeout_ms=500)
            self.assertTrue(ok)
            cmd = run_mock.call_args[0][0]
            self.assertEqual(cmd[-1], "0.72")

            # Troca/limpeza de player cancela volume pendente
            client.set_volume(0.9)
            client._clear_player()
            _wait_ms(120)
            self.assertEqual(run_mock.call_count, 1)

        client.deleteLater()


class _FakeHostSidebar(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.accent_color = "#cba6f7"
        self.trigger_edge = "TopRight"
        self.is_visible = True


class TestP003DeclarativePluginHardening(unittest.TestCase):
    def _make_plugin(self, manifest: dict, json_path: Path | None = None) -> DeclarativePlugin:
        sb = _FakeHostSidebar()
        ctx = PluginContext("custom.test", sb, lambda _pid: {}, lambda _pid, _u: None)
        desc = PluginDescriptor(
            id=str(manifest.get("id", "custom.test")),
            name=str(manifest.get("name", "Test")),
            description="desc",
            icon="utilities-terminal",
            kind="declarative",
            capabilities=("left_click",),
            entry_point=str(json_path or "/tmp/nonexistent.json"),
            manifest=manifest,
        )
        plugin = DeclarativePlugin(desc, ctx)
        self.addCleanup(sb.deleteLater)
        self.addCleanup(plugin.teardown)
        return plugin

    def test_stdout_overflow_kills_process_and_skips_on_done(self) -> None:
        plugin = self._make_plugin({"schema_version": 1, "id": "custom.test", "name": "T"})
        done_calls: list[tuple[int, str]] = []
        # Gera > 2048 bytes em stdout + ruído em stderr (redirecionado para devnull)
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.stderr.write('err'*500); sys.stdout.write('A'*20000); sys.stdout.flush()",
        ]
        plugin._run_argv(cmd, 3000, lambda c, o: done_calls.append((c, o)))
        ok = _wait_until(lambda: len(plugin._processes) == 0, timeout_ms=2000)
        self.assertTrue(ok)
        self.assertEqual(done_calls, [])
        self.assertGreater(MAX_STDOUT_BYTES, 0)

    def test_timeout_does_not_fire_on_done(self) -> None:
        plugin = self._make_plugin({"schema_version": 1, "id": "custom.test", "name": "T"})
        done_calls: list[tuple[int, str]] = []
        cmd = [sys.executable, "-c", "import time; time.sleep(2)"]
        plugin._run_argv(cmd, 100, lambda c, o: done_calls.append((c, o)))
        ok = _wait_until(lambda: len(plugin._processes) == 0, timeout_ms=1500)
        self.assertTrue(ok)
        self.assertEqual(done_calls, [])

    def test_refresh_status_deduplicates_and_toctou_uses_validated_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "p.json"
            p.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "id": "custom.toctou",
                        "name": "TOCTOU",
                        "status": {
                            "argv": [sys.executable, "-c", "import time; time.sleep(0.4); print('on')"],
                            "timeout_ms": 1500,
                        },
                    }
                ),
                encoding="utf-8",
            )
            descs = discover_declarative(Path(tmp))
            self.assertEqual(len(descs), 1)
            # Modifica arquivo no disco após descoberta (TOCTOU)
            p.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "id": "custom.toctou",
                        "name": "HIJACKED",
                        "status": {"argv": ["echo", "hijacked"]},
                    }
                ),
                encoding="utf-8",
            )
            sb = _FakeHostSidebar()
            ctx = PluginContext("custom.toctou", sb, lambda _pid: {}, lambda _pid, _u: None)
            plugin = DeclarativePlugin(descs[0], ctx)
            self.addCleanup(sb.deleteLater)
            self.addCleanup(plugin.teardown)
            self.assertEqual(plugin._manifest["name"], "TOCTOU")

            plugin._refresh_status()
            first_proc = plugin._status_proc
            plugin._refresh_status()
            second_proc = plugin._status_proc
            self.assertIsNotNone(second_proc)
            self.assertIsNot(first_proc, second_proc)
            self.assertLessEqual(len(plugin._processes), 1)

            # Manifesto inválido carregado direto do disco sem descriptor.manifest é rejeitado
            bad_json = Path(tmp) / "bad.json"
            bad_json.write_text(json.dumps({"schema_version": 99, "id": "bad"}), encoding="utf-8")
            bad_desc = PluginDescriptor(
                id="bad",
                name="Bad",
                description="",
                icon="",
                kind="declarative",
                capabilities=(),
                entry_point=str(bad_json),
                manifest=None,
            )
            bad_plugin = DeclarativePlugin(bad_desc, ctx)
            self.assertEqual(bad_plugin._manifest, {})
            bad_plugin.teardown()


class _LayerShellParentMock(QWidget):
    TOP_OFFSET = 24

    def __init__(self, use_layer_shell: bool = True) -> None:
        super().__init__()
        self._use_layer_shell = use_layer_shell
        self.resize(380, 300)


class TestP004AnchoredHoverPopupPositioning(unittest.TestCase):
    def test_layer_shell_topleft_dual_monitor_and_vertical_flip(self) -> None:
        parent = _LayerShellParentMock(use_layer_shell=True)
        popup = AnchoredHoverPopup(parent)
        lbl = QLabel("Line 1\nLine 2\nLine 3\nLine 4")
        lbl.setFixedSize(160, 120)
        popup.set_content(lbl)
        self.addCleanup(popup.deleteLater)
        self.addCleanup(parent.deleteLater)

        # Monitor secundário deslocado (geo.left == 1920) com TopLeft: NÃO deve jogar x para 1920
        dual_screen = MagicMock()
        dual_screen.availableGeometry.return_value = QRect(1920, 0, 1920, 1080)
        anchor_tl = QRect(10, 40, 24, 24)
        with patch.object(parent, "screen", return_value=dual_screen):
            popup.anchor_to(anchor_tl, trigger_edge="TopLeft")
        self.assertGreaterEqual(popup.x(), 0)
        self.assertLessEqual(popup.x(), parent.width() - popup.width())
        self.assertEqual(popup.y(), anchor_tl.bottom() + 4)

        # Borda inferior em TopRight: deve fazer flip vertical acima de anchor_rect.top()
        short_screen = MagicMock()
        short_screen.availableGeometry.return_value = QRect(0, 0, 1280, 400)
        anchor_near_bottom = QRect(300, 310, 24, 24)
        with patch.object(parent, "screen", return_value=short_screen):
            popup.anchor_to(anchor_near_bottom, trigger_edge="TopRight")
        self.assertLess(popup.y(), anchor_near_bottom.top())
        self.assertLessEqual(popup.y() + popup.height(), 400 - parent.TOP_OFFSET)

        # Tela muito baixa onde nem abaixo nem acima cabem: faz clamp vertical
        tiny_screen = MagicMock()
        tiny_screen.availableGeometry.return_value = QRect(0, 0, 1280, 170)
        anchor_mid = QRect(300, 60, 24, 24)
        with patch.object(parent, "screen", return_value=tiny_screen):
            popup.anchor_to(anchor_mid, trigger_edge="TopRight")
        self.assertGreaterEqual(popup.y(), -parent.TOP_OFFSET)
        self.assertLessEqual(popup.y() + popup.height(), 170 - parent.TOP_OFFSET)

    def test_fallback_uses_screen_coords_and_manager_uses_local_anchor_in_layer_shell(self) -> None:
        parent = _LayerShellParentMock(use_layer_shell=False)
        popup = AnchoredHoverPopup(parent)
        lbl = QLabel("Fallback")
        lbl.setFixedSize(120, 40)
        popup.set_content(lbl)
        self.addCleanup(popup.deleteLater)
        self.addCleanup(parent.deleteLater)

        dual_screen = MagicMock()
        dual_screen.availableGeometry.return_value = QRect(1920, 0, 1920, 1080)
        with patch.object(parent, "screen", return_value=dual_screen):
            popup.anchor_to(QRect(1930, 50, 24, 24), trigger_edge="TopLeft")
        self.assertGreaterEqual(popup.x(), 1920 + 6)

        # PluginManager._icon_anchor_rect usa mapTo(sidebar) no modo LayerShell
        sidebar = _LayerShellParentMock(use_layer_shell=True)
        child_icon = QWidget(sidebar)
        child_icon.setGeometry(42, 88, 22, 22)
        mgr = PluginManager(sidebar)  # type: ignore[arg-type]
        mgr._icons["p1"] = child_icon  # type: ignore[assignment]
        self.assertEqual(mgr._icon_anchor_rect("p1"), QRect(42, 88, 22, 22))
        sidebar.deleteLater()


if __name__ == "__main__":
    unittest.main()
