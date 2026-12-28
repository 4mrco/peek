"""Wrapper minimalista para LayerShellQt via ctypes + shiboken6.

Permite promover exclusivamente a janela da Sidebar para um overlay nativo
``zwlr_layer_surface_v1`` (``LayerOverlay``, ``KeyboardInteractivityNone``)
sem usar ``LayerShellQt::Shell::useLayerShell()`` globalmente — preservando
``QMenu.popup()`` como ``xdg_popup`` normal anexado via ``attachPopup``.
"""

from __future__ import annotations

import ctypes
from typing import Any

from PySide6.QtCore import QMargins, QSize
from PySide6.QtGui import QGuiApplication, QWindow

# Enumerações verificadas em /usr/lib64/libLayerShellQtInterface.so.6
ANCHOR_NONE: int = 0
ANCHOR_TOP: int = 1
ANCHOR_BOTTOM: int = 2
ANCHOR_LEFT: int = 4
ANCHOR_RIGHT: int = 8

LAYER_BACKGROUND: int = 0
LAYER_BOTTOM: int = 1
LAYER_TOP: int = 2
LAYER_OVERLAY: int = 3

KB_NONE: int = 0
KB_EXCLUSIVE: int = 1
KB_ON_DEMAND: int = 2

_LIB_NAME = "libLayerShellQtInterface.so.6"

_SYM_GET = "_ZN12LayerShellQt6Window3getEP7QWindow"
_SYM_SET_LAYER = "_ZN12LayerShellQt6Window8setLayerENS0_5LayerE"
_SYM_SET_ANCHORS = "_ZN12LayerShellQt6Window10setAnchorsE6QFlagsINS0_6AnchorEE"
_SYM_SET_EXCL_ZONE = "_ZN12LayerShellQt6Window16setExclusiveZoneEi"
_SYM_SET_KB = "_ZN12LayerShellQt6Window24setKeyboardInteractivityENS0_21KeyboardInteractivityE"
_SYM_SET_ACTIVATE = "_ZN12LayerShellQt6Window17setActivateOnShowEb"
_SYM_SET_MARGINS = "_ZN12LayerShellQt6Window10setMarginsERK8QMargins"
_SYM_SET_ACTIVE_SCREEN = "_ZN12LayerShellQt6Window26setWantsToBeOnActiveScreenEb"
_SYM_SET_DESIRED_SIZE = "_ZN12LayerShellQt6Window14setDesiredSizeERK5QSize"

_LIB_CACHE: ctypes.CDLL | None = None
_LIB_CHECKED: bool = False


def _load_library() -> ctypes.CDLL | None:
    """Carrega e configura assinaturas de libLayerShellQtInterface.so.6 uma única vez."""
    global _LIB_CACHE, _LIB_CHECKED
    if _LIB_CHECKED:
        return _LIB_CACHE

    _LIB_CHECKED = True
    try:
        lib = ctypes.CDLL(_LIB_NAME)

        fn_get = getattr(lib, _SYM_GET)
        fn_get.argtypes = [ctypes.c_void_p]
        fn_get.restype = ctypes.c_void_p

        fn_layer = getattr(lib, _SYM_SET_LAYER)
        fn_layer.argtypes = [ctypes.c_void_p, ctypes.c_int]
        fn_layer.restype = None

        fn_anchors = getattr(lib, _SYM_SET_ANCHORS)
        fn_anchors.argtypes = [ctypes.c_void_p, ctypes.c_int]
        fn_anchors.restype = None

        fn_excl = getattr(lib, _SYM_SET_EXCL_ZONE)
        fn_excl.argtypes = [ctypes.c_void_p, ctypes.c_int]
        fn_excl.restype = None

        fn_kb = getattr(lib, _SYM_SET_KB)
        fn_kb.argtypes = [ctypes.c_void_p, ctypes.c_int]
        fn_kb.restype = None

        fn_act = getattr(lib, _SYM_SET_ACTIVATE)
        fn_act.argtypes = [ctypes.c_void_p, ctypes.c_bool]
        fn_act.restype = None

        fn_margins = getattr(lib, _SYM_SET_MARGINS)
        fn_margins.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        fn_margins.restype = None

        fn_active_screen = getattr(lib, _SYM_SET_ACTIVE_SCREEN)
        fn_active_screen.argtypes = [ctypes.c_void_p, ctypes.c_bool]
        fn_active_screen.restype = None

        fn_desired_size = getattr(lib, _SYM_SET_DESIRED_SIZE, None)
        if fn_desired_size is not None:
            fn_desired_size.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            fn_desired_size.restype = None

        _LIB_CACHE = lib
    except (OSError, AttributeError):
        _LIB_CACHE = None

    return _LIB_CACHE


