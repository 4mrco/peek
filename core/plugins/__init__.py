"""Sistema de Peeklets (plugins built-in e declarativos) do PEEK."""

from core.plugins.base import BasePlugin, PluginContext, PluginDescriptor
from core.plugins.manager import PluginManager
from core.plugins.registry import BUILTIN_DESCRIPTORS, discover_all, discover_declarative

__all__ = [
    "BUILTIN_DESCRIPTORS",
    "BasePlugin",
    "PluginContext",
    "PluginDescriptor",
    "PluginManager",
    "discover_all",
    "discover_declarative",
]
