"""Registro estático de Peeklets built-in e descoberta de declarativos JSON."""

from __future__ import annotations

import copy
import json
import os
import stat
from pathlib import Path
from typing import Any

from core.config import PLUGIN_ID_RE
from core.plugins.base import PluginDescriptor

MAX_MANIFEST_BYTES: int = 64 * 1024
DECLARATIVE_PLUGINS_DIR: Path = Path.home() / ".config" / "peek" / "plugins"
GLIMPSE_ICONS_DIR: Path = (
    Path(__file__).resolve().parent.parent.parent / "assets" / "icons" / "glimpses"
)


def _glimpse_icon(filename: str) -> str:
    return str(GLIMPSE_ICONS_DIR / filename)


BUILTIN_DESCRIPTORS: tuple[PluginDescriptor, ...] = (
    PluginDescriptor(
        id="system_monitor",
        name="Monitor do Sistema",
        description="CPU, GPU, RAM, disco, bateria, ventoinha, uptime e top processos",
        icon=_glimpse_icon("system_monitor.svg"),
        kind="builtin",
        capabilities=("hover", "left_click"),
        entry_point="core.plugins.builtins.system_monitor",
    ),
    PluginDescriptor(
        id="display_control",
        name="Controle de Tela",
        description="Brilho rápido no hover/scroll, resolução, taxa e escala dos monitores",
        icon=_glimpse_icon("display_control.svg"),
        kind="builtin",
        capabilities=("hover", "left_click", "right_click", "wheel"),
        entry_point="core.plugins.builtins.display_control",
    ),
    PluginDescriptor(
        id="sleep_inhibitor",
        name="Caffeine",
        description="Mantém a tela/sessão acordada por tempo definido ou indefinido",
        icon=_glimpse_icon("sleep_inhibitor.svg"),
        kind="builtin",
        capabilities=("hover", "left_click", "right_click"),
        entry_point="core.plugins.builtins.sleep_inhibitor",
    ),
    PluginDescriptor(
        id="power_menu",
        name="Energia",
        description="Bloquear, desligar tela, suspender, reiniciar, desligar e agendar",
        icon=_glimpse_icon("power_menu.svg"),
        kind="builtin",
        capabilities=("hover", "left_click", "right_click"),
        entry_point="core.plugins.builtins.power_menu",
    ),
    PluginDescriptor(
        id="bluetooth",
        name="Bluetooth",
        description="Estado do adaptador, conexão rápida e bateria de dispositivos",
        icon=_glimpse_icon("bluetooth.svg"),
        kind="builtin",
        capabilities=("hover", "left_click", "right_click"),
        entry_point="core.plugins.builtins.bluetooth",
    ),
    PluginDescriptor(
        id="network_vpn",
        name="Rede & VPN",
        description="Wi-Fi, VPN, hotspot, IP local e velocidade ao vivo",
        icon=_glimpse_icon("network_vpn.svg"),
        kind="builtin",
        capabilities=("hover", "left_click", "right_click"),
        entry_point="core.plugins.builtins.network_vpn",
    ),
)


def _is_valid_argv(val: Any) -> bool:
    return (
        isinstance(val, list)
        and len(val) > 0
        and all(isinstance(x, str) and x != "" for x in val)
    )


