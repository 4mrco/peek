"""Regression tests for P2 and P3 findings (#11-#15) in docs/archive/AUDITORIA_2026-12-26.md."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QEventLoop, QPoint, QRect, QSize, QTimer
from PySide6.QtWidgets import QApplication, QWidget

from core.controller import Controller
from core.logger import _Tee, setup_logging
from core.plugins.base import PluginContext, PluginDescriptor
from core.plugins.declarative import DeclarativePlugin
from docs import verify_arch
from services.audio_client import AudioClient, MONO_SINK_NAME, _AudioWorker
from services.audio_visualizer import AudioVisualizer
from services.mpris_client import MprisClient
from ui.sidebar_window import SidebarWindow

_APP = QApplication.instance() or QApplication([])


def _wait_ms(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def _wait_until(predicate, timeout_ms: int = 2000, step_ms: int = 15) -> bool:
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        _APP.processEvents()
        if predicate():
            return True
        _wait_ms(step_ms)
    _APP.processEvents()
    return bool(predicate())


class _MonoPulse:
    """Fake pulsectl.Pulse para testar idle socket, peek_mono_sink e shutdown."""

    def __init__(self, name: str, state: dict) -> None:
        self.name = name
        self._state = state
        self._state["opened"].append(name)

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def close(self) -> None:
        self._state["closed"].append(self.name)

    def server_info(self):
        return SimpleNamespace(
            default_sink_name=self._state["default_sink"],
            default_source_name="src_a",
        )

    def sink_list(self):
        sinks = [
            SimpleNamespace(
                index=0,
                name="alsa_dummy",
                description="Dummy",
                mute=0,
                volume=SimpleNamespace(values=[0.5, 0.5]),
            ),
            SimpleNamespace(
                index=1,
                name="alsa_real_hw",
                description="Real Hardware",
                mute=0,
                volume=SimpleNamespace(values=[0.6, 0.6]),
            ),
        ]
        if self._state["mono_loaded"]:
            sinks.append(
                SimpleNamespace(
                    index=99,
                    name=MONO_SINK_NAME,
                    description="Mono (PEEK)",
                    mute=1,
                    volume=SimpleNamespace(values=[0.42, 0.42]),
                )
            )
        return sinks

    def sink_input_list(self):
        return [
            SimpleNamespace(
                index=7,
                name="Spotify",
                mute=0,
                volume=SimpleNamespace(values=[0.5, 0.5]),
                proplist={"application.name": "Spotify"},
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

    def module_list(self):
        if not self._state["mono_loaded"]:
            return []
        return [
            SimpleNamespace(
                index=42,
                name="module-remap-sink",
                argument=(
                    f"sink_name={MONO_SINK_NAME} master=alsa_real_hw "
                    "channels=2 channel_map=mono,mono remix=yes"
                ),
            )
        ]

    def volume_set(self, obj, vol) -> None:
        self._state["volume_sets"].append((obj.name, list(vol.values)))

    def mute(self, obj, val) -> None:
        self._state["mutes"].append((obj.name, bool(val)))

    def default_set(self, obj) -> None:
        self._state["default_sink"] = obj.name
        self._state["defaults"].append(obj.name)

    def sink_input_move(self, idx, sink_idx) -> None:
        self._state["moves"].append((idx, sink_idx))

    def module_unload(self, mod_idx: int) -> None:
        self._state["unloaded"].append(mod_idx)
        self._state["mono_loaded"] = False


class TestP211AudioIdleAndMonoCleanup(unittest.TestCase):
    def test_idle_closes_pulse_socket_and_reopen_reconnects(self) -> None:
        state = {
            "default_sink": "alsa_real_hw",
            "mono_loaded": False,
            "opened": [],
            "closed": [],
            "volume_sets": [],
            "mutes": [],
            "defaults": [],
            "moves": [],
            "unloaded": [],
        }

        with patch("services.audio_client.pulsectl.Pulse", side_effect=lambda name="p": _MonoPulse(name, state)):
            client = AudioClient()
            self.addCleanup(client.stop)
            self.assertTrue(_wait_until(lambda: len(state["opened"]) >= 1))
            thread_obj = client._thread

            client.on_overlay_hidden()
            self.assertTrue(_wait_until(lambda: not client.is_polling_active() and client._worker._pulse is None))
            self.assertIn("peek-volume", state["closed"])

            opened_before = len(state["opened"])
            client.on_overlay_opening()
            self.assertTrue(_wait_until(lambda: client.is_polling_active() and client._worker._pulse is not None))
            self.assertGreater(len(state["opened"]), opened_before)
            self.assertIs(client._thread, thread_obj)

            # Stop when mono is inactive must NOT spawn a mono writer
            client.stop()
            self.assertNotIn("peek-mono-writer", state["opened"])

    def test_mono_base_sink_recovered_after_restart_and_unloaded_on_stop(self) -> None:
        state = {
            "default_sink": MONO_SINK_NAME,
            "mono_loaded": True,
            "opened": [],
            "closed": [],
            "volume_sets": [],
            "mutes": [],
            "defaults": [],
            "moves": [],
            "unloaded": [],
        }

        # 1) _poll_master recovers _mono_base_sink from module-remap-sink master=
        with patch("services.audio_client.pulsectl.Pulse", side_effect=lambda name="p": _MonoPulse(name, state)):
            worker = _AudioWorker()
            worker._pulse = _MonoPulse("peek-volume", state)
            self.assertEqual(worker._mono_base_sink, "")
            worker._poll_master()
            self.assertEqual(worker._mono_base_sink, "alsa_real_hw")
            self.assertTrue(worker.is_mono_enabled())

            # Even if _mono_base_sink is cleared, set_mono_mode(False) recovers master=
            worker._mono_base_sink = ""
            worker.set_mono_mode(False)
            self.assertEqual(state["defaults"][-1], "alsa_real_hw")
            self.assertEqual(state["unloaded"], [42])
            self.assertFalse(worker.is_mono_enabled())

        # 2) AudioClient.stop() unloads peek_mono_sink when active
        state.update({"default_sink": MONO_SINK_NAME, "mono_loaded": True, "unloaded": [], "defaults": []})
        with patch("services.audio_client.pulsectl.Pulse", side_effect=lambda name="p": _MonoPulse(name, state)):
            client = AudioClient()
            self.assertTrue(_wait_until(lambda: client.is_mono_enabled()))
            client.stop()
            self.assertEqual(state["unloaded"], [42])
            self.assertEqual(state["defaults"][-1], "alsa_real_hw")


class TestP212LayerShellDesiredSizeAndMultiMonitor(unittest.TestCase):
    def test_layer_shell_desired_size_updates_on_init_and_dynamic_resize(self) -> None:
        fake_ls = MagicMock()
        with patch("ui.sidebar_window.LayerShellSurface", return_value=fake_ls):
            sb = SidebarWindow(parent=None, use_layer_shell=True)
        self.addCleanup(sb.deleteLater)

        self.assertGreaterEqual(fake_ls.set_desired_size.call_count, 1)
        last_w, last_h = fake_ls.set_desired_size.call_args[0]
        self.assertEqual((last_w, last_h), (sb.width(), sb.height()))

        fake_ls.set_desired_size.reset_mock()
        sb.update_app_sliders(
            [
                {"index": 1, "name": "Firefox", "volume": 75, "mute": False},
                {"index": 2, "name": "Spotify", "volume": 80, "mute": False},
            ]
        )
        _APP.processEvents()
        fake_ls.set_desired_size.assert_called()
        new_w, new_h = fake_ls.set_desired_size.call_args[0]
        self.assertEqual((new_w, new_h), (sb.width(), sb.height()))
        self.assertGreater(new_w, last_w)

        # Removing slider shrinks desired size back
        fake_ls.set_desired_size.reset_mock()
        sb.update_app_sliders([])
        _APP.processEvents()
        rem_w, _rem_h = fake_ls.set_desired_size.call_args[0]
        self.assertLess(rem_w, new_w)

    def test_layer_shell_surface_calls_set_desired_size_symbol(self) -> None:
        from core.layer_shell import LayerShellSurface, _SYM_GET, _SYM_SET_DESIRED_SIZE

        called: list[tuple[int, QSize]] = []

        class _FakeLib:
            pass

        lib = _FakeLib()
        setattr(lib, _SYM_GET, lambda _ptr: 12345)
        setattr(lib, _SYM_SET_DESIRED_SIZE, lambda ls_ptr, sz_ptr: called.append((ls_ptr, sz_ptr)))

        fake_shiboken = MagicMock()
        fake_shiboken.getCppPointer.side_effect = lambda obj: [999 if not isinstance(obj, QSize) else obj]

        with (
            patch("core.layer_shell._load_library", return_value=lib),
            patch.dict("sys.modules", {"shiboken6": fake_shiboken}),
        ):
            surf = LayerShellSurface(MagicMock())
            surf.set_desired_size(380, 420)

        self.assertEqual(len(called), 1)
        self.assertEqual(called[0][0], 12345)
        self.assertEqual(called[0][1], QSize(380, 420))

    def test_screen_geometry_prefers_window_screen_over_primary(self) -> None:
        anchor = QWidget()
        sb = SidebarWindow(anchor, use_layer_shell=False)
        self.addCleanup(sb.deleteLater)
        self.addCleanup(anchor.deleteLater)

        primary = MagicMock()
        primary.availableGeometry.return_value = QRect(0, 0, 1920, 1080)
        secondary = MagicMock()
        secondary.availableGeometry.return_value = QRect(1920, 0, 2560, 1440)

        with (
            patch.object(sb, "screen", return_value=secondary),
            patch("ui.sidebar_window.QGuiApplication.primaryScreen", return_value=primary),
        ):
            self.assertEqual(sb._screen_geometry(), QRect(1920, 0, 2560, 1440))


class TestP213MprisSingleInitSeekedAndPreviewStorm(unittest.TestCase):
    def test_first_toggle_refreshes_mpris_exactly_once_and_delivers_signals(self) -> None:
        cfg = {
            "primary_color": "#cba6f7",
            "bg_color": "#1e1e2e",
            "bg_opacity": 92,
            "trigger_edge": "TopRight",
            "visualizer_enabled": False,
            "enabled_plugins": [],
            "plugin_settings": {},
        }
        fake_ls = MagicMock()
        fake_audio = MagicMock()
        fake_bus = MagicMock()
        fake_bus.connect.return_value = True
        fake_iface = MagicMock()
        fake_iface.isValid.return_value = True

        def fake_prop(_svc, _path, _iface, prop):
            if prop == "PlaybackStatus":
                return "Playing"
            if prop == "Identity":
                return "Spotify"
            return None

        meta = {
            "xesam:title": "Single Sync Song",
            "xesam:artist": ["Audit Band"],
            "mpris:artUrl": "",
            "mpris:trackid": "/track/1",
            "mpris:length": 180_000_000,
        }

        with (
            patch("core.controller.load_config", return_value=cfg),
            patch("core.layer_shell.is_layer_shell_available", return_value=True),
            patch("ui.sidebar_window.LayerShellSurface", return_value=fake_ls),
            patch("services.audio_client.AudioClient", return_value=fake_audio),
            patch("services.mpris_client.QDBusConnection.sessionBus", return_value=fake_bus),
            patch("services.mpris_client.QDBusInterface", return_value=fake_iface),
            patch.object(MprisClient, "_list_bus_names", return_value=["org.mpris.MediaPlayer2.spotify"]),
            patch.object(MprisClient, "_read_busctl_property", side_effect=fake_prop),
            patch.object(MprisClient, "_read_navigation_caps", return_value=(True, True)),
            patch.object(MprisClient, "_read_metadata_busctl", return_value=meta),
            patch.object(MprisClient, "_poll_position"),
            patch.object(MprisClient, "_refresh_state", wraps=MprisClient._refresh_state, autospec=True) as refresh_spy,
        ):
            ctrl = Controller()
            ctrl.Toggle()
            self.assertEqual(refresh_spy.call_count, 1)
            self.assertEqual(ctrl._sidebar.media_player._title_label._text, "Single Sync Song")
            ctrl._sidebar.slide_out()
            ctrl._sidebar.deleteLater()
            ctrl.deleteLater()

    def test_seeked_disconnected_even_when_properties_changed_failed(self) -> None:
        fake_bus = MagicMock()
        # 1st connect (PropertiesChanged) fails -> False; 2nd connect (Seeked) succeeds -> True
        fake_bus.connect.side_effect = [False, True]
        fake_iface = MagicMock()
        fake_iface.isValid.return_value = True

        with (
            patch("services.mpris_client.QDBusConnection.sessionBus", return_value=fake_bus),
            patch("services.mpris_client.QDBusInterface", return_value=fake_iface),
            patch.object(MprisClient, "_refresh_state"),
        ):
            client = MprisClient()
            client._connect_to_player("org.mpris.MediaPlayer2.vlc")
            self.assertFalse(client._signal_connected)
            self.assertTrue(client._seeked_connected)

            client._disconnect_properties_signal()
            self.assertFalse(client._seeked_connected)
            self.assertEqual(fake_bus.disconnect.call_count, 1)
            self.assertEqual(fake_bus.disconnect.call_args[0][3], "Seeked")
            client.deleteLater()

    def test_slide_in_when_already_visible_is_idempotent(self) -> None:
        ctrl = Controller()
        ctrl._initialized = True
        ctrl._sidebar = MagicMock()
        ctrl._sidebar.is_visible = True
        ctrl._audio = MagicMock()
        ctrl._plugin_manager = MagicMock()
        ctrl._visualizer = MagicMock()
        ctrl._mpris = MagicMock()
        ctrl._hide_timer.start()

        with patch.object(ctrl._survival_timer, "start") as surv_start:
            ctrl.SlideIn()
            self.assertFalse(ctrl._hide_timer.isActive())
            ctrl._audio.on_overlay_opening.assert_not_called()
            ctrl._plugin_manager.on_overlay_shown.assert_not_called()
            ctrl._visualizer.set_overlay_visible.assert_not_called()
            surv_start.assert_not_called()
        ctrl.deleteLater()

    def test_preview_theme_throttles_slide_in_calls(self) -> None:
        from ui.settings_window import ControlCenter

        cfg = {
            "primary_color": "#cba6f7",
            "bg_color": "#1e1e2e",
            "bg_opacity": 92,
            "trigger_edge": "TopRight",
            "visualizer_enabled": False,
            "enabled_plugins": [],
            "plugin_settings": {},
        }
        with (
            patch("ui.settings_window.load_config", return_value=cfg),
            patch.object(ControlCenter, "_query_service_active", return_value=True),
            patch.object(ControlCenter, "_load_logs"),
        ):
            cc = ControlCenter()
            self.addCleanup(cc.deleteLater)
            dialog = MagicMock()
            dialog.live_preview_cb.isChecked.return_value = True

            with patch.object(cc, "_call_daemon") as call_mock:
                for col in ("#11111b", "#181825", "#1e1e2e", "#313244", "#45475a"):
                    cc._preview_theme("background", col, dialog)

            preview_calls = [c for c in call_mock.call_args_list if c[0][0] == "PreviewAppearance"]
            slide_calls = [c for c in call_mock.call_args_list if c[0][0] == "SlideIn"]
            self.assertEqual(len(preview_calls), 5)
            self.assertEqual(len(slide_calls), 1)


class TestP214VerifyArchAndRealExecutionCoverage(unittest.TestCase):
    def test_verify_arch_detects_all_seven_rule_violations(self) -> None:
        cases = [
            ("[wayland]", Path("ui/x.py"), "x = QCursor.pos()\n"),
            ("[audio]", Path("services/x.py"), "import pulsectl\np = pulsectl.Pulse('a')\np.mute(None, True)\n"),
            (
                "[audio-thread]",
                Path("services/audio_client.py"),
                "class AudioClient:\n    def f(self):\n        self._worker.set_master_volume(10)\n",
            ),
            ("[security]", Path("core/x.py"), "import subprocess\nsubprocess.run(['echo'], shell=True, timeout=1)\n"),
            ("[security]", Path("core/x.py"), "import subprocess\nsubprocess.run(['sh', '-c', 'echo hi'], timeout=1)\n"),
            ("[subprocess]", Path("core/x.py"), "import subprocess\nsubprocess.run(['true'])\n"),
            ("[qt-timer]", Path("core/x.py"), "t = QTimer()\n"),
            ("[ast]", Path("ui/x.py"), "class Dup:\n    pass\nclass Dup:\n    pass\n"),
        ]
        for expected_tag, rel, code in cases:
            errs = verify_arch.check_source(code, rel)
            self.assertTrue(
                any(expected_tag in e for e in errs),
                msg=f"Expected {expected_tag} for {code!r}, got {errs}",
            )

        clean_code = (
            "import subprocess\n"
            "import pulsectl\n"
            "def ok(parent):\n"
            "    t = QTimer(parent)\n"
            "    subprocess.run(['true'], timeout=1)\n"
            "    with pulsectl.Pulse('w') as p:\n"
            "        p.mute(None, False)\n"
            "    return t\n"
        )
        self.assertEqual(verify_arch.check_source(clean_code, Path("services/ok.py")), [])

    def test_audio_visualizer_real_pipe_reader_and_decay(self) -> None:
        vis = AudioVisualizer()
        self.addCleanup(vis.stop)
        vis._enabled = True
        vis._overlay_visible = True
        vis._is_playing = True

        # Real OS pipe subprocess emitting 440Hz stereo float32 PCM then exiting
        code = (
            "import math, struct, sys, time\n"
            "buf = bytearray()\n"
            "for i in range(4096):\n"
            "    s = 0.3 * math.sin(2.0 * math.pi * 440.0 * i / 48000.0)\n"
            "    buf += struct.pack('<ff', s, s)\n"
            "sys.stdout.buffer.write(buf)\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(0.3)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        vis._proc = proc
        vis._stop_event.clear()

        seen_bands: list[list[float]] = []
        vis.bands_updated.connect(seen_bands.append)
        # Wait until reader receives the flushed chunk while proc is still alive
        import threading
        t = threading.Thread(target=vis._reader_loop, args=(proc,), daemon=True)
        t.start()
        self.assertTrue(_wait_until(lambda: vis._has_fresh_audio, timeout_ms=1500))

        vis._on_frame_tick()
        self.assertTrue(seen_bands)
        self.assertGreater(max(seen_bands[-1]), 0.1)
        self.assertFalse(vis._has_fresh_audio)

        proc.wait(timeout=2)
        t.join(timeout=1)

        # After pipe closes and timeout elapses, capture stops cleanly
        with vis._buf_lock:
            vis._last_audio_mono = time.monotonic() - 2.0
        vis._on_frame_tick()
        self.assertFalse(vis.is_capturing)

    def test_declarative_plugin_real_qprocess_click_hover_and_wheel(self) -> None:
        sb = QWidget()
        sb.accent_color = "#cba6f7"  # type: ignore[attr-defined]
        sb.trigger_edge = "TopRight"  # type: ignore[attr-defined]
        sb.is_visible = True  # type: ignore[attr-defined]
        hover_widgets: list[object] = []
        sb.show_hover_popup = lambda w, _r, **_kw: hover_widgets.append(w)  # type: ignore[attr-defined]
        self.addCleanup(sb.deleteLater)

        manifest = {
            "schema_version": 1,
            "id": "custom.real",
            "name": "Real",
            "status": {"argv": [sys.executable, "-c", "print('active')"], "timeout_ms": 1500},
            "hover": {"cmd_argv": [sys.executable, "-c", "print('CPU: 12%')"], "timeout_ms": 1500},
            "left_click": {"argv": [sys.executable, "-c", "print('clicked')"], "timeout_ms": 1500},
            "wheel": {
                "up_argv": [sys.executable, "-c", "print('up')"],
                "down_argv": [sys.executable, "-c", "print('down')"],
                "timeout_ms": 1500,
            },
        }
        desc = PluginDescriptor(
            id="custom.real",
            name="Real",
            description="Real QProcess test",
            icon="utilities-terminal",
            kind="declarative",
            capabilities=("hover", "left_click", "wheel"),
            entry_point="/tmp/custom_real.json",
            manifest=manifest,
        )
        ctx = PluginContext("custom.real", sb, lambda _pid: {}, lambda _pid, _u: None)  # type: ignore[arg-type]
        plugin = DeclarativePlugin(desc, ctx)
        icon = plugin.create_icon(sb)
        self.addCleanup(plugin.teardown)
        self.addCleanup(icon.deleteLater)

        plugin.on_hover_enter(QRect(0, 0, 20, 20))
        self.assertTrue(_wait_until(lambda: any("CPU: 12%" in w.text() for w in hover_widgets), timeout_ms=2000))

        plugin.on_left_click(QRect(0, 0, 20, 20))
        self.assertTrue(_wait_until(lambda: len(plugin._processes) == 0, timeout_ms=2000))

        plugin.on_wheel(120, QRect(0, 0, 20, 20))
        self.assertTrue(_wait_until(lambda: len(plugin._processes) == 0, timeout_ms=2000))


class TestP315LogPollingLoggerAndPluginTimers(unittest.TestCase):
    def test_control_center_skips_log_polling_while_collapsed_and_reads_tail(self) -> None:
        from ui.settings_window import ControlCenter

        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "peek.log"
            lines = [f"line-{i:04d} " + ("x" * 100) for i in range(400)]
            log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.assertGreater(log_file.stat().st_size, 40_000)

            cfg = {
                "primary_color": "#cba6f7",
                "bg_color": "#1e1e2e",
                "bg_opacity": 92,
                "trigger_edge": "TopRight",
                "visualizer_enabled": False,
                "enabled_plugins": [],
                "plugin_settings": {},
            }
            with (
                patch("ui.settings_window.load_config", return_value=cfg),
                patch("ui.settings_window.LOG_PATH", log_file),
                patch.object(ControlCenter, "_query_service_active", return_value=True),
            ):
                cc = ControlCenter()
                self.addCleanup(cc.deleteLater)
                cc.show()
                _APP.processEvents()

                # Log panel collapsed -> timer must stay stopped, auto-refresh must not read
                self.assertFalse(cc._log_view.isVisible())
                self.assertFalse(cc._auto_refresh_timer.isActive())
                with patch.object(cc, "_load_logs") as load_mock:
                    cc._on_auto_refresh_logs()
                    load_mock.assert_not_called()

                # Expand log panel -> tail read + timer starts
                cc._toggle_log_view()
                _APP.processEvents()
                self.assertTrue(cc._log_view.isVisible())
                self.assertTrue(cc._auto_refresh_timer.isActive())
                text = cc._log_view.toPlainText()
                self.assertIn("line-0399", text)
                self.assertNotIn("line-0000", text)

                # Collapse -> timer stops
                cc._toggle_log_view()
                _APP.processEvents()
                self.assertFalse(cc._auto_refresh_timer.isActive())
                cc.close()

    def test_logger_single_flush_per_newline_and_rotation_bound(self) -> None:
        buf = io.StringIO()
        flush_calls = 0
        orig_flush = buf.flush

        def counting_flush() -> None:
            nonlocal flush_calls
            flush_calls += 1
            orig_flush()

        buf.flush = counting_flush  # type: ignore[method-assign]
        tee = _Tee(sys.__stdout__, buf, max_bytes=10_000)
        tee.write("hello")
        self.assertEqual(flush_calls, 0)
        tee.write("\n")
        self.assertEqual(flush_calls, 1)

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            log_path = log_dir / "peek.log"
            orig_stdout, orig_stderr = sys.stdout, sys.stderr
            try:
                with (
                    patch("core.logger.LOG_DIR", log_dir),
                    patch("core.logger.LOG_PATH", log_path),
                ):
                    setup_logging(is_daemon=True, max_bytes=200)
                    for i in range(30):
                        print(f"entry-{i:02d}-" + ("A" * 20))
                    sys.stdout.flush()
            finally:
                sys.stdout = orig_stdout
                sys.stderr = orig_stderr

            self.assertTrue(log_path.exists())
            self.assertTrue(log_path.with_name("peek.log.1").exists())
            self.assertLessEqual(log_path.stat().st_size, 200)

    def test_builtin_plugin_qtimers_have_qobject_parent_and_teardown_cleanly(self) -> None:
        from core.plugins.builtins.network_vpn import NetworkVpnPlugin
        from core.plugins.builtins.power_menu import PowerMenuPlugin
        from core.plugins.builtins.sleep_inhibitor import SleepInhibitorPlugin
        from core.plugins.builtins.system_monitor import SystemMonitorPlugin

        sb = QWidget()
        sb.accent_color = "#cba6f7"  # type: ignore[attr-defined]
        sb.trigger_edge = "TopRight"  # type: ignore[attr-defined]
        sb.is_visible = True  # type: ignore[attr-defined]
        self.addCleanup(sb.deleteLater)

        specs = [
            ("network_vpn", NetworkVpnPlugin, ("_hover_timer", "_panel_timer")),
            ("system_monitor", SystemMonitorPlugin, ("_hover_timer", "_panel_timer")),
            ("power_menu", PowerMenuPlugin, ("_sched_timer",)),
            ("sleep_inhibitor", SleepInhibitorPlugin, ("_timer",)),
        ]
        for pid, cls, timer_attrs in specs:
            desc = PluginDescriptor(
                id=pid,
                name=pid,
                description=pid,
                icon="",
                kind="builtin",
                capabilities=(),
                entry_point=pid,
            )
            ctx = PluginContext(pid, sb, lambda _p: {}, lambda _p, _u: None)  # type: ignore[arg-type]
            plugin = cls(desc, ctx)
            for attr in timer_attrs:
                t = getattr(plugin, attr)
                self.assertIs(t.parent(), sb, msg=f"{cls.__name__}.{attr} missing parent")
            plugin.teardown()
            plugin.teardown()


if __name__ == "__main__":
    unittest.main()
