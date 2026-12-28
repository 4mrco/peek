"""Testes automatizados para correções de UI, sistema de Peeklets e parsers."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PySide6.QtWidgets import QApplication

from core.config import DEFAULT_CONFIG, sanitize_config
from core.plugins.builtins.bluetooth import parse_bluez_objects
from core.plugins.builtins.display_control import parse_kscreen_outputs
from core.plugins.builtins.network_vpn import (
    format_rate_bps,
    parse_nmcli_wifi_list,
    parse_proc_net_dev,
)
from core.plugins.builtins.sleep_inhibitor import parse_login1_inhibitors
from core.plugins.builtins.system_monitor import (
    SystemSnapshot,
    format_hover_summary,
    format_uptime,
    parse_proc_diskstats,
    parse_proc_meminfo,
    parse_proc_stat_cpu,
    parse_proc_swapinfo,
)
from core.plugins.declarative import clamp_timeout_ms, truncate_stdout
from core.plugins.registry import BUILTIN_DESCRIPTORS, discover_all
from ui.components.clickable_icon import PluginIcon
from ui.components.media_player import MediaPlayerWidget
from ui.sidebar_window import SidebarWindow

_APP = QApplication.instance() or QApplication([])


class TestMediaPlayerOverflow(unittest.TestCase):
    def test_long_player_and_metadata_never_stretch_width(self) -> None:
        w = MediaPlayerWidget()
        long_player = "KDE Connect — Chamada Telefônica Muito Longa Com Identificador Enorme " * 2
        long_artist = "Artista Extremamente Longo " * 6
        long_title = "Título Extremamente Longo " * 6

        w.update_player_name(long_player)
        w.update_track(long_title, long_artist)

        self.assertEqual(w.width(), MediaPlayerWidget.MEDIA_WIDTH)
        self.assertLessEqual(w.sizeHint().width(), MediaPlayerWidget.MEDIA_WIDTH)
        self.assertTrue(w._section_player.text().endswith(" ›"))
        self.assertEqual(w._section_player.toolTip(), long_player.strip())
        self.assertEqual(w._artist_label.toolTip(), long_artist)

    def test_sidebar_width_invariant_under_long_mpris_name(self) -> None:
        sb = SidebarWindow(use_layer_shell=False)
        sb.media_player.update_player_name("A" * 160)
        sb.media_player.update_track("B" * 160, "C" * 160)
        sb._sync_layout_geometry()
        self.assertLessEqual(sb.main_card.sizeHint().width(), 420)
        sb.deleteLater()


class TestConfigSanitization(unittest.TestCase):
    def test_enabled_plugins_and_settings_sanitized(self) -> None:
        raw = {
            "enabled_plugins": [
                "system_monitor",
                "system_monitor",  # dup
                "INVALID ID!",
                "custom.my_toggle",
                123,
            ]
            + [f"p.{i}" for i in range(40)],
            "plugin_settings": {
                "system_monitor": {"compact": True},
                "INVALID!": {"x": 1},
                "bluetooth": "not_a_dict",
            },
        }
        cfg = sanitize_config(raw)
        self.assertEqual(cfg["enabled_plugins"][0], "system_monitor")
        self.assertEqual(cfg["enabled_plugins"][1], "custom.my_toggle")
        self.assertEqual(len(cfg["enabled_plugins"]), 32)
        self.assertEqual(cfg["plugin_settings"], {"system_monitor": {"compact": True}})
        self.assertEqual(DEFAULT_CONFIG["enabled_plugins"], [])
        self.assertFalse(DEFAULT_CONFIG["visualizer_enabled"])
        self.assertTrue(sanitize_config({"visualizer_enabled": True})["visualizer_enabled"])


class TestPluginRegistryAndDeclarative(unittest.TestCase):
    def test_zero_eager_builtin_imports(self) -> None:
        code = (
            "import sys; import core.plugins.registry; "
            "assert not any(m.startswith('core.plugins.builtins.') for m in sys.modules)"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(len(BUILTIN_DESCRIPTORS), 6)

    def test_declarative_discovery_and_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            (pdir / "broken.json").write_text("{not valid json", encoding="utf-8")
            (pdir / "collision.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "id": "system_monitor",
                        "name": "Clash",
                        "left_click": {"argv": ["true"]},
                    }
                ),
                encoding="utf-8",
            )
            (pdir / "valid.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "id": "custom.ok",
                        "name": "Valid Peeklet",
                        "description": "OK",
                        "icon": "utilities-terminal",
                        "left_click": {"argv": ["echo", "hi"]},
                    }
                ),
                encoding="utf-8",
            )
            all_desc = discover_all(pdir)
            ids = [d.id for d in all_desc]
            self.assertIn("custom.ok", ids)
            self.assertEqual(ids.count("system_monitor"), 1)

    def test_declarative_limits(self) -> None:
        self.assertEqual(clamp_timeout_ms(10), 100)
        self.assertEqual(clamp_timeout_ms(99999), 5000)
        self.assertEqual(clamp_timeout_ms("bad"), 1500)
        out = truncate_stdout(b"x" * 5000)
        self.assertEqual(len(out), 2048)


class TestSidebarStripAndPopupGuard(unittest.TestCase):
    def test_strip_zero_and_overflow(self) -> None:
        sb = SidebarWindow(use_layer_shell=False)
        self.assertFalse(sb._plugin_strip.isVisible())

        entries = [
            {
                "id": f"p.{i}",
                "name": f"Peeklet {i}",
                "icon": PluginIcon(),
                "on_left_click": lambda _r: None,
            }
            for i in range(13)
        ]
        sb.set_plugin_icons(entries)
        self.assertFalse(sb._plugin_strip.isHidden())
        self.assertIsNotNone(sb._overflow_btn)

        sb.set_plugin_icons([])
        self.assertTrue(sb._plugin_strip.isHidden())
        self.assertIsNone(sb._overflow_btn)
        sb.deleteLater()

    def test_plugin_icon_subtle_active_and_slide_switch_no_replay(self) -> None:
        from ui.settings_window import SlideSwitch

        sw = SlideSwitch()
        sw.setChecked(True, animate=False)
        self.assertTrue(sw.isChecked())
        self.assertEqual(sw._thumb_x, 1.0)
        sw.deleteLater()

        ic = PluginIcon()
        bt_svg = Path(__file__).resolve().parent.parent / "assets" / "icons" / "glimpses" / "bluetooth.svg"
        ic.set_icon_source(str(bt_svg))
        ic.set_active_state(True, "#89b4fa")
        self.assertNotIn("background-color", ic.styleSheet())
        ic.set_dimmed(True)
        self.assertIsNotNone(ic.graphicsEffect())
        ic.deleteLater()

    def test_popup_to_popup_switch_and_hover_tolerance(self) -> None:
        from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtWidgets import QMenu, QWidget
        from ui.components.hover_popup import AnchoredHoverPopup

        popup = AnchoredHoverPopup()
        margins = popup.layout().contentsMargins()
        self.assertEqual((margins.left(), margins.top(), margins.right(), margins.bottom()), (0, 0, 0, 0))
        popup.deleteLater()

        anchor = QWidget()
        anchor.resize(400, 300)
        anchor.show()
        sb = SidebarWindow(anchor, use_layer_shell=False)
        sb._is_visible = True
        ic1 = PluginIcon()
        ic2 = PluginIcon()
        clicked = {"ic1": 0, "ic2": 0}
        ic1.leftClicked.connect(lambda: clicked.__setitem__("ic1", clicked["ic1"] + 1))
        ic2.leftClicked.connect(lambda: clicked.__setitem__("ic2", clicked["ic2"] + 1))
        sb.set_plugin_icons([
            {"id": "p1", "name": "P1", "icon": ic1, "on_left_click": lambda _r: None},
            {"id": "p2", "name": "P2", "icon": ic2, "on_left_click": lambda _r: None},
        ])
        sb.resize(sb.sizeHint())
        sb.show()
        _APP.processEvents()

        menu = QMenu(sb)
        menu.addAction("Item")
        sb.set_popup_source(ic1)
        sb._tracked_menus.append(menu)
        sb._window_pointer_inside = False

        # Clique em ic2 com menu de ic1 aberto deve manter _window_pointer_inside e disparar ic2
        ic2_center_local = ic2.mapTo(sb, QPoint(ic2.width() // 2, ic2.height() // 2))
        ic2_center_global = sb.mapToGlobal(ic2_center_local)
        ev = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(menu.mapFromGlobal(ic2_center_global)),
            QPointF(ic2_center_global),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        sb.eventFilter(menu, ev)
        self.assertTrue(sb.is_pointer_inside_surface())
        import time
        time.sleep(0.02)
        _APP.processEvents()
        self.assertEqual(clicked["ic2"], 1)

        # Clique na própria origem ic1 não deve reabrir ic1
        ic1_center_local = ic1.mapTo(sb, QPoint(ic1.width() // 2, ic1.height() // 2))
        ic1_center_global = sb.mapToGlobal(ic1_center_local)
        ev1 = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(menu.mapFromGlobal(ic1_center_global)),
            QPointF(ic1_center_global),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        sb.eventFilter(menu, ev1)
        time.sleep(0.02)
        _APP.processEvents()
        self.assertEqual(clicked["ic1"], 0)
        sb.deleteLater()
        anchor.deleteLater()

    def test_hover_popup_blocked_and_leave_grace_when_menu_open(self) -> None:
        from PySide6.QtCore import QEvent, QPoint, QRect
        from PySide6.QtWidgets import QLabel, QMenu, QWidget
        from core.plugins.manager import PluginManager

        anchor = QWidget()
        anchor.resize(400, 300)
        sb = SidebarWindow(anchor, use_layer_shell=False)
        sb._is_visible = True
        pm = PluginManager(sb)
        pm.sync_config(["sleep_inhibitor"], {})

        # Open a Subtle Panel QMenu
        menu = sb.build_context_menu()
        menu.addAction("Item")
        sb.popup_menu(menu, QPoint(50, 50))
        self.assertTrue(sb.has_open_menu())

        # Hover enter & hover popup attempt while QMenu is open must be suppressed
        pm._on_icon_hover_enter("sleep_inhibitor")
        self.assertFalse(pm._hover_open_timer.isActive())
        pm._pending_hover_id = "sleep_inhibitor"
        pm._fire_hover_open()
        self.assertIsNone(sb._active_hover_popup)
        self.assertIsNone(sb.show_hover_popup(QLabel("x"), QRect(0, 0, 18, 18)))

        # Immediate Leave on QMenu right after opening (< 0.25s grace) must not arm away timer
        sb._window_pointer_inside = False
        sb.eventFilter(menu, QEvent(QEvent.Type.Leave))
        self.assertFalse(sb._menu_away_timer.isActive())

        # Reopening a second QMenu closes the first cleanly and keeps tracking healthy
        menu2 = sb.build_context_menu()
        menu2.addAction("Item 2")
        sb.popup_menu(menu2, QPoint(50, 50))
        self.assertIn(menu2, sb._tracked_menus)
        self.assertFalse(sb._menu_away_timer.isActive())

        menu2.close()
        pm.teardown_all()
        sb.deleteLater()
        anchor.deleteLater()

    def test_subtle_menu_tolerance_is_transparent_margin_inside_surface(self) -> None:
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtWidgets import QWidget

        anchor = QWidget()
        anchor.resize(400, 300)
        sb = SidebarWindow(anchor, use_layer_shell=False)
        sb._is_visible = True
        tol = sb.POPUP_HOVER_TOLERANCE_PX

        menu = sb.build_context_menu()
        menu.addAction("Item A")
        sub = menu.addMenu("Sub")
        sub.addAction("S1")
        sb.popup_menu(menu, QPoint(100, 100))
        _APP.processEvents()

        for m in (menu, sub):
            self.assertTrue(m.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground))
            self.assertTrue(bool(m.windowFlags() & Qt.WindowType.NoDropShadowWindowHint))
            self.assertTrue(bool(m.property("_peek_no_shadow_styled")))
        # Cartão visível alinhado ao ponto pedido; margem é parte da superfície do menu
        self.assertEqual(menu.geometry().topLeft(), QPoint(100 - tol, 100 - tol))
        img = menu.grab().toImage()
        self.assertTrue(
            all(img.pixelColor(x, y).alpha() == 0 for x in range(tol - 1) for y in range(img.height()))
        )
        self.assertEqual(img.pixelColor(tol, img.height() // 2).alpha(), 255)
        # Hover popups não têm tolerância adicional
        from ui.components.hover_popup import AnchoredHoverPopup
        self.assertEqual(AnchoredHoverPopup.HOVER_MARGIN_X, 0)

        menu.close()
        sb.deleteLater()
        anchor.deleteLater()

    def test_subtle_menu_margin_overlap_exit_and_cancel_auto_dismiss(self) -> None:
        import time
        from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtWidgets import QWidget

        anchor = QWidget()
        anchor.resize(500, 400)
        anchor.show()
        sb = SidebarWindow(anchor, use_layer_shell=False)
        sb._is_visible = True
        ic = PluginIcon()
        sb.set_plugin_icons([{"id": "p1", "name": "P1", "icon": ic, "on_left_click": lambda _r: None}])
        sb.resize(sb.sizeHint())
        sb.show()
        _APP.processEvents()

        def _open_on_click() -> None:
            m = sb.build_context_menu()
            m.addAction("Item 1")
            sb.set_popup_source(ic)
            sb.popup_menu(m, ic.mapToGlobal(QPoint(0, ic.height() + 4)))

        ic.leftClicked.connect(_open_on_click)
        ev_press = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(5, 5),
            QPointF(ic.mapToGlobal(QPoint(5, 5))),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        _APP.sendEvent(ic, ev_press)
        # Wayland sends Leave on SidebarWindow when popup maps
        sb._window_pointer_inside = False
        _APP.processEvents()
        self.assertFalse(sb.is_pointer_inside_surface())
        self.assertTrue(sb.has_open_menu())

        menu = sb._tracked_menus[0]
        # Move inside top 20px transparent margin overlapping SidebarWindow.rect()
        overlap_local = QPoint(sb.POPUP_HOVER_TOLERANCE_PX + 10, 4)
        overlap_global = menu.mapToGlobal(overlap_local)
        self.assertTrue(sb.rect().contains(sb.mapFromGlobal(overlap_global)))
        ev_move = QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(overlap_local),
            QPointF(overlap_global),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        sb.eventFilter(menu, ev_move)
        self.assertFalse(sb.is_pointer_inside_surface())

        # Past grace period, Leave arms _menu_away_timer; Enter cancels it; Leave + timeout retracts
        sb._menu_opened_at = time.monotonic() - 1.0
        sb.eventFilter(menu, QEvent(QEvent.Type.Leave))
        self.assertTrue(sb._menu_away_timer.isActive())

        sb.eventFilter(menu, QEvent(QEvent.Type.Enter))
        self.assertFalse(sb._menu_away_timer.isActive())

        sb.eventFilter(menu, QEvent(QEvent.Type.Leave))
        self.assertTrue(sb._menu_away_timer.isActive())
        sb._on_menu_away_timeout()
        _APP.processEvents()
        self.assertFalse(sb.is_visible)
        self.assertFalse(sb.has_open_menu())
        sb.deleteLater()
        anchor.deleteLater()

    def test_subtle_menu_deferred_grace_leave_arms_timer(self) -> None:
        from PySide6.QtCore import QEvent, QPoint
        from PySide6.QtWidgets import QWidget

        anchor = QWidget()
        anchor.resize(400, 300)
        sb = SidebarWindow(anchor, use_layer_shell=False)
        sb._is_visible = True
        menu = sb.build_context_menu()
        menu.addAction("Item")
        sb.popup_menu(menu, QPoint(60, 60))
        _APP.processEvents()

        sb._window_pointer_inside = False
        sb.eventFilter(menu, QEvent(QEvent.Type.Leave))
        self.assertFalse(sb._menu_away_timer.isActive())
        self.assertTrue(sb._menu_grace_timer.isActive())

        sb._menu_opened_at -= 0.5
        sb._menu_grace_timer.stop()
        sb._check_menu_away()
        self.assertTrue(sb._menu_away_timer.isActive())

        menu.close()
        sb.deleteLater()
        anchor.deleteLater()

    def test_controller_outside_click_and_inside_sidebar_click_dismissal(self) -> None:
        from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtWidgets import QWidget
        from core.controller import Controller

        anchor = QWidget()
        anchor.resize(500, 400)
        anchor.show()
        sb = SidebarWindow(anchor, use_layer_shell=False)
        sb._is_visible = True
        ic1 = PluginIcon()
        ic2 = PluginIcon()
        clicks = {"ic1": 0, "ic2": 0}
        ic1.leftClicked.connect(lambda: clicks.__setitem__("ic1", clicks["ic1"] + 1))
        ic2.leftClicked.connect(lambda: clicks.__setitem__("ic2", clicks["ic2"] + 1))
        sb.set_plugin_icons([
            {"id": "p1", "name": "P1", "icon": ic1, "on_left_click": lambda _r: None},
            {"id": "p2", "name": "P2", "icon": ic2, "on_left_click": lambda _r: None},
        ])
        sb.resize(sb.sizeHint())
        sb.show()
        _APP.processEvents()

        ctrl = Controller()
        ctrl._sidebar = sb
        sb.menu_opened.connect(ctrl._on_menu_opened)
        sb.menu_closed.connect(ctrl._on_menu_closed)
        sb.mouse_entered.connect(ctrl._on_mouse_entered)
        sb.mouse_left.connect(ctrl._schedule_hide)

        # 1) Outside click (xdg_popup.popup_done equivalent) with pointer outside PEEK
        m1 = sb.build_context_menu()
        m1.addAction("A")
        sb.set_popup_source(ic1)
        sb.popup_menu(m1, QPoint(200, 200))
        _APP.processEvents()
        self.assertTrue(ctrl._menu_open)
        sb.eventFilter(m1, QEvent(QEvent.Type.Enter))
        sb.eventFilter(m1, QEvent(QEvent.Type.Leave))
        m1.close()
        _APP.processEvents()
        self.assertFalse(ctrl._menu_open)
        self.assertTrue(ctrl._hide_timer.isActive())
        ctrl._hide_timer.stop()

        # 2) Click inside 20px transparent margin outside SidebarWindow closes menu and arms hide_timer
        m2 = sb.build_context_menu()
        m2.addAction("B")
        sb.set_popup_source(ic1)
        sb.popup_menu(m2, QPoint(sb.width() + 40, sb.height() + 40))
        _APP.processEvents()
        margin_out_local = QPoint(4, 4)
        margin_out_global = m2.mapToGlobal(margin_out_local)
        self.assertFalse(sb.rect().contains(sb.mapFromGlobal(margin_out_global)))
        ev_out = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(margin_out_local),
            QPointF(margin_out_global),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        consumed = sb.eventFilter(m2, ev_out)
        _APP.processEvents()
        self.assertTrue(consumed)
        self.assertFalse(sb.has_open_menu())
        self.assertFalse(ctrl._menu_open)
        self.assertTrue(ctrl._hide_timer.isActive())
        ctrl._hide_timer.stop()

        # 3) Click inside SidebarWindow (in top 20px transparent margin over ic2): keeps PEEK open, replays ic2 once
        m3 = sb.build_context_menu()
        m3.addAction("C")
        sb.set_popup_source(ic1)
        ic2_global = sb.mapToGlobal(ic2.mapTo(sb, QPoint(ic2.width() // 2, ic2.height() // 2)))
        sb.popup_menu(m3, ic2_global + QPoint(-10, 10))
        _APP.processEvents()
        ev_ic2 = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(m3.mapFromGlobal(ic2_global)),
            QPointF(ic2_global),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        consumed_ic2 = sb.eventFilter(m3, ev_ic2)
        _APP.processEvents()
        self.assertTrue(consumed_ic2)
        self.assertTrue(sb.is_pointer_inside_surface())
        self.assertFalse(ctrl._hide_timer.isActive())
        self.assertEqual(clicks["ic2"], 1)
        self.assertEqual(clicks["ic1"], 0)

        sb.deleteLater()
        anchor.deleteLater()

    def test_submenu_hide_and_rapid_reopen_preserve_state(self) -> None:
        import time
        from PySide6.QtCore import QEvent, QPoint
        from PySide6.QtWidgets import QWidget

        anchor = QWidget()
        anchor.resize(400, 300)
        sb = SidebarWindow(anchor, use_layer_shell=False)
        sb._is_visible = True
        ic1 = PluginIcon()
        ic2 = PluginIcon()

        menu = sb.build_context_menu()
        menu.addAction("Root")
        sub = menu.addMenu("Sub")
        sub.addAction("Leaf")
        sb.set_popup_source(ic1)
        sb.popup_menu(menu, QPoint(80, 80))
        _APP.processEvents()
        self.assertIn(sub, sb._tracked_menus)

        sb._menu_opened_at = time.monotonic() - 1.0
        sb.eventFilter(menu, QEvent(QEvent.Type.Enter))
        sb.eventFilter(sub, QEvent(QEvent.Type.Enter))
        sb.eventFilter(sub, QEvent(QEvent.Type.Hide))
        sb.eventFilter(menu, QEvent(QEvent.Type.Leave))
        self.assertFalse(sb._hovered_menus)
        self.assertTrue(sb._menu_away_timer.isActive())

        # Rapid switch to menu2 keeps ic2 as popup_source_widget and clean _active_popups == 1
        menu2 = sb.build_context_menu()
        menu2.addAction("Next")
        sb.set_popup_source(ic2)
        sb.popup_menu(menu2, QPoint(90, 90))
        _APP.processEvents()
        self.assertIs(sb._popup_source_widget, ic2)
        self.assertEqual(sb._active_popups, 1)
        self.assertEqual(sb._tracked_menus, [menu2])

        menu2.close()
        _APP.processEvents()
        self.assertEqual(sb._active_popups, 0)
        self.assertIsNone(sb._popup_source_widget)
        sb.deleteLater()
        anchor.deleteLater()

    def test_hover_enter_does_not_mark_pointer_inside_when_menu_open(self) -> None:
        from PySide6.QtCore import QPoint
        from PySide6.QtWidgets import QWidget
        from core.plugins.manager import PluginManager

        anchor = QWidget()
        anchor.resize(400, 300)
        sb = SidebarWindow(anchor, use_layer_shell=False)
        sb._is_visible = True
        pm = PluginManager(sb)
        pm.sync_config(["sleep_inhibitor"], {})

        menu = sb.build_context_menu()
        menu.addAction("Item")
        sb.popup_menu(menu, QPoint(50, 50))
        sb._window_pointer_inside = False

        pm._on_icon_hover_enter("sleep_inhibitor")
        self.assertFalse(sb.is_pointer_inside_surface())

        menu.close()
        pm.teardown_all()
        sb.deleteLater()
        anchor.deleteLater()

    def test_subtle_menu_reopens_after_slide_out_and_deferred_delete(self) -> None:
        from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
        from PySide6.QtWidgets import QWidget

        anchor = QWidget()
        anchor.resize(400, 300)
        sb = SidebarWindow(anchor, use_layer_shell=False)

        for cycle in range(3):
            sb._is_visible = True
            menu = sb.build_context_menu()
            menu.addAction(f"Item {cycle}")
            sub = menu.addMenu(f"Sub {cycle}")
            sub.setStyleSheet(menu.styleSheet())
            sub.addAction(f"Leaf {cycle}")
            sb.popup_menu(menu, QPoint(60, 60))
            _APP.processEvents()

            self.assertTrue(sb.has_open_menu())
            for m in (menu, sub):
                self.assertTrue(m.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground))
                self.assertTrue(bool(m.windowFlags() & Qt.WindowType.NoDropShadowWindowHint))
                self.assertTrue(bool(m.property("_peek_no_shadow_styled")))

            sb.slide_out()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            _APP.processEvents()
            self.assertFalse(sb.has_open_menu())

        sb.deleteLater()
        anchor.deleteLater()

    def test_caffeine_display_name_preserves_sleep_inhibitor_id(self) -> None:
        from core.plugins.base import PluginContext
        from core.plugins.builtins.sleep_inhibitor import SleepInhibitorPlugin

        desc = next(d for d in BUILTIN_DESCRIPTORS if d.id == "sleep_inhibitor")
        self.assertEqual(desc.name, "Caffeine")
        self.assertEqual(desc.entry_point, "core.plugins.builtins.sleep_inhibitor")

        sb = SidebarWindow(use_layer_shell=False)
        ctx = PluginContext("sleep_inhibitor", sb, lambda _: {}, lambda _id, _u: None)
        plugin = SleepInhibitorPlugin(desc, ctx)
        self.assertTrue(plugin._status_text().startswith("Caffeine:"))
        plugin.teardown()
        sb.deleteLater()


class TestBuiltinParsers(unittest.TestCase):
    def test_system_monitor_parsers(self) -> None:
        self.assertEqual(parse_proc_stat_cpu("cpu  100 0 50 850 0 0 0 0\n"), (150, 1000))
        mem = parse_proc_meminfo("MemTotal:       16777216 kB\nMemAvailable:    8388608 kB\n")
        self.assertIsNotNone(mem)
        self.assertAlmostEqual(mem[0], 8.0, places=2)
        self.assertAlmostEqual(mem[1], 16.0, places=2)
        self.assertEqual(
            parse_proc_diskstats(" 259 0 nvme0n1 1 0 100 0 1 0 200 0\n   8 0 sda1 1 0 50 0 1 0 50 0\n"),
            (100, 200),
        )
        self.assertEqual(format_uptime(3665), "1h 1m")

    def test_system_monitor_swap_and_no_swap(self) -> None:
        swap = parse_proc_swapinfo("SwapTotal:      16777216 kB\nSwapFree:       12582912 kB\n")
        self.assertIsNotNone(swap)
        self.assertAlmostEqual(swap[0], 4.0, places=2)
        self.assertAlmostEqual(swap[1], 16.0, places=2)

        self.assertIsNone(parse_proc_swapinfo("SwapTotal:             0 kB\nSwapFree:              0 kB\n"))
        self.assertIsNone(parse_proc_swapinfo("MemTotal:       16777216 kB\n"))

        snap_with_swap = SystemSnapshot(
            cpu_pct=12.0, cpu_temp_c=50.0, gpu_pct=5.0, gpu_temp_c=40.0,
            ram_used_gib=4.0, ram_total_gib=16.0,
            swap_used_gib=1.2, swap_total_gib=15.0,
            disk_read_mb_s=0.0, disk_write_mb_s=0.0,
            bat_pct=None, bat_status=None, bat_watts=None, bat_eta_min=None,
            fan_rpm=None, uptime_s=120, top_procs=[],
        )
        summary_swap = format_hover_summary(snap_with_swap)
        self.assertIn("RAM: 4.0/16.0 GiB", summary_swap)
        self.assertIn("Swap: 1.2/15.0 GiB", summary_swap)

        snap_no_swap = SystemSnapshot(
            cpu_pct=12.0, cpu_temp_c=50.0, gpu_pct=5.0, gpu_temp_c=40.0,
            ram_used_gib=4.0, ram_total_gib=16.0,
            swap_used_gib=None, swap_total_gib=None,
            disk_read_mb_s=0.0, disk_write_mb_s=0.0,
            bat_pct=None, bat_status=None, bat_watts=None, bat_eta_min=None,
            fan_rpm=None, uptime_s=120, top_procs=[],
        )
        self.assertNotIn("Swap:", format_hover_summary(snap_no_swap))

    def test_display_control_parser(self) -> None:
        raw = json.dumps(
            {
                "outputs": [
                    {"name": "eDP-1", "connected": True, "enabled": True, "scale": 1.25, "currentModeId": "1", "modes": []},
                    {"name": "HDMI-A-1", "connected": False, "enabled": False},
                ]
            }
        )
        outs = parse_kscreen_outputs(raw)
        self.assertEqual(len(outs), 1)
        self.assertEqual(outs[0]["name"], "eDP-1")

    def test_sleep_inhibitor_parser(self) -> None:
        raw = json.dumps({"data": [[["sleep", "Brave", "Downloading", "delay", 1000, 42]]]})
        parsed = parse_login1_inhibitors(raw)
        self.assertEqual(parsed, [("Brave", "sleep", "delay")])

    def test_bluez_parser(self) -> None:
        raw = json.dumps(
            {
                "data": [
                    {
                        "/org/bluez/hci0": {
                            "org.bluez.Adapter1": {"Powered": {"type": "b", "data": True}}
                        },
                        "/org/bluez/hci0/dev_AA": {
                            "org.bluez.Device1": {
                                "Paired": {"type": "b", "data": True},
                                "Connected": {"type": "b", "data": True},
                                "Alias": {"type": "s", "data": "WH-1000XM5"},
                            },
                            "org.bluez.Battery1": {"Percentage": {"type": "y", "data": 85}},
                        },
                    }
                ]
            }
        )
        adapter, powered, devs = parse_bluez_objects(raw)
        self.assertEqual(adapter, "/org/bluez/hci0")
        self.assertTrue(powered)
        self.assertEqual(len(devs), 1)
        self.assertEqual(devs[0].battery_pct, 85)

    def test_network_parsers(self) -> None:
        net_txt = "Inter-|\n face |\nlo: 999 0 0 0 0 0 0 0 999\nwlp2s0: 1000 0 0 0 0 0 0 0 2000\n"
        self.assertEqual(parse_proc_net_dev(net_txt), (1000, 2000))
        self.assertEqual(format_rate_bps(2048), "2 KB/s")
        wifi = parse_nmcli_wifi_list(" :Cafe:40:WPA2\n*:Casa:88:WPA2\n")
        self.assertEqual(wifi[0][1], "Casa")
        self.assertTrue(wifi[0][0])

    def test_hover_popup_closes_on_sidebar_window_leave(self) -> None:
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QApplication, QLabel
        from ui.sidebar_window import SidebarWindow

        sb = SidebarWindow()
        sb.show()
        QApplication.processEvents()
        popup = sb.show_hover_popup(QLabel("50%"), sb.rect())
        self.assertIsNotNone(popup)
        left_events = []
        popup.pointer_left.connect(lambda: left_events.append(1))

        # Pointer inside popup: sidebar leave must NOT force-emit pointer_left
        popup._pointer_inside = True
        sb.eventFilter(sb.windowHandle(), QEvent(QEvent.Type.Leave))
        self.assertEqual(len(left_events), 0)

        # Pointer outside popup: sidebar leave MUST emit pointer_left so hover close timer starts
        popup._pointer_inside = False
        sb.eventFilter(sb.windowHandle(), QEvent(QEvent.Type.Leave))
        self.assertEqual(len(left_events), 1)

        sb.close_hover_popup()
        sb.close()

    def test_static_wayland_and_audio_safety(self) -> None:
        script = Path(__file__).resolve().parent.parent / "docs" / "verify_arch.py"
        if not script.is_file():
            self.skipTest("local docs/verify_arch.py not present")
        proc = subprocess.run(
            [sys.executable, str(script)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class TestDividerAndAudioVisualizer(unittest.TestCase):
    def test_vertical_divider_independent_and_theme_gradient(self) -> None:
        sb = SidebarWindow(use_layer_shell=False)
        sb.resize(sb.sizeHint())
        sb.show()
        _APP.processEvents()

        div = sb._section_divider
        self.assertTrue(div.isVisible())
        self.assertEqual(div.width(), 1)
        self.assertGreater(div.height(), 20)

        sb.apply_appearance("#1e1e2e", "#89b4fa", 90)
        dark_rgb = div._base_rgb
        sb.apply_appearance("#eff1f5", "#89b4fa", 90)
        light_rgb = div._base_rgb
        self.assertNotEqual(dark_rgb, light_rgb)

        from PySide6.QtGui import QImage
        from ui.sidebar_window import _VerticalGradientDivider
        sb.apply_appearance("#1e1e2e", "#cba6f7", 92)
        sb.set_trigger_edge("TopLeft")
        self.assertTrue(div.isVisible())

        # Renderiza uma instância isolada transparente para validar o gradiente vertical real
        standalone = _VerticalGradientDivider()
        standalone.set_theme_colors("#1e1e2e", "#cba6f7", 92)
        standalone.resize(1, div.height())
        img = QImage(standalone.size(), QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(0)
        standalone.render(img)
        self.assertEqual(img.pixelColor(0, 0).alpha(), 0)
        self.assertEqual(img.pixelColor(0, img.height() - 1).alpha(), 0)
        self.assertGreater(img.pixelColor(0, img.height() // 2).alpha(), 0)
        standalone.deleteLater()

        sb.close()
        sb.deleteLater()

    def test_visualizer_matching_no_silent_fallback(self) -> None:
        from services.audio_visualizer import (
            apply_envelope,
            compute_spectrum_bands,
            match_pipewire_stream,
            parse_pw_dump_streams,
        )
        import numpy as np

        raw = json.dumps(
            [
                {
                    "id": 96,
                    "type": "PipeWire:Interface:Node",
                    "info": {
                        "props": {
                            "media.class": "Stream/Output/Audio",
                            "node.name": "Antigravity",
                            "application.name": "Antigravity",
                            "application.process.binary": "antigravity-app",
                            "application.process.id": "12220",
                            "object.serial": 267,
                        }
                    },
                },
                {
                    "id": 200,
                    "type": "PipeWire:Interface:Port",
                    "info": {"props": {"node.id": 96, "port.direction": "out", "port.name": "output_FL"}},
                },
                {
                    "id": 201,
                    "type": "PipeWire:Interface:Port",
                    "info": {"props": {"node.id": 96, "port.direction": "out", "port.name": "output_FR"}},
                },
                {
                    "id": 57,
                    "type": "PipeWire:Interface:Node",
                    "info": {
                        "props": {
                            "media.class": "Audio/Sink",
                            "node.name": "alsa_output.usb",
                        }
                    },
                },
            ]
        )
        streams = parse_pw_dump_streams(raw)
        self.assertEqual(len(streams), 1)
        self.assertEqual(streams[0]["output_ports"], ["Antigravity:output_FL", "Antigravity:output_FR"])

        # Match via nome/binário mesmo quando PID filho difere do PID MPRIS
        matched = match_pipewire_stream(
            "org.mpris.MediaPlayer2.chromium.instance11589",
            "Antigravity",
            11589,
            streams,
        )
        self.assertIsNotNone(matched)
        self.assertEqual(matched["id"], 96)

        # Sem match: retorna None (NUNCA faz fallback para sink ou stream errado)
        unmatched = match_pipewire_stream(
            "org.mpris.MediaPlayer2.spotify",
            "Spotify",
            99999,
            streams,
        )
        self.assertIsNone(unmatched)

        # FFT + AGC (inclusive em volume baixo como ~0.005) + silêncio
        t = np.linspace(0, 2048 / 48000, 2048, endpoint=False, dtype=np.float32)
        quiet_sine = (0.005 * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)
        bands = compute_spectrum_bands(quiet_sine, 48000, 20)
        self.assertEqual(len(bands), 20)
        self.assertGreater(max(bands), 0.7)
        silence_bands = compute_spectrum_bands(np.zeros(2048, dtype=np.float32), 48000, 20)
        self.assertEqual(max(silence_bands), 0.0)
        env = apply_envelope([0.0] * 20, bands)
        self.assertTrue(all(0.0 <= v <= 1.0 for v in env))

    def test_visualizer_lifecycle_and_media_player_layout_neutrality(self) -> None:
        from unittest.mock import patch
        from services.audio_visualizer import AudioVisualizer

        vis = AudioVisualizer()
        self.assertFalse(vis.is_capturing)
        self.assertFalse(vis._frame_timer.isActive())

        # Desabilitado ou oculto: não deve chamar pw-dump nem ativar timer
        with patch.object(vis, "_query_pipewire_streams", return_value=[]) as q_mock:
            vis.set_mpris_state("org.mpris.MediaPlayer2.spotify", "Spotify", True)
            vis.set_overlay_visible(True)  # ainda desabilitado
            self.assertEqual(q_mock.call_count, 0)
            self.assertFalse(vis._frame_timer.isActive())

            vis.set_enabled(True)  # habilitado + visível + tocando -> tenta match assíncrono, sem fallback
            import time
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and (q_mock.call_count < 1 or vis.status != "unavailable"):
                _APP.processEvents()
                time.sleep(0.01)
            _APP.processEvents()
            self.assertGreaterEqual(q_mock.call_count, 1)
            self.assertEqual(vis.status, "unavailable")
            self.assertFalse(vis.is_capturing)
            self.assertFalse(vis._frame_timer.isActive())

            vis.set_overlay_visible(False)
            self.assertFalse(vis._frame_timer.isActive())
            self.assertEqual(vis.status, "inactive")
        vis.stop()

        mp = MediaPlayerWidget()
        base_w = mp.sizeHint().width()
        base_h = mp.sizeHint().height()
        mp.set_visualizer_enabled(True)
        mp.set_overlay_visible(True)
        mp.update_player_name("Spotify")
        mp.update_visualizer_status("unavailable")
        self.assertIn("sem fallback global", mp._section_player.toolTip())
        mp.update_spectrum([0.4] * 20)
        self.assertEqual(mp.sizeHint().width(), base_w)
        self.assertEqual(mp.sizeHint().height(), base_h)
        self.assertFalse(mp._spectrum_bars.isHidden())
        collapsed_bottom = mp._spectrum_bars.geometry().bottom()
        mp._seek_slider.set_groove_height(14)
        expanded_bottom = mp._spectrum_bars.geometry().bottom()
        self.assertLess(expanded_bottom, collapsed_bottom)
        mp.set_visualizer_enabled(False)
        self.assertTrue(mp._spectrum_bars.isHidden())
        mp.deleteLater()


class TestMprisNavigationCaps(unittest.TestCase):
    def test_navigation_caps_dim_prev_next(self) -> None:
        from unittest.mock import MagicMock, patch
        from services.mpris_client import MprisClient

        mp = MediaPlayerWidget()
        mp.update_navigation_caps(False, True)
        self.assertFalse(mp._btn_prev.isEnabled())
        self.assertTrue(mp._btn_next.isEnabled())
        self.assertIn("voltar", mp._btn_prev.toolTip())
        self.assertEqual(mp._btn_next.toolTip(), "")

        mp.update_navigation_caps(True, False)
        self.assertTrue(mp._btn_prev.isEnabled())
        self.assertFalse(mp._btn_next.isEnabled())
        self.assertEqual(mp._btn_prev.toolTip(), "")
        self.assertIn("avançar", mp._btn_next.toolTip())
        mp.deleteLater()

        mock_res = MagicMock(returncode=0, stdout="b false\nb true\n")
        with patch.object(MprisClient, "_discover_player"):
            client = MprisClient()
        client._player_service = "org.mpris.MediaPlayer2.brave.instance1"
        with patch("services.mpris_client.subprocess.run", return_value=mock_res):
            self.assertEqual(client._read_navigation_caps(), (False, True))
        mock_err = MagicMock(returncode=1, stdout="")
        with patch("services.mpris_client.subprocess.run", return_value=mock_err):
            self.assertEqual(client._read_navigation_caps(), (True, True))
        client.deleteLater()


class TestMicGainMenuAndAudio(unittest.TestCase):
    def test_mic_menu_gain_buttons_emit_and_update_label(self) -> None:
        from PySide6.QtCore import QPoint
        from PySide6.QtWidgets import QLabel, QPushButton, QWidget

        anchor = QWidget()
        anchor.resize(400, 300)
        sb = SidebarWindow(anchor, use_layer_shell=False)
        sb._is_visible = True
        deltas: list[int] = []
        sb.mic_gain_adjusted.connect(deltas.append)

        sb.show_mic_menu(
            [{"name": "alsa_input.test", "description": "Test Mic", "is_default": True}],
            False,
            QPoint(50, 50),
            mic_volume=100,
        )
        _APP.processEvents()

        self.assertTrue(sb.has_open_menu())
        menu = sb._tracked_menus[0]
        btn_minus = menu.findChild(QPushButton, "micGainMinus")
        btn_plus = menu.findChild(QPushButton, "micGainPlus")
        lbl_gain = menu.findChild(QLabel, "micGainLabel")
        self.assertIsNotNone(btn_minus)
        self.assertIsNotNone(btn_plus)
        self.assertIsNotNone(lbl_gain)
        self.assertEqual(lbl_gain.text(), "Ganho: 100%")

        btn_plus.click()
        self.assertEqual(lbl_gain.text(), "Ganho: 105%")
        btn_minus.click()
        btn_minus.click()
        self.assertEqual(lbl_gain.text(), "Ganho: 95%")
        self.assertEqual(deltas, [5, -5, -5])

        menu.close()
        sb.deleteLater()
        anchor.deleteLater()

    def test_audio_worker_adjust_and_set_mic_volume(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        from services.audio_client import _AudioWorker

        worker = _AudioWorker()
        src = SimpleNamespace(name="alsa_input.test", volume=SimpleNamespace(values=[0.8, 0.8]), mute=0)
        fake_pulse = MagicMock()
        fake_pulse.__enter__.return_value = fake_pulse
        fake_pulse.__exit__.return_value = False
        fake_pulse.server_info.return_value = SimpleNamespace(default_source_name="alsa_input.test")
        fake_pulse.source_list.return_value = [src]

        emitted: list[int] = []
        worker.mic_volume_changed.connect(emitted.append)

        with patch("services.audio_client.pulsectl.Pulse", return_value=fake_pulse) as pulse_cls:
            new_vol = worker.adjust_mic_volume(10)
            self.assertEqual(new_vol, 90)
            self.assertEqual(worker.get_mic_volume(), 90)
            pulse_cls.assert_called_with("peek-mic-writer")
            fake_pulse.volume_set.assert_called_once()

            worker.set_mic_volume(200)
            self.assertEqual(worker.get_mic_volume(), 150)

            worker.set_mic_volume(-10)
            self.assertEqual(worker.get_mic_volume(), 0)

        self.assertEqual(emitted, [90, 150, 0])


if __name__ == "__main__":
    unittest.main()