def is_layer_shell_available() -> bool:
    """Retorna True somente se o backend for Wayland, shiboken6 estiver disponível e a lib carregar."""
    try:
        platform = QGuiApplication.platformName()
    except Exception:
        return False

    if not platform.startswith("wayland"):
        return False

    try:
        import shiboken6  # noqa: PLC0415

        if not hasattr(shiboken6, "getCppPointer"):
            return False
    except ImportError:
        return False

    return _load_library() is not None


class LayerShellSurface:
    """Controle de propriedades LayerShellQt::Window para uma QWindow específica."""

    def __init__(self, qwindow: QWindow) -> None:
        import shiboken6  # noqa: PLC0415

        lib = _load_library()
        if lib is None:
            raise RuntimeError(f"Biblioteca {_LIB_NAME} indisponível")

        self._lib: Any = lib
        self._shiboken: Any = shiboken6

        win_ptr = shiboken6.getCppPointer(qwindow)[0]
        ls_ptr = getattr(lib, _SYM_GET)(win_ptr)
        if not ls_ptr:
            raise RuntimeError("LayerShellQt::Window::get() retornou ponteiro nulo")
        self._ls_ptr: int = int(ls_ptr)

    def configure_overlay(self, edge: str, top_offset: int) -> None:
        """Configura a superfície como overlay sem roubar foco nem reservar espaço."""
        anchors = ANCHOR_TOP | (ANCHOR_LEFT if edge == "TopLeft" else ANCHOR_RIGHT)
        getattr(self._lib, _SYM_SET_LAYER)(self._ls_ptr, LAYER_OVERLAY)
        getattr(self._lib, _SYM_SET_KB)(self._ls_ptr, KB_NONE)
        getattr(self._lib, _SYM_SET_ACTIVATE)(self._ls_ptr, False)
        getattr(self._lib, _SYM_SET_EXCL_ZONE)(self._ls_ptr, 0)
        getattr(self._lib, _SYM_SET_ACTIVE_SCREEN)(self._ls_ptr, True)
        getattr(self._lib, _SYM_SET_ANCHORS)(self._ls_ptr, anchors)
        self.set_margins(0, top_offset, 0, 0)

    def set_margins(self, left: int, top: int, right: int, bottom: int) -> None:
        """Define as margens da layer surface mantendo QMargins vivo durante a chamada C++."""
        margins = QMargins(int(left), int(top), int(right), int(bottom))
        m_ptr = self._shiboken.getCppPointer(margins)[0]
        getattr(self._lib, _SYM_SET_MARGINS)(self._ls_ptr, m_ptr)

    def set_desired_size(self, width: int, height: int) -> None:
        """Atualiza LayerShellQt::Window::setDesiredSize mantendo QSize vivo na chamada C++."""
        fn = getattr(self._lib, _SYM_SET_DESIRED_SIZE, None)
        if fn is None:
            return
        size = QSize(max(0, int(width)), max(0, int(height)))
        s_ptr = self._shiboken.getCppPointer(size)[0]
        fn(self._ls_ptr, s_ptr)
