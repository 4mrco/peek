"""Resolvedor multi-fonte de ícones para streams de áudio (apps nativos, Flatpak e jogos Wine/Proton)."""

from __future__ import annotations

import hashlib
import mmap
import os
import re
import shlex
import struct
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon, QPixmap

_ICON_CACHE_DIR = Path.home() / ".cache" / "peek" / "app-icons"

_GENERIC_ICONS: frozenset[str] = frozenset({
    "audio-volume-high",
    "audio-volume-medium",
    "audio-volume-low",
    "audio-volume-muted",
    "audio-card",
    "audio-x-generic",
    "multimedia-volume-control",
    "application-x-executable",
    "unknown",
})

_WINE_SYSTEM_BINS: frozenset[str] = frozenset({
    "wine",
    "wine64",
    "wine-preloader",
    "wine64-preloader",
    "wineserver",
    "explorer.exe",
    "services.exe",
    "svchost.exe",
    "conhost.exe",
    "rpcss.exe",
    "plugplay.exe",
    "start.exe",
    "winedevice.exe",
    "tabtip.exe",
    "rundll32.exe",
    "msiexec.exe",
    "regedit.exe",
})

_GENERIC_HELPER_BINS: frozenset[str] = frozenset({
    "python",
    "python3",
    "bash",
    "sh",
    "env",
    "bwrap",
    "flatpak-spawn",
    "pressure-vessel-wrap",
    "reaper",
    "steam-launch-wrapper",
    "gamemoderun",
    "mangohud",
})

_ALIAS_MAP: dict[str, tuple[str, ...]] = {
    "firefox": ("firefox", "org.mozilla.firefox", "firefox-esr"),
    "zen": ("app.zen_browser.zen", "zen-browser", "zen"),
    "zen-bin": ("app.zen_browser.zen", "zen-browser", "zen"),
    "brave": ("brave-browser", "com.brave.Browser", "brave"),
    "brave-browser": ("brave-browser", "com.brave.Browser", "brave"),
    "opera": ("com.opera.Opera", "opera", "opera-browser"),
    "chrome": ("google-chrome", "com.google.Chrome", "chromium"),
    "google-chrome": ("google-chrome", "com.google.Chrome"),
    "chromium": ("chromium", "chromium-browser", "org.chromium.Chromium"),
    "webrtc voiceengine": ("chromium", "google-chrome", "brave-browser", "discord"),
    "spotify": ("com.spotify.Client", "spotify", "spotify-client"),
    "discord": ("discord", "com.discordapp.Discord", "discord-canary"),
    "vesktop": ("dev.vencord.Vesktop", "vesktop", "discord"),
    "obs": ("com.obsproject.Studio", "obs", "obs-studio"),
    "obs studio": ("com.obsproject.Studio", "obs", "obs-studio"),
    "vlc": ("vlc", "org.videolan.VLC"),
    "mpv": ("mpv", "io.mpv.Mpv"),
    "steam": ("steam", "com.valvesoftware.Steam"),
    "steamwebhelper": ("steam", "com.valvesoftware.Steam"),
    "sober": ("org.vinegarhq.Sober", "sober"),
    "prismlauncher": ("org.prismlauncher.PrismLauncher", "prismlauncher", "minecraft"),
    "minecraft": ("org.prismlauncher.PrismLauncher", "minecraft"),
    "mixmusic": ("mixmusic", "audio-x-generic"),
    "lutris": ("net.lutris.Lutris", "lutris"),
    "heroic": ("com.heroicgameslauncher.hgl", "heroic"),
    "bottles": ("com.usebottles.bottles", "bottles"),
}

_GAME_HINT_RE = re.compile(
    r"(?:fmod|unity|unreal|godot|sdl|openal|wine|proton|gamemode)",
    re.IGNORECASE,
)
_ALSA_PLUGIN_RE = re.compile(r"^ALSA plug-in \[(.+?)\]$", re.IGNORECASE)
_FLATPAK_CGROUP_RE = re.compile(r"app-flatpak-([A-Za-z0-9_.-]+)-")
_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")

