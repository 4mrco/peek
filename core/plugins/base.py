"""Contratos base dos Peeklets (plugins built-in e declarativos)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Literal

from PySide6.QtCore import QObject, QPoint, QRect
from PySide6.QtWidgets import QMenu, QWidget

if TYPE_CHECKING:
    from ui.components.clickable_icon import PluginIcon
    from ui.components.hover_popup import AnchoredHoverPopup
    from ui.sidebar_window import SidebarWindow


@dataclass(frozen=True)
class PluginDescriptor:
    """Metadados leves de descoberta (zero imports de módulos built-in)."""

    id: str
    name: str
    description: str
    icon: str
    kind: Literal["builtin", "declarative"]
    capabilities: tuple[str, ...]
    entry_point: str
    manifest: dict[str, Any] | None = field(
        default=None, repr=False, compare=False, hash=False
    )


class PluginContext:
    """Interface controlada exposta pelo host (SidebarWindow + Config) a cada Peeklet."""

    def __init__(
        self,
        plugin_id: str,
        sidebar: SidebarWindow,
        get_settings_fn: Callable[[str], dict[str, Any]],
        save_settings_fn: Callable[[str, dict[str, Any]], None],
    ) -> None:
        self._plugin_id = plugin_id
        self._sidebar = sidebar
        self._get_settings_fn = get_settings_fn
        self._save_settings_fn = save_settings_fn

    @property
    def plugin_id(self) -> str:
        return self._plugin_id

    @property
    def qt_parent(self) -> QObject | None:
        return self._sidebar if isinstance(self._sidebar, QObject) else None

    @property
    def accent_color(self) -> str:
        return self._sidebar.accent_color

    @property
    def trigger_edge(self) -> str:
        return self._sidebar.trigger_edge

    def is_overlay_visible(self) -> bool:
        return self._sidebar.is_visible

    def build_menu(self) -> QMenu:
        return self._sidebar.build_context_menu()

    def popup_menu(self, menu: QMenu, global_pos: QPoint) -> None:
        self._sidebar.popup_menu(menu, global_pos)

    def show_hover_popup(
        self,
        content: QWidget,
        anchor_rect: QRect,
        *,
        animate_expand: bool = False,
    ) -> AnchoredHoverPopup:
        return self._sidebar.show_hover_popup(
            content, anchor_rect, animate_expand=animate_expand
        )

    def close_hover_popup(self) -> None:
        self._sidebar.close_hover_popup()

    def get_settings(self) -> dict[str, Any]:
        return self._get_settings_fn(self._plugin_id)

    def save_settings(self, updates: dict[str, Any]) -> None:
        self._save_settings_fn(self._plugin_id, updates)


class BasePlugin:
    """Classe base para todos os Peeklets (built-in e declarativos)."""

    def __init__(self, descriptor: PluginDescriptor, ctx: PluginContext) -> None:
        self.descriptor = descriptor
        self.ctx = ctx

    def create_icon(self, parent: QWidget) -> PluginIcon:
        raise NotImplementedError

    def on_overlay_shown(self) -> None:
        pass

    def on_overlay_hidden(self) -> None:
        pass

    def on_hover_enter(self, anchor_rect: QRect) -> None:
        pass

    def on_hover_leave(self) -> None:
        pass

    def on_left_click(self, anchor_rect: QRect) -> None:
        pass

    def on_right_click(self, anchor_rect: QRect) -> None:
        pass

    def on_wheel(self, delta_y: int, anchor_rect: QRect) -> None:
        pass

    def on_accent_color_changed(self, accent_color: str) -> None:
        pass

    def teardown(self) -> None:
        pass
