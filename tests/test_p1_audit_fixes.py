"""Regression tests for the 6 P1 findings (#05-#10) in docs/archive/AUDITORIA_2026-12-26.md."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QEvent, QEventLoop, QPoint, QPointF, QRect, Qt, QTimer
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QWidget

from core.controller import Controller
from core.plugins.base import PluginContext, PluginDescriptor
from core.plugins.builtins.bluetooth import BluetoothPlugin
from core.plugins.declarative import DeclarativePlugin
from core.plugins.registry import MAX_MANIFEST_BYTES, discover_declarative
from services.audio_visualizer import AudioVisualizer
from ui.components.clickable_icon import MAX_SVG_BYTES, PluginIcon, render_svg_pixmap
from ui.sidebar_window import SidebarWindow

_APP = QApplication.instance() or QApplication([])

_VALID_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 18 18">'
    '<circle cx="9" cy="9" r="6" fill="#eef2ff"/></svg>'
)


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


class TestP105AudioVisualizerAsyncAndIdleTimer(unittest.TestCase):
    def test_discovery_is_non_blocking_and_unavailable_stops_frame_timer(self) -> None:
        vis = AudioVisualizer()
        self.addCleanup(vis.stop)
        worker_threads: list[threading.Thread] = []

        def slow_query() -> list[dict]:
            worker_threads.append(threading.current_thread())
            time.sleep(0.15)
            return []

        vis.set_mpris_state("org.mpris.MediaPlayer2.spotify", "Spotify", True)
        vis.set_enabled(True)
        with patch.object(vis, "_query_pipewire_streams", side_effect=slow_query):
            t0 = time.monotonic()
            vis.set_overlay_visible(True)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.08)
            ok = _wait_until(lambda: vis.status == "unavailable", timeout_ms=1500)
            self.assertTrue(ok)

        self.assertEqual(len(worker_threads), 1)
        self.assertIsNot(worker_threads[0], threading.main_thread())
        self.assertFalse(vis._frame_timer.isActive())
        self.assertFalse(vis.is_capturing)

    def test_hide_cancels_inflight_discovery_without_spawning_popen(self) -> None:
        vis = AudioVisualizer()
        self.addCleanup(vis.stop)
        entered = threading.Event()

        def slow_query() -> list[dict]:
            entered.set()
            time.sleep(0.15)
            return [
                {
                    "id": 96,
                    "name": "Spotify",
                    "app": "Spotify",
                    "binary": "spotify",
                    "pid": 1234,
                    "output_ports": ["Spotify:output_FL", "Spotify:output_FR"],
                }
            ]

        vis.set_mpris_state("org.mpris.MediaPlayer2.spotify", "Spotify", True)
        vis.set_enabled(True)
        with (
            patch.object(vis, "_query_pipewire_streams", side_effect=slow_query),
            patch("services.audio_visualizer.subprocess.Popen") as popen_mock,
        ):
            vis.set_overlay_visible(True)
            self.assertTrue(entered.wait(timeout=1.0))
            vis.set_overlay_visible(False)
            _wait_ms(220)

        self.assertEqual(popen_mock.call_count, 0)
        self.assertFalse(vis.is_capturing)
        self.assertEqual(vis.status, "inactive")
        self.assertFalse(vis._frame_timer.isActive())
        self.assertFalse(vis._retry_timer.isActive())

    def test_unavailable_bars_decay_to_zero_and_stop_timer(self) -> None:
        vis = AudioVisualizer()
        self.addCleanup(vis.stop)
        vis._enabled = True
        vis._overlay_visible = True
        vis._is_playing = True
        vis._status = "unavailable"
        vis._levels = [0.02] + [0.0] * (vis._num_bands - 1)
        vis._frame_timer.start()

        for _ in range(15):
            vis._on_frame_tick()
            if not vis._frame_timer.isActive():
                break

        self.assertTrue(all(v == 0.0 for v in vis._levels))
        self.assertFalse(vis._frame_timer.isActive())

    def test_successful_async_discovery_starts_frame_timer_and_stops_retry(self) -> None:
        vis = AudioVisualizer()
        self.addCleanup(vis.stop)

        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.stdout = io.BytesIO(b"")

        streams = [
            {
                "id": 96,
                "name": "Spotify",
                "app": "Spotify",
                "binary": "spotify",
                "pid": 1234,
                "output_ports": ["Spotify:output_FL", "Spotify:output_FR"],
            }
        ]
        vis.set_mpris_state("org.mpris.MediaPlayer2.spotify", "Spotify", True)
        vis.set_enabled(True)
        with (
            patch.object(vis, "_query_pipewire_streams", return_value=streams),
            patch.object(vis, "_resolve_mpris_pid", return_value=1234),
            patch.object(vis, "_link_capture_ports", return_value=True),
            patch("services.audio_visualizer.subprocess.Popen", return_value=fake_proc) as popen_mock,
        ):
            vis.set_overlay_visible(True)
            ok = _wait_until(lambda: vis.status == "active", timeout_ms=1500)
            self.assertTrue(ok)
            cmd = popen_mock.call_args[0][0]
            props_arg = cmd[cmd.index("-P") + 1]
            self.assertIn("media.class=Stream/Input/Audio/Internal", props_arg)
            self.assertIn("node.autoconnect=false", props_arg)
            self.assertIn("node.passive=true", props_arg)
            self.assertIn("stream.dont-reconnect=true", props_arg)
            self.assertTrue(vis.is_capturing)
            self.assertTrue(vis._frame_timer.isActive())
            self.assertFalse(vis._retry_timer.isActive())

        vis.set_overlay_visible(False)
        self.assertFalse(vis.is_capturing)
        self.assertFalse(vis._frame_timer.isActive())


class TestP106AndP109BluetoothPluginSafety(unittest.TestCase):
    def _make_bt(self, visible: bool) -> tuple[BluetoothPlugin, dict]:
        state = {"visible": visible, "opened": []}
        sb = MagicMock()
        sb.accent_color = "#cba6f7"
        sb.trigger_edge = "TopRight"
        type(sb).is_visible = property(lambda _s: state["visible"])
        ctx = PluginContext("bluetooth", sb, lambda _pid: {}, lambda _pid, _u: None)
        desc = PluginDescriptor(
            id="bluetooth",
            name="Bluetooth",
            description="BT",
            icon="bluetooth",
            kind="builtin",
            capabilities=("hover", "left_click", "right_click"),
            entry_point="core.plugins.builtins.bluetooth",
        )
        plugin = BluetoothPlugin(desc, ctx)
        plugin._icon = PluginIcon()
        self.addCleanup(plugin._icon.deleteLater)
        self.addCleanup(plugin.teardown)
        return plugin, state

    def test_toggle_power_uses_direct_argv_and_guards_menu_reopen_by_visibility(self) -> None:
        plugin, state = self._make_bt(visible=False)
        started: list[tuple[str, list[str]]] = []

        from PySide6.QtCore import QProcess

        class _FakeProc:
            ProcessChannelMode = QProcess.ProcessChannelMode
            ProcessError = QProcess.ProcessError
            ProcessState = QProcess.ProcessState

            def __init__(self, _parent=None) -> None:
                self._finished_cb = None
                self._err_cb = None
                self._running = False

            def setProcessChannelMode(self, _mode) -> None:
                pass

            @property
            def finished(self):
                return SimpleSignal(lambda cb: setattr(self, "_finished_cb", cb))

            @property
            def errorOccurred(self):
                return SimpleSignal(lambda cb: setattr(self, "_err_cb", cb))

            def start(self, prog: str, args: list[str]) -> None:
                started.append((prog, list(args)))
                self._running = True
                QTimer.singleShot(0, lambda: self._finish())

            def _finish(self) -> None:
                self._running = False
                if self._finished_cb is not None:
                    self._finished_cb(0, None)

            def state(self):
                return 0

            def readAll(self) -> bytes:
                return b""

            def kill(self) -> None:
                self._running = False

            def deleteLater(self) -> None:
                pass

        class SimpleSignal:
            def __init__(self, setter) -> None:
                self._setter = setter

            def connect(self, cb) -> None:
                self._setter(cb)

        with (
            patch("core.plugins.builtins.bluetooth.QProcess", _FakeProc),
            patch.object(plugin, "_query_bluez", return_value=("/org/bluez/hci0", True, [])),
            patch.object(plugin, "_open_menu") as open_mock,
        ):
            # Sidebar oculta durante conclusão: NÃO pode reabrir menu órfão (#06)
            plugin._toggle_power("/org/bluez/hci0", True, QRect(10, 10, 24, 24))
            ok = _wait_until(
                lambda: len(started) == 2 and len(plugin._active_procs) == 0,
                timeout_ms=1000,
            )
            self.assertTrue(ok)
            self.assertEqual(started[0], ("rfkill", ["unblock", "bluetooth"]))
            self.assertEqual(
                started[1],
                (
                    "busctl",
                    [
                        "--system",
                        "set-property",
                        "org.bluez",
                        "/org/bluez/hci0",
                        "org.bluez.Adapter1",
                        "Powered",
                        "b",
                        "true",
                    ],
                ),
            )
            self.assertNotIn("sh", [p for p, _ in started])
            open_mock.assert_not_called()

            # target=False chama busctl direto; com sidebar visível reabre menu
            started.clear()
            state["visible"] = True
            anchor = QRect(12, 34, 24, 24)
            plugin._toggle_power("/org/bluez/hci0", False, anchor)
            ok2 = _wait_until(lambda: len(started) == 1, timeout_ms=1000)
            self.assertTrue(ok2)
            self.assertEqual(started[0][0], "busctl")
            self.assertEqual(started[0][1][-1], "false")
            open_mock.assert_called_once_with(anchor)

            # adapter_path inválido é ignorado
            started.clear()
            plugin._toggle_power("hci0; rm -rf /", True, anchor)
            _wait_ms(30)
            self.assertEqual(started, [])


class TestP107SubtleMenusSubmenuMarginAndHover(unittest.TestCase):
    def test_submenu_has_zero_margin_and_parent_hover_survives_submenu_hide(self) -> None:
        anchor = QWidget()
        anchor.resize(450, 350)
        sb = SidebarWindow(anchor, use_layer_shell=False)
        sb._is_visible = True
        self.addCleanup(sb.deleteLater)
        self.addCleanup(anchor.deleteLater)

        menu = sb.build_context_menu()
        menu.addAction("Root")
        sub = menu.addMenu("Sub")
        # Plugins copiam menu.styleSheet() no submenu antes de popup_menu()
        sub.setStyleSheet(menu.styleSheet())
        nested = sub.addMenu("Nested")
        nested.setStyleSheet(menu.styleSheet())
        nested.addAction("Leaf")

        sb.popup_menu(menu, QPoint(80, 80))
        _APP.processEvents()

        self.assertEqual(menu.property("_peek_margin_px"), sb.POPUP_HOVER_TOLERANCE_PX)
        self.assertEqual(sub.property("_peek_margin_px"), 0)
        self.assertEqual(nested.property("_peek_margin_px"), 0)
        self.assertIn("margin: 20px;", menu.styleSheet())
        self.assertIn("margin: 0px;", sub.styleSheet())
        self.assertIn("margin: 0px;", nested.styleSheet())
        self.assertEqual(sb._menu_visible_rect(sub), sub.rect())

        # Volta do submenu ao pai sem novo Enter no pai: id(menu) permanece em _hovered_menus
        sb._menu_opened_at = time.monotonic() - 1.0
        sb.eventFilter(menu, QEvent(QEvent.Type.Enter))
        sb.eventFilter(sub, QEvent(QEvent.Type.Enter))
        self.assertIn(id(menu), sb._hovered_menus)
        self.assertIn(id(sub), sb._hovered_menus)

        sb.eventFilter(sub, QEvent(QEvent.Type.Hide))
        self.assertIn(id(menu), sb._hovered_menus)
        self.assertNotIn(id(sub), sb._hovered_menus)
        self.assertFalse(sb._menu_away_timer.isActive())

        # Agora sim, sair do pai esvazia _hovered_menus e arma auto-retração
        sb.eventFilter(menu, QEvent(QEvent.Type.Leave))
        self.assertFalse(sb._hovered_menus)
        self.assertTrue(sb._menu_away_timer.isActive())
        menu.close()


class TestP108LayerShellMenuCoordsAndReplayGuard(unittest.TestCase):
    def _make_layer_shell_sidebar(self, edge: str = "TopRight"):
        fake_ls = MagicMock()
        with patch("ui.sidebar_window.LayerShellSurface", return_value=fake_ls):
            sb = SidebarWindow(parent=None, use_layer_shell=True)
        sb.set_trigger_edge(edge)
        sb._is_visible = True
        self.addCleanup(sb.deleteLater)
        return sb, fake_ls

    def test_popup_menu_preclamps_and_guards_shifted_xdg_popup_replay(self) -> None:
        sb, _ls = self._make_layer_shell_sidebar("TopRight")
        ic1 = PluginIcon()
        ic2 = PluginIcon()
        clicks = {"ic2": 0}
        ic2.leftClicked.connect(lambda: clicks.__setitem__("ic2", clicks["ic2"] + 1))
        sb.set_plugin_icons([
            {"id": "p1", "name": "P1", "icon": ic1, "on_left_click": lambda _r: None},
            {"id": "p2", "name": "P2", "icon": ic2, "on_left_click": lambda _r: None},
        ])
        sb.show()
        _APP.processEvents()

        # Próximo à borda direita: deve pré-clampar x para caber na sidebar
        menu = sb.build_context_menu()
        menu.addAction("Action With Long Label")
        sb.set_popup_source(ic1)
        sb.popup_menu(menu, QPoint(sb.width() - 10, 80))
        _APP.processEvents()
        req = sb._menu_requested_pos[id(menu)]
        self.assertGreaterEqual(req.x(), 0)
        self.assertLessEqual(req.x() + menu.sizeHint().width(), sb.width())

        # Simula KWin xdg_positioner deslocando o xdg_popup (divergência de coordenadas)
        menu.move(req - QPoint(45, 0))
        _APP.processEvents()
        ev_shifted = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(4, 4),
            QPointF(menu.mapToGlobal(QPoint(4, 4))),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        consumed = sb.eventFilter(menu, ev_shifted)
        _wait_ms(20)
        self.assertTrue(consumed)
        self.assertFalse(sb.has_open_menu())
        self.assertEqual(clicks["ic2"], 0)

        # Sem divergência (coordenadas alinhadas): clique na margem sobre ic2 faz replay normal
        ic2_sb = ic2.mapTo(sb, QPoint(ic2.width() // 2, ic2.height() // 2))
        menu2 = sb.build_context_menu()
        menu2.addAction("B")
        sb.set_popup_source(ic1)
        sb.popup_menu(menu2, ic2_sb + QPoint(-10, 10))
        _APP.processEvents()
        ic2_global = sb.mapToGlobal(ic2_sb)
        local_menu2 = menu2.mapFromGlobal(ic2_global)
        ev_aligned = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(local_menu2),
            QPointF(ic2_global),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        consumed2 = sb.eventFilter(menu2, ev_aligned)
        _wait_ms(20)
        self.assertTrue(consumed2)
        self.assertEqual(clicks["ic2"], 1)


class TestP109DeclarativeFileLimits(unittest.TestCase):
    def test_discover_and_load_reject_symlink_fifo_and_oversized_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            valid_payload = {
                "schema_version": 1,
                "id": "custom.ok",
                "name": "OK",
                "left_click": {"argv": ["true"]},
            }
            valid_file = tdir / "ok.json"
            valid_file.write_text(json.dumps(valid_payload), encoding="utf-8")

            outside = tdir / "outside_target"
            outside.write_text(
                json.dumps({**valid_payload, "id": "custom.sym", "name": "Sym"}),
                encoding="utf-8",
            )
            (tdir / "sym.json").symlink_to(outside)

            fifo_path = tdir / "pipe.json"
            os.mkfifo(fifo_path)

            big_file = tdir / "big.json"
            big_payload = {
                **valid_payload,
                "id": "custom.big",
                "description": "X" * (MAX_MANIFEST_BYTES + 100),
            }
            big_file.write_text(json.dumps(big_payload), encoding="utf-8")

            descs = discover_declarative(tdir)
            self.assertEqual([d.id for d in descs], ["custom.ok"])

            # _load_manifest também rejeita symlink, FIFO e arquivo > MAX_MANIFEST_BYTES
            for bad in (tdir / "sym.json", fifo_path, big_file):
                self.assertEqual(DeclarativePlugin._load_manifest(bad), {})
            self.assertEqual(DeclarativePlugin._load_manifest(valid_file)["id"], "custom.ok")

    def test_svg_renderer_and_plugin_icon_reject_symlink_fifo_and_oversized_svg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            good_svg = tdir / "good.svg"
            good_svg.write_text(_VALID_SVG, encoding="utf-8")

            sym_svg = tdir / "sym.svg"
            sym_svg.symlink_to(good_svg)

            fifo_svg = tdir / "fifo.svg"
            os.mkfifo(fifo_svg)

            big_svg = tdir / "big.svg"
            big_svg.write_text(
                _VALID_SVG + (" " * (MAX_SVG_BYTES + 50)), encoding="utf-8"
            )

            self.assertFalse(render_svg_pixmap(good_svg).isNull())
            self.assertTrue(render_svg_pixmap(sym_svg).isNull())
            self.assertTrue(render_svg_pixmap(fifo_svg).isNull())
            self.assertTrue(render_svg_pixmap(big_svg).isNull())

            ic = PluginIcon()
            self.addCleanup(ic.deleteLater)
            ic.set_icon_source(str(good_svg), fallback="")
            self.assertFalse(ic.pixmap().isNull())

            ic_bad = PluginIcon()
            self.addCleanup(ic_bad.deleteLater)
            ic_bad.set_icon_source(str(sym_svg), fallback="")
            self.assertTrue(ic_bad.pixmap().isNull())
            ic_bad.set_icon_source(str(fifo_svg), fallback="")
            self.assertTrue(ic_bad.pixmap().isNull())
            ic_bad.set_icon_source(str(big_svg), fallback="")
            self.assertTrue(ic_bad.pixmap().isNull())


class TestP110LayerShellSidebarAndControllerToggle(unittest.TestCase):
    def test_sidebar_layer_shell_geometry_edges_and_slide_lifecycle(self) -> None:
        fake_ls = MagicMock()
        with patch("ui.sidebar_window.LayerShellSurface", return_value=fake_ls):
            sb = SidebarWindow(parent=None, use_layer_shell=True)
        self.addCleanup(sb.deleteLater)

        fake_ls.configure_overlay.assert_called_with("TopRight", sb.TOP_OFFSET)
        self.assertIs(sb._animation.targetObject(), sb.main_card)
        self.assertEqual(bytes(sb._animation.propertyName()), b"pos")

        initial_w = sb.width()
        self.assertEqual(initial_w, sb.main_card.width() + sb.LEFT_HOVER_MARGIN)
        self.assertEqual(sb.main_card.pos(), sb._card_offscreen_pos(sb.main_card.width(), sb.width()))

        sb.set_trigger_edge("TopLeft")
        fake_ls.configure_overlay.assert_called_with("TopLeft", sb.TOP_OFFSET)
        self.assertEqual(sb._card_onscreen_pos(), QPoint(0, 0))

        hidden_hits: list[bool] = []
        sb.hidden_fully.connect(lambda: hidden_hits.append(True))

        sb.slide_in()
        self.assertTrue(sb.is_visible)
        ok_in = _wait_until(
            lambda: sb._animation.state() != sb._animation.State.Running, timeout_ms=1000
        )
        self.assertTrue(ok_in)
        self.assertEqual(sb.main_card.pos(), QPoint(0, 0))

        # Resize dinâmico via update_app_sliders mantém largura sincronizada
        sb.update_app_sliders(
            [
                {"index": 11, "name": "Firefox", "volume": 65, "mute": False},
                {"index": 12, "name": "Spotify", "volume": 80, "mute": False},
            ]
        )
        _APP.processEvents()
        self.assertGreater(sb.width(), initial_w)

        sb.slide_out()
        self.assertFalse(sb.is_visible)
        ok_out = _wait_until(lambda: len(hidden_hits) == 1, timeout_ms=1000)
        self.assertTrue(ok_out)

    def test_controller_toggle_lazy_inits_layer_shell_and_toggles_cleanly(self) -> None:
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
        fake_mpris = MagicMock()
        fake_mpris.active_player_service = ""
        fake_mpris.active_player_name = ""

        with (
            patch("core.controller.load_config", return_value=cfg),
            patch("core.layer_shell.is_layer_shell_available", return_value=True),
            patch("ui.sidebar_window.LayerShellSurface", return_value=fake_ls),
            patch("services.audio_client.AudioClient", return_value=fake_audio),
            patch("services.mpris_client.MprisClient", return_value=fake_mpris),
        ):
            ctrl = Controller()
            self.assertFalse(ctrl._initialized)
            ctrl.Toggle()
            self.assertTrue(ctrl._initialized)
            self.assertIsNone(ctrl._anchor)
            self.assertTrue(ctrl._sidebar._use_layer_shell)
            self.assertTrue(ctrl._sidebar.is_visible)
            self.assertTrue(ctrl._survival_timer.isActive())

            ctrl.Toggle()
            self.assertFalse(ctrl._sidebar.is_visible)
            self.assertFalse(ctrl._survival_timer.isActive())
            ctrl._sidebar.deleteLater()
            ctrl.deleteLater()

    def test_fallback_slide_in_does_not_reset_geometry_at_50ms(self) -> None:
        anchor = QWidget()
        anchor.resize(800, 600)
        sb = SidebarWindow(anchor, use_layer_shell=False)
        self.addCleanup(sb.deleteLater)
        self.addCleanup(anchor.deleteLater)

        sb.slide_in()
        off_x = sb._offscreen_rect().x()
        _wait_ms(90)
        self.assertLess(sb.x(), off_x)
        sb.slide_out()


if __name__ == "__main__":
    unittest.main()