_ICON_SEARCH_DIRS: tuple[Path, ...] = (
    Path.home() / ".local" / "share" / "icons" / "hicolor",
    Path.home() / ".local" / "share" / "flatpak" / "exports" / "share" / "icons" / "hicolor",
    Path("/var/lib/flatpak/exports/share/icons/hicolor"),
    Path("/usr/share/icons/hicolor"),
    Path("/usr/share/icons/Papirus-Dark"),
    Path("/usr/share/icons/Papirus"),
    Path("/usr/share/icons/breeze-dark"),
    Path("/usr/share/icons/breeze"),
)
_ICON_SIZE_PREF: tuple[str, ...] = (
    "scalable",
    "64x64",
    "48x48",
    "128x128",
    "32x32",
    "256x256",
    "96x96",
    "16x16",
)
_ICON_EXTS: tuple[str, ...] = (".svg", ".png", ".xpm", ".ico")


def _rva_to_offset(rva: int, sections: list[tuple[int, int, int, int]]) -> int | None:
    for virt_size, virt_addr, raw_size, raw_ptr in sections:
        span = max(virt_size, raw_size)
        if virt_addr <= rva < virt_addr + span:
            return raw_ptr + (rva - virt_addr)
    return None


def _iter_rsrc_entries(buf: bytes | mmap.mmap, dir_off: int) -> list[tuple[int, int]]:
    if dir_off < 0 or dir_off + 16 > len(buf):
        return []
    num_named, num_id = struct.unpack_from("<HH", buf, dir_off + 12)
    total = num_named + num_id
    entries: list[tuple[int, int]] = []
    base = dir_off + 16
    if base + total * 8 > len(buf):
        return []
    for i in range(total):
        name_or_id, off_to_data = struct.unpack_from("<II", buf, base + i * 8)
        entries.append((name_or_id, off_to_data))
    return entries


