"""PluginManager — ciclo de vida lazy, bridge de hover e sync de config dos Peeklets."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QPoint, QRect, QTimer

from core.config import save_config
from core.plugins.base import BasePlugin, PluginContext, PluginDescriptor
from core.plugins.declarative import DeclarativePlugin
from core.plugins.registry import discover_all

if TYPE_CHECKING:
    from ui.components.clickable_icon import PluginIcon
    from ui.sidebar_window import SidebarWindow


class PluginManager(QObject):
    """Gerencia importação lazy, visibilidade e interações de todos os Peeklets ativos."""

    HOVER_OPEN_DELAY_MS: int = 120
    HOVER_CLOSE_GRACE_MS: int = 220

    def __init__(self, sidebar: SidebarWindow, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._sidebar = sidebar
        self._plugins: dict[str, BasePlugin] = {}
        self._icons: dict[str, PluginIcon] = {}
        self._descriptors: dict[str, PluginDescriptor] = {}
        self._plugin_settings: dict[str, dict[str, Any]] = {}
        self._ordered_ids: list[str] = []

        self._pending_hover_id: str | None = None
        self._active_hover_id: str | None = None

        self._hover_open_timer = QTimer(self)
        self._hover_open_timer.setSingleShot(True)
        self._hover_open_timer.setInterval(self.HOVER_OPEN_DELAY_MS)
        self._hover_open_timer.timeout.connect(self._fire_hover_open)

        self._hover_close_timer = QTimer(self)
        self._hover_close_timer.setSingleShot(True)
        self._hover_close_timer.setInterval(self.HOVER_CLOSE_GRACE_MS)
        self._hover_close_timer.timeout.connect(self._fire_hover_close)

    def _get_plugin_settings(self, plugin_id: str) -> dict[str, Any]:
        return dict(self._plugin_settings.get(plugin_id, {}))

    def _save_plugin_settings(self, plugin_id: str, updates: dict[str, Any]) -> None:
        current = dict(self._plugin_settings.get(plugin_id, {}))
        current.update(updates)
        self._plugin_settings[plugin_id] = current
        save_config({"plugin_settings": self._plugin_settings})

    def _instantiate_plugin(self, desc: PluginDescriptor) -> BasePlugin | None:
        ctx = PluginContext(
            plugin_id=desc.id,
            sidebar=self._sidebar,
            get_settings_fn=self._get_plugin_settings,
            save_settings_fn=self._save_plugin_settings,
        )
        try:
            if desc.kind == "declarative":
                return DeclarativePlugin(desc, ctx)

            mod = importlib.import_module(desc.entry_point)
            factory = getattr(mod, "create_plugin", None)
            if callable(factory):
                return factory(desc, ctx)
            for attr_name in dir(mod):
                obj = getattr(mod, attr_name)
                if (
                    isinstance(obj, type)
                    and issubclass(obj, BasePlugin)
                    and obj is not BasePlugin
                ):
                    return obj(desc, ctx)
            print(f"[PEEK:Plugins] Módulo '{desc.entry_point}' sem classe BasePlugin.")
        except Exception as exc:
            print(f"[PEEK:Plugins] Erro ao carregar '{desc.id}': {exc}")
        return None

    def sync_config(
        self,
        enabled_ids: list[str],
        plugin_settings: dict[str, dict[str, Any]],
    ) -> None:
        """Sincroniza Peeklets habilitados (desabilita, instancia lazy ou reordena)."""
        self._plugin_settings = {
            k: dict(v) for k, v in plugin_settings.items() if isinstance(v, dict)
        }
        discovered = {d.id: d for d in discover_all()}
        target_ids = [pid for pid in enabled_ids if pid in discovered]

        # 1. Remove desabilitados
        for pid in list(self._plugins.keys()):
            if pid not in target_ids:
                self._teardown_single(pid)

        # 2. Instancia novos habilitados (lazy import!)
        for pid in target_ids:
            desc = discovered[pid]
            self._descriptors[pid] = desc
            if pid in self._plugins:
                continue
            plugin = self._instantiate_plugin(desc)
            if plugin is None:
                continue
            icon = plugin.create_icon(self._sidebar)
            self._connect_icon(pid, plugin, icon)
            self._plugins[pid] = plugin
            self._icons[pid] = icon

        self._ordered_ids = [pid for pid in target_ids if pid in self._plugins]
        self._push_strip_icons()

        if self._sidebar.is_visible:
            for pid in self._ordered_ids:
                self._plugins[pid].on_overlay_shown()

    def _connect_icon(self, pid: str, plugin: BasePlugin, icon: PluginIcon) -> None:
        icon.hoverEntered.connect(lambda p=pid: self._on_icon_hover_enter(p))
        icon.hoverLeft.connect(lambda p=pid: self._on_icon_hover_leave(p))
        icon.leftClicked.connect(lambda p=pid: self._on_icon_left_click(p))
        icon.rightClicked.connect(lambda p=pid: self._on_icon_right_click(p))
        icon.wheelScrolled.connect(lambda delta, p=pid: self._on_icon_wheel(p, delta))

    def _push_strip_icons(self) -> None:
        entries: list[dict[str, Any]] = []
        for pid in self._ordered_ids:
            plugin = self._plugins[pid]
            icon = self._icons[pid]
            desc = self._descriptors[pid]
            entries.append(
                {
                    "id": pid,
                    "name": desc.name,
                    "icon": icon,
                    "on_left_click": plugin.on_left_click,
                }
            )
        self._sidebar.set_plugin_icons(entries)

    def _icon_anchor_rect(self, pid: str) -> QRect:
        icon = self._icons.get(pid)
        if icon is None:
            return QRect()
        if getattr(self._sidebar, "_use_layer_shell", False):
            return QRect(icon.mapTo(self._sidebar, QPoint(0, 0)), icon.size())
        return QRect(icon.mapToGlobal(QPoint(0, 0)), icon.size())

    def _on_icon_hover_enter(self, pid: str) -> None:
        if self._sidebar.has_open_menu():
            self._pending_hover_id = None
            self._hover_open_timer.stop()
            return
        self._sidebar._window_pointer_inside = True
        self._hover_close_timer.stop()
        if self._active_hover_id == pid:
            return
        self._pending_hover_id = pid
        self._hover_open_timer.start()

    def _on_icon_hover_leave(self, pid: str) -> None:
        if self._pending_hover_id == pid:
            self._pending_hover_id = None
            self._hover_open_timer.stop()
        if self._active_hover_id == pid:
            self._hover_close_timer.start()

    def _fire_hover_open(self) -> None:
        pid = self._pending_hover_id
        self._pending_hover_id = None
        if (
            not pid
            or pid not in self._plugins
            or not self._sidebar.is_visible
            or self._sidebar.has_open_menu()
        ):
            return

        if self._active_hover_id and self._active_hover_id != pid:
            prev = self._plugins.get(self._active_hover_id)
            if prev is not None:
                prev.on_hover_leave()
            self._sidebar.close_hover_popup()

        self._active_hover_id = pid
        plugin = self._plugins[pid]
        plugin.on_hover_enter(self._icon_anchor_rect(pid))

        popup = self._sidebar._active_hover_popup
        if popup is not None:
            popup.pointer_entered.connect(self._hover_close_timer.stop)
            popup.pointer_left.connect(self._hover_close_timer.start)

    def _fire_hover_close(self) -> None:
        pid = self._active_hover_id
        self._active_hover_id = None
        if pid and pid in self._plugins:
            self._plugins[pid].on_hover_leave()
        self._sidebar.close_hover_popup()

    def _on_icon_left_click(self, pid: str) -> None:
        self._sidebar._window_pointer_inside = True
        self._hover_open_timer.stop()
        self._hover_close_timer.stop()
        self._pending_hover_id = None
        if self._active_hover_id is not None:
            self._fire_hover_close()
        self._sidebar.set_popup_source(self._icons.get(pid))
        plugin = self._plugins.get(pid)
        if plugin is not None:
            plugin.on_left_click(self._icon_anchor_rect(pid))

    def _on_icon_right_click(self, pid: str) -> None:
        self._sidebar._window_pointer_inside = True
        self._hover_open_timer.stop()
        self._hover_close_timer.stop()
        self._pending_hover_id = None
        if self._active_hover_id is not None:
            self._fire_hover_close()
        self._sidebar.set_popup_source(self._icons.get(pid))
        plugin = self._plugins.get(pid)
        if plugin is not None:
            plugin.on_right_click(self._icon_anchor_rect(pid))

    def _on_icon_wheel(self, pid: str, delta_y: int) -> None:
        plugin = self._plugins.get(pid)
        if plugin is not None:
            plugin.on_wheel(delta_y, self._icon_anchor_rect(pid))

    def _teardown_single(self, pid: str) -> None:
        if self._active_hover_id == pid:
            self._active_hover_id = None
            self._sidebar.close_hover_popup()
        plugin = self._plugins.pop(pid, None)
        if plugin is not None:
            try:
                plugin.teardown()
            except Exception as exc:
                print(f"[PEEK:Plugins] Erro no teardown de '{pid}': {exc}")
        icon = self._icons.pop(pid, None)
        if icon is not None:
            icon.hide()
            icon.setParent(None)
            icon.deleteLater()
        self._descriptors.pop(pid, None)

    def on_overlay_shown(self) -> None:
        for pid in self._ordered_ids:
            plugin = self._plugins.get(pid)
            if plugin is not None:
                plugin.on_overlay_shown()

    def on_overlay_hidden(self) -> None:
        self._hover_open_timer.stop()
        self._hover_close_timer.stop()
        self._pending_hover_id = None
        self._active_hover_id = None
        self._sidebar.close_hover_popup()
        for pid in self._ordered_ids:
            plugin = self._plugins.get(pid)
            if plugin is not None:
                plugin.on_overlay_hidden()

    def on_accent_color_changed(self, accent_color: str) -> None:
        for pid in self._ordered_ids:
            plugin = self._plugins.get(pid)
            if plugin is not None:
                plugin.on_accent_color_changed(accent_color)

    def teardown_all(self) -> None:
        self._hover_open_timer.stop()
        self._hover_close_timer.stop()
        for pid in list(self._plugins.keys()):
            self._teardown_single(pid)
        self._ordered_ids.clear()