def validate_declarative_manifest(
    data: Any,
    builtin_ids: set[str],
    seen_ids: set[str],
) -> tuple[dict[str, Any] | None, str | None]:
    """Valida um manifesto JSON declarativo v1."""
    if not isinstance(data, dict):
        return None, "manifesto não é um objeto JSON"
    if data.get("schema_version") != 1:
        return None, "schema_version deve ser 1"

    pid = data.get("id")
    if not isinstance(pid, str) or not PLUGIN_ID_RE.match(pid):
        return None, "id ausente ou inválido"
    if pid in builtin_ids or pid in seen_ids:
        return None, f"colisão de id '{pid}'"

    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        return None, "name ausente ou vazio"

    desc = data.get("description", "")
    if not isinstance(desc, str):
        return None, "description inválida"

    icon = data.get("icon", _glimpse_icon("declarative_default.svg"))
    if not isinstance(icon, str) or not icon.strip():
        return None, "icon inválido"

    left_click = data.get("left_click")
    if left_click is not None:
        if not isinstance(left_click, dict) or not _is_valid_argv(left_click.get("argv")):
            return None, "left_click.argv inválido"

    right_click = data.get("right_click")
    if right_click is not None:
        if not isinstance(right_click, dict) or not isinstance(right_click.get("menu"), list):
            return None, "right_click.menu inválido"
        for item in right_click["menu"]:
            if not isinstance(item, dict):
                return None, "item de menu inválido"
            if item.get("separator") is True:
                continue
            if not isinstance(item.get("label"), str) or not _is_valid_argv(item.get("argv")):
                return None, "item de menu requer label e argv válido"

    hover = data.get("hover")
    if hover is not None:
        if not isinstance(hover, dict):
            return None, "hover inválido"
        if "cmd_argv" in hover and hover["cmd_argv"] is not None:
            if not _is_valid_argv(hover["cmd_argv"]):
                return None, "hover.cmd_argv inválido"
        if "text" in hover and hover["text"] is not None and not isinstance(hover["text"], str):
            return None, "hover.text inválido"

    wheel = data.get("wheel")
    if wheel is not None:
        if not isinstance(wheel, dict):
            return None, "wheel inválido"
        for key in ("up_argv", "down_argv"):
            if key in wheel and wheel[key] is not None and not _is_valid_argv(wheel[key]):
                return None, f"wheel.{key} inválido"

    status = data.get("status")
    if status is not None:
        if not isinstance(status, dict) or not _is_valid_argv(status.get("argv")):
            return None, "status.argv inválido"

    return data, None


def read_regular_file_bytes(path: Path, max_bytes: int) -> bytes:
    """Lê até max_bytes de arquivo regular sem seguir symlinks nem bloquear em FIFOs."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("não é arquivo regular")
        if st.st_size > max_bytes:
            raise ValueError(f"excede limite de {max_bytes} bytes")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(8192, (max_bytes + 1) - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"excede limite de {max_bytes} bytes")
        return b"".join(chunks)
    finally:
        os.close(fd)


def discover_declarative(
    plugins_dir: Path = DECLARATIVE_PLUGINS_DIR,
) -> list[PluginDescriptor]:
    """Escaneia ~/.config/peek/plugins/*.json (não-recursivo, ordenado)."""
    if not plugins_dir.is_dir():
        return []

    builtin_ids = {d.id for d in BUILTIN_DESCRIPTORS}
    seen_ids: set[str] = set()
    discovered: list[PluginDescriptor] = []

    for json_path in sorted(plugins_dir.glob("*.json")):
        try:
            raw_bytes = read_regular_file_bytes(json_path, MAX_MANIFEST_BYTES)
            raw = json.loads(raw_bytes.decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(f"[PEEK:Plugins] Ignorando '{json_path.name}': erro JSON ({exc})")
            continue

        manifest, err = validate_declarative_manifest(raw, builtin_ids, seen_ids)
        if manifest is None:
            print(f"[PEEK:Plugins] Ignorando '{json_path.name}': {err}")
            continue

        pid = manifest["id"]
        seen_ids.add(pid)
        caps: list[str] = []
        if manifest.get("hover") is not None:
            caps.append("hover")
        if manifest.get("left_click") is not None:
            caps.append("left_click")
        if manifest.get("right_click") is not None:
            caps.append("right_click")
        if manifest.get("wheel") is not None:
            caps.append("wheel")

        discovered.append(
            PluginDescriptor(
                id=pid,
                name=manifest["name"].strip(),
                description=manifest.get("description", "").strip(),
                icon=manifest.get("icon", _glimpse_icon("declarative_default.svg")).strip(),
                kind="declarative",
                capabilities=tuple(caps),
                entry_point=str(json_path),
                manifest=copy.deepcopy(manifest),
            )
        )

    return discovered


def discover_all(
    plugins_dir: Path = DECLARATIVE_PLUGINS_DIR,
) -> list[PluginDescriptor]:
    """Retorna todos os Peeklets (built-in + declarativos JSON) sem importar módulos."""
    return [*BUILTIN_DESCRIPTORS, *discover_declarative(plugins_dir)]