def extract_pe_icon_pixmap(exe_path: Path) -> QPixmap | None:
    """Extrai o melhor ícone da seção ``.rsrc`` de um executável PE (.exe) com cache em disco."""
    try:
        resolved = exe_path.resolve()
        st = resolved.stat()
    except OSError:
        return None

    cache_key = f"{resolved}|{st.st_mtime_ns}|{st.st_size}".encode("utf-8", "replace")
    cache_file = _ICON_CACHE_DIR / f"{hashlib.sha1(cache_key).hexdigest()}.png"
    if cache_file.exists():
        cached_pm = QPixmap(str(cache_file))
        if not cached_pm.isNull():
            return cached_pm

    try:
        with resolved.open("rb") as f:
            if st.st_size < 0x100:
                return None
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as buf:
                if struct.unpack_from("<H", buf, 0)[0] != 0x5A4D:  # MZ
                    return None
                e_lfanew = struct.unpack_from("<I", buf, 0x3C)[0]
                if e_lfanew + 24 > len(buf) or buf[e_lfanew : e_lfanew + 4] != b"PE\x00\x00":
                    return None

                num_sections = struct.unpack_from("<H", buf, e_lfanew + 6)[0]
                opt_hdr_size = struct.unpack_from("<H", buf, e_lfanew + 20)[0]
                opt_off = e_lfanew + 24
                if opt_off + opt_hdr_size > len(buf) or opt_hdr_size < 112:
                    return None

                magic = struct.unpack_from("<H", buf, opt_off)[0]
                if magic == 0x10B:  # PE32
                    dd_off = opt_off + 96
                elif magic == 0x20B:  # PE32+
                    dd_off = opt_off + 112
                else:
                    return None

                # DataDirectory[2] == IMAGE_DIRECTORY_ENTRY_RESOURCE
                rsrc_dd_off = dd_off + 2 * 8
                if rsrc_dd_off + 8 > opt_off + opt_hdr_size:
                    return None
                rsrc_rva, rsrc_size = struct.unpack_from("<II", buf, rsrc_dd_off)
                if rsrc_rva == 0 or rsrc_size == 0:
                    return None

                sec_off = opt_off + opt_hdr_size
                if sec_off + num_sections * 40 > len(buf):
                    return None
                sections: list[tuple[int, int, int, int]] = []
                for i in range(num_sections):
                    s = sec_off + i * 40
                    v_sz, v_addr, r_sz, r_ptr = struct.unpack_from("<IIII", buf, s + 8)
                    sections.append((v_sz, v_addr, r_sz, r_ptr))

                rsrc_base = _rva_to_offset(rsrc_rva, sections)
                if rsrc_base is None:
                    return None

                icons: dict[int, bytes] = {}
                group_data: bytes | None = None

                for type_id, type_off in _iter_rsrc_entries(buf, rsrc_base):
                    if type_id not in (3, 14) or not (type_off & 0x80000000):
                        continue
                    lvl2_off = rsrc_base + (type_off & 0x7FFFFFFF)
                    for res_id, res_off in _iter_rsrc_entries(buf, lvl2_off):
                        if not (res_off & 0x80000000):
                            continue
                        lvl3_off = rsrc_base + (res_off & 0x7FFFFFFF)
                        lang_entries = _iter_rsrc_entries(buf, lvl3_off)
                        if not lang_entries:
                            continue
                        _lang_id, data_entry_rel = lang_entries[0]
                        if data_entry_rel & 0x80000000:
                            continue
                        de_off = rsrc_base + data_entry_rel
                        if de_off + 16 > len(buf):
                            continue
                        data_rva, data_sz, _cp, _res = struct.unpack_from("<IIII", buf, de_off)
                        raw_off = _rva_to_offset(data_rva, sections)
                        if raw_off is None or raw_off + data_sz > len(buf):
                            continue
                        payload = buf[raw_off : raw_off + data_sz]
                        if type_id == 3:
                            icons[res_id] = payload
                        elif type_id == 14 and group_data is None:
                            group_data = payload

                if not group_data or len(group_data) < 6 or not icons:
                    return None

                _res, _typ, count = struct.unpack_from("<HHH", group_data, 0)
                candidates: list[tuple[int, int, int, int, int, int, int]] = []
                for i in range(count):
                    entry_off = 6 + i * 14
                    if entry_off + 14 > len(group_data):
                        break
                    w, h, cc, _r, planes, bitcount, _bsz, icon_id = struct.unpack_from(
                        "<BBBBHHIH", group_data, entry_off
                    )
                    if icon_id not in icons:
                        continue
                    width = w or 256
                    height = h or 256
                    candidates.append((width, height, cc, planes, bitcount, icon_id, w))

                if not candidates:
                    return None

                best = max(
                    candidates,
                    key=lambda c: (
                        1 if c[0] >= 32 else 0,
                        -abs(c[0] - 48) if c[0] >= 32 else c[0] * c[1],
                        c[4],
                        c[0],
                    ),
                )
                width, height, cc, planes, bitcount, icon_id, w_byte = best
                raw = icons[icon_id]

                pm = QPixmap()
                if raw.startswith(b"\x89PNG\r\n\x1a\n"):
                    ok = pm.loadFromData(raw, "PNG")
                else:
                    h_byte = 0 if height >= 256 else height
                    ico_hdr = struct.pack("<HHH", 0, 1, 1)
                    dir_entry = struct.pack(
                        "<BBBBHHII",
                        w_byte,
                        h_byte,
                        cc,
                        0,
                        planes,
                        bitcount,
                        len(raw),
                        22,
                    )
                    ok = pm.loadFromData(ico_hdr + dir_entry + raw, "ICO")

                if not ok or pm.isNull():
                    return None

                scaled = pm.scaled(
                    32,
                    32,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                try:
                    _ICON_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                    scaled.save(str(cache_file), "PNG")
                except OSError:
                    pass
                return scaled
    except (OSError, struct.error, ValueError):
        return None


class _DesktopIndex:
    """Índice preguiçoso de arquivos .desktop XDG (sistema, usuário e Flatpak)."""

    _APP_DIRS: tuple[Path, ...] = (
        Path.home() / ".local" / "share" / "applications",
        Path.home() / ".local" / "share" / "flatpak" / "exports" / "share" / "applications",
        Path("/var/lib/flatpak/exports/share/applications"),
        Path("/usr/local/share/applications"),
        Path("/usr/share/applications"),
    )

    def __init__(self) -> None:
        self._built: bool = False
        self.by_id: dict[str, tuple[str, bool]] = {}
        self.by_wmclass: dict[str, tuple[str, bool]] = {}
        self.by_exec: dict[str, tuple[str, bool]] = {}
        self.by_name: dict[str, tuple[str, bool]] = {}

    @staticmethod
    def _store(table: dict[str, tuple[str, bool]], key: str, icon: str, no_display: bool) -> None:
        k = key.strip().lower()
        if not k or not icon:
            return
        existing = table.get(k)
        # Prefere entradas visíveis (no_display=False) sobre ocultas
        if existing is None or (existing[1] and not no_display):
            table[k] = (icon, no_display)

    @staticmethod
    def _extract_exec_keys(exec_line: str) -> list[str]:
        keys: list[str] = []
        try:
            tokens = shlex.split(exec_line)
        except ValueError:
            tokens = exec_line.split()
        if not tokens:
            return keys

        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            base = Path(tok).name.lower()
            if base == "env" or ("=" in tok and "/" not in tok and idx == 0):
                idx += 1
                continue
            if base == "flatpak" and "run" in tokens[idx + 1 : idx + 3]:
                for sub in tokens[idx + 1 :]:
                    if not sub.startswith("-") and sub != "run" and "." in sub:
                        keys.append(sub.lower())
                        break
            if base and not base.startswith("%"):
                keys.append(base)
                if base.endswith(".sh"):
                    keys.append(base[:-3])
            break
        return keys

    def _ensure_built(self) -> None:
        if self._built:
            return
        self._built = True

        for app_dir in self._APP_DIRS:
            if not app_dir.is_dir():
                continue
            try:
                desktop_files = list(app_dir.glob("*.desktop"))
            except OSError:
                continue

            for df in desktop_files:
                try:
                    text = df.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue

                in_entry = False
                name = ""
                icon = ""
                exec_line = ""
                wmclass = ""
                no_display = False

                for raw_line in text.splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if line.startswith("["):
                        in_entry = (line == "[Desktop Entry]")
                        if not in_entry and (name or icon):
                            break
                        continue
                    if not in_entry or "=" not in line:
                        continue
                    key, val = line.split("=", 1)
                    key = key.strip()
                    val = val.strip()
                    if key == "Name":
                        name = val
                    elif key == "Icon":
                        icon = val
                    elif key == "Exec":
                        exec_line = val
                    elif key == "StartupWMClass":
                        wmclass = val
                    elif key == "NoDisplay":
                        no_display = val.lower() == "true"

                if not icon:
                    continue

                stem = df.stem.lower()
                self._store(self.by_id, stem, icon, no_display)
                if "." in stem:
                    self._store(self.by_id, stem.rsplit(".", 1)[-1], icon, no_display)
                if wmclass:
                    self._store(self.by_wmclass, wmclass, icon, no_display)
                if name:
                    self._store(self.by_name, name, icon, no_display)
                if exec_line:
                    for ek in self._extract_exec_keys(exec_line):
                        self._store(self.by_exec, ek, icon, no_display)

    def lookup(self, token: str) -> str | None:
        if not token:
            return None
        self._ensure_built()
        t = token.strip().lower()
        for table in (self.by_id, self.by_wmclass, self.by_exec, self.by_name):
            hit = table.get(t)
            if hit is not None:
                return hit[0]
        return None


def _read_proc_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _read_proc_nul(path: Path) -> list[str]:
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    return [part for part in raw.decode("utf-8", errors="replace").split("\x00") if part]


def _resolve_case_insensitive(base: Path, parts: list[str]) -> Path | None:
    cur = base
    for part in parts:
        if not part or part == ".":
            continue
        direct = cur / part
        if direct.exists():
            cur = direct
            continue
        try:
            low = part.lower()
            match = next((p for p in cur.iterdir() if p.name.lower() == low), None)
        except OSError:
            return None
        if match is None:
            return None
        cur = match
    return cur if cur.exists() else None


def _translate_windows_path(win_arg: str, cwd: Path | None, env: dict[str, str]) -> Path | None:
    cleaned = win_arg.strip().strip('"').strip("'")
    if not cleaned.lower().endswith(".exe"):
        return None

    m = _DRIVE_RE.match(cleaned)
    if m:
        drive = m.group(1).lower()
        rel_parts = [p for p in re.split(r"[\\/]+", m.group(2)) if p]
        if drive == "z":
            candidate = Path("/") / Path(*rel_parts)
            if candidate.exists():
                return candidate
            resolved = _resolve_case_insensitive(Path("/"), rel_parts)
            if resolved is not None:
                return resolved

        prefixes: list[Path] = []
        if env.get("WINEPREFIX"):
            prefixes.append(Path(env["WINEPREFIX"]))
        if env.get("STEAM_COMPAT_DATA_PATH"):
            prefixes.append(Path(env["STEAM_COMPAT_DATA_PATH"]) / "pfx")
        prefixes.append(Path.home() / ".wine")
        for pfx in prefixes:
            dos_drive = pfx / "dosdevices" / f"{drive}:"
            if dos_drive.exists():
                resolved = _resolve_case_insensitive(dos_drive, rel_parts)
                if resolved is not None:
                    return resolved

    # Caminho POSIX direto ou relativo ao cwd
    posix_path = Path(cleaned)
    if posix_path.is_absolute() and posix_path.exists():
        return posix_path
    if cwd is not None:
        rel_parts = [p for p in re.split(r"[\\/]+", cleaned) if p]
        resolved = _resolve_case_insensitive(cwd, rel_parts)
        if resolved is not None:
            return resolved
    return None


def _inspect_pid(pid: int) -> dict[str, Any]:
    """Extrai metadados úteis de /proc/<pid> (subindo até 2 ancestrais se for helper genérico)."""
    info: dict[str, Any] = {
        "flatpak_id": "",
        "steam_app_id": "",
        "lutris_uuid": "",
        "heroic_app": "",
        "exe_path": None,
        "cwd": None,
        "real_binaries": [],
    }
    if pid <= 1:
        return info

    cur_pid = pid
    seen_bins: list[str] = []

    for depth in range(3):
        proc_dir = Path(f"/proc/{cur_pid}")
        if not proc_dir.is_dir():
            break

        if info["cwd"] is None:
            try:
                info["cwd"] = (proc_dir / "cwd").resolve()
            except OSError:
                pass

        if not info["flatpak_id"]:
            cgroup = _read_proc_text(proc_dir / "cgroup")
            m_fp = _FLATPAK_CGROUP_RE.search(cgroup)
            if m_fp:
                info["flatpak_id"] = m_fp.group(1)

        env: dict[str, str] = {}
        for item in _read_proc_nul(proc_dir / "environ"):
            if "=" in item:
                k, v = item.split("=", 1)
                env[k] = v

        if not info["steam_app_id"]:
            sid = env.get("SteamAppId") or env.get("SteamGameId") or ""
            if sid.isdigit() and sid != "0":
                info["steam_app_id"] = sid
        if not info["lutris_uuid"] and env.get("LUTRIS_GAME_UUID"):
            info["lutris_uuid"] = env["LUTRIS_GAME_UUID"]
        if not info["heroic_app"] and env.get("HEROIC_APP_NAME"):
            info["heroic_app"] = env["HEROIC_APP_NAME"]

        try:
            exe_real = (proc_dir / "exe").resolve()
            exe_name = exe_real.name
            if exe_name and exe_name.lower() not in _WINE_SYSTEM_BINS and exe_name.lower() not in _GENERIC_HELPER_BINS:
                if exe_name not in seen_bins:
                    seen_bins.append(exe_name)
                if info["exe_path"] is None and exe_name.lower().endswith(".exe"):
                    info["exe_path"] = exe_real
        except OSError:
            pass

        cmdline = _read_proc_nul(proc_dir / "cmdline")
        for arg in cmdline:
            if arg.lower().endswith(".exe"):
                base_exe = Path(arg.replace("\\", "/")).name.lower()
                if base_exe in _WINE_SYSTEM_BINS:
                    continue
                if info["exe_path"] is None:
                    translated = _translate_windows_path(arg, info["cwd"], env)
                    if translated is not None:
                        info["exe_path"] = translated
                stem = Path(arg.replace("\\", "/")).stem
                if stem and stem not in seen_bins:
                    seen_bins.append(stem)

        # Se já encontrou um .exe de jogo ou só precisamos subir em helpers genéricos
        stat_txt = _read_proc_text(proc_dir / "stat")
        rparen = stat_txt.rfind(")")
        if rparen == -1:
            break
        rest = stat_txt[rparen + 2 :].split()
        if len(rest) < 2 or not rest[1].isdigit():
            break
        ppid = int(rest[1])
        if ppid <= 1 or ppid == cur_pid:
            break
        if info["exe_path"] is not None and depth >= 1:
            break
        cur_pid = ppid

    info["real_binaries"] = seen_bins
    return info


def _find_steam_icon(steam_app_id: str) -> QIcon:
    if not steam_app_id:
        return QIcon()

    # 1. Ícones exportados no hicolor local
    hicolor_apps = Path.home() / ".local" / "share" / "icons" / "hicolor"
    for size in ("128x128", "64x64", "48x48", "256x256", "32x32"):
        p = hicolor_apps / size / "apps" / f"steam_icon_{steam_app_id}.png"
        if p.is_file():
            ic = QIcon(str(p))
            if not ic.isNull():
                return ic

    # 2. Library cache (Steam nativo e Flatpak)
    cache_roots = (
        Path.home() / ".local" / "share" / "Steam" / "appcache" / "librarycache",
        Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam" / "appcache" / "librarycache",
    )
    for root in cache_roots:
        if not root.is_dir():
            continue
        app_dir = root / steam_app_id
        candidates: list[Path] = []
        if app_dir.is_dir():
            for pat in ("*icon*.png", "*icon*.jpg", "*.ico", "logo.png"):
                candidates.extend(app_dir.glob(pat))
        for pat in (f"{steam_app_id}_icon.jpg", f"{steam_app_id}_icon.png"):
            p = root / pat
            if p.is_file():
                candidates.append(p)
        for cand in candidates:
            ic = QIcon(str(cand))
            if not ic.isNull():
                return ic
    return QIcon()


def _find_local_dir_icon(directory: Path | None, stem_hint: str = "") -> QIcon:
    if directory is None or not directory.is_dir():
        return QIcon()

    candidates: list[Path] = []
    if stem_hint:
        for ext in (".ico", ".png", ".svg"):
            p = directory / f"{stem_hint}{ext}"
            if p.is_file():
                candidates.append(p)
    for pat in ("*.ico", "*icon*.png", "*icon*.svg"):
        try:
            candidates.extend(sorted(directory.glob(pat))[:4])
        except OSError:
            pass

    for cand in candidates:
        ic = QIcon(str(cand))
        if not ic.isNull():
            return ic
    return QIcon()


def _load_icon(icon_ref: str) -> QIcon:
    """Carrega QIcon por caminho absoluto, QIcon.fromTheme ou diretórios XDG/Flatpak."""
    ref = icon_ref.strip()
    if not ref:
        return QIcon()

    if "/" in ref:
        p = Path(ref)
        if p.is_file():
            ic = QIcon(str(p))
            if not ic.isNull():
                return ic
        ref = p.stem

    theme_icon = QIcon.fromTheme(ref)
    if not theme_icon.isNull():
        return theme_icon

    # Fallback direto nos diretórios hicolor / Flatpak / pixmaps
    # (útil quando Qt não indexou exports do Flatpak no themeSearchPaths)
    for root in _ICON_SEARCH_DIRS:
        if not root.is_dir():
            continue
        for size in _ICON_SIZE_PREF:
            apps_dir = root / size / "apps"
            if not apps_dir.is_dir():
                apps_dir = root / "apps" / size.split("x")[0]
            if not apps_dir.is_dir():
                continue
            for ext in _ICON_EXTS:
                cand = apps_dir / f"{ref}{ext}"
                if cand.is_file():
                    ic = QIcon(str(cand))
                    if not ic.isNull():
                        return ic

    pixmaps = Path("/usr/share/pixmaps")
    if pixmaps.is_dir():
        for ext in _ICON_EXTS:
            cand = pixmaps / f"{ref}{ext}"
            if cand.is_file():
                ic = QIcon(str(cand))
                if not ic.isNull():
                    return ic

    return QIcon()


def _candidate_tokens(raw: str) -> list[str]:
    val = raw.strip()
    if not val:
        return []
    out: list[str] = [val]
    m = _ALSA_PLUGIN_RE.match(val)
    if m:
        inner = m.group(1).strip()
        out.append(inner)
        if inner.lower().endswith(".exe"):
            out.append(inner[:-4])
    if val.lower().endswith(".exe"):
        out.append(val[:-4])
    low = val.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", low).strip("-")
    if slug and slug not in out:
        out.append(slug)
    return out


class AppIconResolver:
    """Resolve ícones reais para streams PulseAudio/PipeWire com cache em memória."""

    def __init__(self) -> None:
        self._desktop_index = _DesktopIndex()
        self._cache: dict[tuple[str, str, str, str, int], QIcon] = {}

    def resolve_with_key(self, app: dict[str, Any]) -> tuple[tuple[str, str, str, str, int], QIcon]:
        name = str(app.get("name") or "")
        icon_name = str(app.get("icon_name") or "")
        app_id = str(app.get("app_id") or "")
        binary = str(app.get("binary") or "")
        raw_pid = app.get("pid") or 0
        pid = int(raw_pid) if isinstance(raw_pid, int) or str(raw_pid).isdigit() else 0

        cache_key = (name, icon_name, app_id, binary, pid)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cache_key, cached

        icon = self._resolve_uncached(name, icon_name, app_id, binary, pid)
        if len(self._cache) >= 256:
            self._cache.clear()
        self._cache[cache_key] = icon
        return cache_key, icon

    def _resolve_uncached(
        self,
        name: str,
        icon_name: str,
        app_id: str,
        binary: str,
        pid: int,
    ) -> QIcon:
        proc_info = _inspect_pid(pid) if pid > 1 else {
            "flatpak_id": "",
            "steam_app_id": "",
            "lutris_uuid": "",
            "heroic_app": "",
            "exe_path": None,
            "cwd": None,
            "real_binaries": [],
        }

        exe_path: Path | None = proc_info["exe_path"]
        cwd: Path | None = proc_info["cwd"]

        # 1. Executável Windows (Wine / Proton / SteamRIP / etc.) -> recurso PE (.rsrc)
        if exe_path is not None and exe_path.suffix.lower() == ".exe":
            pm = extract_pe_icon_pixmap(exe_path)
            if pm is not None and not pm.isNull():
                return QIcon(pm)
            dir_ic = _find_local_dir_icon(exe_path.parent, exe_path.stem)
            if not dir_ic.isNull():
                return dir_ic

        # 2. Steam App ID -> ícones locais do Steam
        steam_id = proc_info["steam_app_id"]
        if steam_id:
            steam_ic = _find_steam_icon(steam_id)
            if not steam_ic.isNull():
                return steam_ic

        # 3. icon_name não-genérico ou app_id Flatpak direto
        effective_app_id = app_id or proc_info["flatpak_id"]
        if icon_name and icon_name.lower() not in _GENERIC_ICONS:
            ic = _load_icon(icon_name)
            if not ic.isNull():
                return ic
        if effective_app_id:
            ic = _load_icon(effective_app_id)
            if not ic.isNull():
                return ic

        # 4. Consulta índice XDG .desktop
        ordered_tokens: list[str] = []
        for raw in (
            effective_app_id,
            *(proc_info["real_binaries"] or ()),
            binary,
            icon_name if icon_name.lower() not in _GENERIC_ICONS else "",
            name,
        ):
            for tok in _candidate_tokens(raw):
                if tok not in ordered_tokens:
                    ordered_tokens.append(tok)

        for tok in ordered_tokens:
            desktop_icon = self._desktop_index.lookup(tok)
            if desktop_icon:
                ic = _load_icon(desktop_icon)
                if not ic.isNull():
                    return ic

        # 5. Mapa de aliases curado + variações de tema
        for tok in ordered_tokens:
            low = tok.lower()
            for candidate in _ALIAS_MAP.get(low, (low,)):
                ic = _load_icon(candidate)
                if not ic.isNull():
                    return ic

        # 6. Ícone local no diretório de execução (jogos nativos / AppImages portáteis)
        stem_hint = exe_path.stem if exe_path is not None else (Path(binary).stem if binary else "")
        local_ic = _find_local_dir_icon(cwd, stem_hint)
        if not local_ic.isNull():
            return local_ic

        # 7. Fallback inteligente por categoria (jogo vs genérico)
        is_game = bool(
            (exe_path is not None and exe_path.suffix.lower() == ".exe")
            or steam_id
            or proc_info["lutris_uuid"]
            or proc_info["heroic_app"]
            or _GAME_HINT_RE.search(f"{name} {binary}")
        )
        if is_game:
            for game_icon in ("applications-games", "input-gaming"):
                ic = _load_icon(game_icon)
                if not ic.isNull():
                    return ic

        if icon_name:
            ic = _load_icon(icon_name)
            if not ic.isNull():
                return ic

        fallback = _load_icon("audio-volume-high")
        return fallback
