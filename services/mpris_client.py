"""Cliente MPRIS — monitora players de mídia via D-Bus.

Usa QtDBus para comunicar com players que implementam a interface
org.mpris.MediaPlayer2.Player (Spotify, VLC, Firefox, etc.).

Abordagem event-driven híbrida:
- Escuta o signal PropertiesChanged do D-Bus como trigger de atualização.
  O payload do signal é IGNORADO (PySide6 não desempacota a{sv}).
  O signal serve apenas como notificação para re-ler o estado.
- PlaybackStatus: lido via QDBusInterface.property() (retorna str nativo).
- Metadata: lido via `busctl --json=short` (subprocess), workaround para
  o bug do PySide6 com QDBusArgument a{sv}.
- Controles (PlayPause, Next, Previous): QDBusInterface.call() + atualização
  otimista da UI (sem esperar o signal de volta do player).
- QTimer de fallback (10s) para redescoberta de player caso ele desconecte.
"""

from __future__ import annotations

import json
import subprocess

from PySide6.QtCore import QObject, QTimer, Signal, Slot, SLOT
from PySide6.QtDBus import QDBusConnection, QDBusInterface


# ── Constantes D-Bus MPRIS ───────────────────────────────────────────

MPRIS_PREFIX: str = "org.mpris.MediaPlayer2."
MPRIS_PLAYER_IFACE: str = "org.mpris.MediaPlayer2.Player"
MPRIS_PATH: str = "/org/mpris/MediaPlayer2"
DBUS_PROPERTIES_IFACE: str = "org.freedesktop.DBus.Properties"

# Timer de fallback e varredura contínua
REDISCOVER_INTERVAL_MS: int = 2_000
VOLUME_DEBOUNCE_MS: int = 80


class MprisClient(QObject):
    """Monitora e controla o player de mídia ativo via MPRIS/D-Bus.

    Sinais:
        track_changed(title, artist) — emitido quando a faixa muda.
        playback_state_changed(is_playing) — emitido quando play/pause muda.
        art_url_changed(url) — emitido quando a URL da capa do álbum muda.

    Slots:
        play_pause() — alterna reprodução.
        next_track() — próxima faixa.
        previous_track() — faixa anterior.
    """

    track_changed = Signal(str, str)
    playback_state_changed = Signal(bool)
    art_url_changed = Signal(str)
    player_name_changed = Signal(str)
    position_changed = Signal("qlonglong")
    duration_changed = Signal("qlonglong")
    navigation_caps_changed = Signal(bool, bool)
    sync_completed = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)

        self._bus = QDBusConnection.sessionBus()
        self._player_service: str = ""
        self._player_iface: QDBusInterface | None = None
        self._signal_connected: bool = False
        self._seeked_connected: bool = False
        self._overlay_visible: bool = True
        self._dirty_while_hidden: bool = False

        # Cache para só emitir sinais quando houver mudança real
        self._last_title: str = ""
        self._last_artist: str = ""
        self._last_art_url: str = ""
        self._last_is_playing: bool = False
        self._last_track_id: str = ""  # ObjectPath MPRIS da faixa atual
        self._last_player_name: str = ""
        self._last_can_go_prev: bool = True
        self._last_can_go_next: bool = True
        self._preferred_service: str = ""

        # Timer de fallback para redescoberta (ativo apenas enquanto o overlay estiver visível)
        self._rediscover_timer = QTimer(self)
        self._rediscover_timer.setInterval(REDISCOVER_INTERVAL_MS)
        self._rediscover_timer.timeout.connect(self._try_rediscover)
        self._rediscover_timer.start()

        # Debounce para escrita de volume MPRIS durante arraste de slider
        self._pending_volume: float | None = None
        self._volume_timer = QTimer(self)
        self._volume_timer.setSingleShot(True)
        self._volume_timer.setInterval(VOLUME_DEBOUNCE_MS)
        self._volume_timer.timeout.connect(self._flush_volume)

    # ── Descoberta de player ─────────────────────────────────────────

    def _read_busctl_property(self, service: str, path: str, iface: str, prop: str) -> str | None:
        """Helper para ler propriedades via busctl contornando QDBusInterface em Chromium/Electron."""
        try:
            res = subprocess.run(
                ["busctl", "--user", "get-property", service, path, iface, prop],
                capture_output=True, text=True, timeout=1
            )
            if res.returncode == 0:
                out = res.stdout.strip()
                if out.startswith('s '):
                    return out[2:].strip('"')
        except Exception:
            pass
        return None

    def _read_navigation_caps(self) -> tuple[bool, bool]:
        """Lê CanGoPrevious e CanGoNext em uma única chamada busctl."""
        if not self._player_service:
            return (False, False)
        try:
            res = subprocess.run(
                [
                    "busctl", "--user", "get-property",
                    self._player_service,
                    MPRIS_PATH,
                    MPRIS_PLAYER_IFACE,
                    "CanGoPrevious",
                    "CanGoNext",
                ],
                capture_output=True,
                text=True,
                timeout=1,
            )
            if res.returncode == 0:
                lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
                if len(lines) == 2 and lines[0].startswith("b ") and lines[1].startswith("b "):
                    return (lines[0] == "b true", lines[1] == "b true")
        except Exception:
            pass
        return (True, True)

    def _discover_player(self) -> None:
        """Encontra um player MPRIS ativo no D-Bus de sessão.

        Seleciona o primeiro player em estado 'Playing'. Se nenhum,
        pega o primeiro em estado 'Paused'.
        """
        names = self._list_bus_names()
        mpris_names = [n for n in names if n.startswith(MPRIS_PREFIX)]

        if not mpris_names:
            self._clear_player()
            return

        best_service = None
        best_status = ""

        if self._preferred_service:
            if self._preferred_service in mpris_names:
                best_service = self._preferred_service
                best_status = (
                    self._read_busctl_property(
                        best_service, MPRIS_PATH, MPRIS_PLAYER_IFACE, "PlaybackStatus"
                    )
                    or ""
                )
            else:
                self._preferred_service = ""

        if best_service is None:
            for s in mpris_names:
                status = self._read_busctl_property(s, MPRIS_PATH, MPRIS_PLAYER_IFACE, "PlaybackStatus")
                if status == "Playing":
                    best_service = s
                    best_status = status
                    break
                elif status == "Paused" and best_service is None:
                    best_service = s
                    best_status = status

        if best_service is None:
            best_service = mpris_names[0]

        if best_service != self._player_service:
            self._connect_to_player(best_service)
        elif best_service and best_status == "Playing" and not self._last_is_playing:
            # Força o refresh para captar mudanças quando um Paused vira Playing silenciosamente
            self._refresh_state()

    def _list_bus_names(self) -> list[str]:
        """Lista todos os nomes registrados no D-Bus de sessão."""
        iface = self._bus.interface()
        if iface is None:
            return []

        reply = iface.registeredServiceNames()
        names = reply.value()
        if isinstance(names, list):
            return [str(n) for n in names]
        return []

    def _connect_to_player(self, service: str) -> None:
        """Conecta ao player MPRIS: cria interface + escuta PropertiesChanged."""
        # Desconecta signal anterior, se houver
        self._disconnect_properties_signal()
        self._volume_timer.stop()
        self._pending_volume = None

        self._player_service = service
        self._player_iface = QDBusInterface(
            service,
            MPRIS_PATH,
            MPRIS_PLAYER_IFACE,
            self._bus,
        )

        self._refresh_state(force_emit=True)

        # Conecta ao signal PropertiesChanged do player.
        # O payload (interface, changed_props, invalidated) é IGNORADO
        # porque PySide6 não desempacota a{sv}. Usamos o signal apenas
        # como trigger para re-ler via property() e busctl.
        self._signal_connected = bool(
            self._bus.connect(
                service,
                MPRIS_PATH,
                DBUS_PROPERTIES_IFACE,
                "PropertiesChanged",
                self,
                SLOT("_on_properties_changed()"),
            )
        )

        # Conecta ao signal Seeked nativo do player MPRIS
        self._seeked_connected = bool(
            self._bus.connect(
                service,
                MPRIS_PATH,
                MPRIS_PLAYER_IFACE,
                "Seeked",
                self,
                SLOT("_on_seeked(qlonglong)"),
            )
        )

        signal_status = "signal OK" if self._signal_connected else "sem signal"
        print(f"[PEEK:MPRIS] Conectado ao player: {service} ({signal_status})")

    def force_sync_ui(self) -> None:
        """Força a emissão do estado atual do player, usado logo após a UI conectar os slots."""
        if not self._player_service:
            self._discover_player()
            return
        self._refresh_state(force_emit=True)

    def _disconnect_properties_signal(self) -> None:
        """Desconecta os signals PropertiesChanged e Seeked do player anterior."""
        if not self._player_service:
            self._signal_connected = False
            self._seeked_connected = False
            return

        if self._signal_connected:
            try:
                self._bus.disconnect(
                    self._player_service,
                    MPRIS_PATH,
                    DBUS_PROPERTIES_IFACE,
                    "PropertiesChanged",
                    self,
                    SLOT("_on_properties_changed()"),
                )
            except Exception as e:
                import logging
                logging.warning(f"[PEEK:MPRIS] Falha silenciosa ao desconectar PropertiesChanged antigo: {e}")
            finally:
                self._signal_connected = False

        if self._seeked_connected:
            try:
                self._bus.disconnect(
                    self._player_service,
                    MPRIS_PATH,
                    MPRIS_PLAYER_IFACE,
                    "Seeked",
                    self,
                    SLOT("_on_seeked(qlonglong)"),
                )
            except Exception as e:
                import logging
                logging.warning(f"[PEEK:MPRIS] Falha silenciosa ao desconectar Seeked antigo: {e}")
            finally:
                self._seeked_connected = False

    def _clear_player(self) -> None:
        """Limpa referências ao player (desconectou ou não existe)."""
        self._disconnect_properties_signal()
        self._volume_timer.stop()
        self._pending_volume = None

        if self._player_service:
            print("[PEEK:MPRIS] Player desconectado.")
            self.player_name_changed.emit("")
        self._player_service = ""
        self._player_iface = None

        # Emite estado vazio para a UI limpar
        if self._last_title or self._last_artist:
            self._last_title = ""
            self._last_artist = ""
            self.track_changed.emit("", "")

        if self._last_art_url:
            self._last_art_url = ""
            self.art_url_changed.emit("")

        if self._last_is_playing:
            self._last_is_playing = False
            self.playback_state_changed.emit(False)

        self._last_track_id = ""
        if self._last_can_go_prev or self._last_can_go_next:
            self._last_can_go_prev = False
            self._last_can_go_next = False
            self.navigation_caps_changed.emit(False, False)

        # Inicia redescoberta periódica apenas se o overlay estiver visível
        if self._overlay_visible and not self._rediscover_timer.isActive():
            self._rediscover_timer.start()

    def _try_rediscover(self) -> None:
        """Callback do timer de fallback: tenta encontrar um novo player."""
        if not self._overlay_visible:
            self._rediscover_timer.stop()
            return
        self._discover_player()

    # ── Ciclo de visibilidade (sob demanda) ──────────────────────────

    def on_overlay_hidden(self) -> None:
        """Suspende redescoberta periódica enquanto o overlay está oculto."""
        self._overlay_visible = False
        self._rediscover_timer.stop()

    def on_overlay_opening(self) -> None:
        """Reativa redescoberta e sincroniza imediatamente player/estado/posição."""
        self._overlay_visible = True
        self._dirty_while_hidden = False

        prev_service = self._player_service
        self._discover_player()

        if self._player_service:
            if self._player_service == prev_service:
                self._refresh_state()
                self._poll_position()
            elif not self._last_is_playing:
                self._poll_position()

        if not self._rediscover_timer.isActive():
            self._rediscover_timer.start()

        self.sync_completed.emit()

    # ── Atualização de estado (event-driven) ─────────────────────────

    @Slot("qlonglong")
    def _on_seeked(self, position_us: int) -> None:
        """Callback do signal Seeked do MPRIS (enviado em microsegundos)."""
        if not self._overlay_visible:
            self._dirty_while_hidden = True
            return
        self.position_changed.emit(position_us)

    @Slot()
    def _on_properties_changed(self) -> None:
        """Callback do signal PropertiesChanged do D-Bus.
        Ignora o payload (PySide6 não desempacota a{sv}).
        Apenas re-lê o estado via os métodos que funcionam.
        """
        if not self._overlay_visible:
            self._dirty_while_hidden = True
            return
        self._refresh_state()

    def _refresh_state(self, force_emit: bool = False) -> None:
        """Lê PlaybackStatus e Metadata do player ativo.

        Chamado quando PropertiesChanged dispara ou após conexão inicial.
        """
        if not self._player_iface or not self._player_iface.isValid():
            self._clear_player()
            return

        # ── Identity ─────────────────────────────────────────────────
        identity = self._read_busctl_property(self._player_service, MPRIS_PATH, "org.mpris.MediaPlayer2", "Identity")
        if not identity:
            identity = self._player_service.removeprefix(MPRIS_PREFIX).capitalize()
        
        if force_emit or identity != self._last_player_name:
            self._last_player_name = identity
            self.player_name_changed.emit(identity)

        # ── PlaybackStatus ───────────────────────────────────────────
        status = self._read_busctl_property(self._player_service, MPRIS_PATH, MPRIS_PLAYER_IFACE, "PlaybackStatus")
        if status is None:
            # Fallback para QDBusInterface caso busctl falhe bizarramente
            try:
                status = self._player_iface.property("PlaybackStatus")
            except Exception:
                status = None

        if status is None:
            self._clear_player()
            return

        is_playing = str(status) == "Playing"
        if force_emit or is_playing != self._last_is_playing:
            self._last_is_playing = is_playing
            self.playback_state_changed.emit(is_playing)
            
            # Quando dá Play/Pause, força sync de position para a UI não extrapolar errado
            self._poll_position()

        # ── Capacidades de navegação (CanGoPrevious / CanGoNext) ─────
        can_prev, can_next = self._read_navigation_caps()
        if (
            force_emit
            or can_prev != self._last_can_go_prev
            or can_next != self._last_can_go_next
        ):
            self._last_can_go_prev = can_prev
            self._last_can_go_next = can_next
            self.navigation_caps_changed.emit(can_prev, can_next)

        # ── Metadata (via busctl --json) ─────────────────────────────
        try:
            metadata = self._read_metadata_busctl()
            if metadata is None:
                return

            title = str(metadata.get("xesam:title", ""))
            artists_raw = metadata.get("xesam:artist", [])
            if isinstance(artists_raw, list) and artists_raw:
                artist = str(artists_raw[0])
            elif isinstance(artists_raw, str):
                artist = artists_raw
            else:
                artist = ""

            if force_emit or title != self._last_title or artist != self._last_artist:
                self._last_title = title
                self._last_artist = artist
                self.track_changed.emit(title, artist)
                
                # Quando a música muda, força sync de position
                self._poll_position()

            # ── Art URL (mpris:artUrl) ───────────────────────────────
            art_url = str(metadata.get("mpris:artUrl", "") or "")
            if force_emit or art_url != self._last_art_url:
                self._last_art_url = art_url
                self.art_url_changed.emit(art_url)

            # ── Track ID (ObjectPath MPRIS) ───────────────────────────
            # busctl retorna string pura do ObjectPath (ex: /com/spotify/track/...)
            self._last_track_id = str(metadata.get("mpris:trackid", ""))

            length_us = metadata.get("mpris:length", 0)
            if isinstance(length_us, (int, float)):
                self.duration_changed.emit(int(length_us))

        except Exception as e:
            print(f"[PEEK:MPRIS] Erro ao ler Metadata: {e}")
            
    @Slot()
    def _poll_position(self) -> None:
        """Lê a propriedade Position (microssegundos) do MPRIS via busctl."""
        if not self._player_iface or not self._player_iface.isValid() or not self._player_service:
            return
            
        try:
            # PySide6 falha ao ler Int64 ('x') via property(), retorna None. Usamos busctl.
            result = subprocess.run(
                [
                    "busctl", "--user", "get-property",
                    self._player_service,
                    MPRIS_PATH,
                    MPRIS_PLAYER_IFACE,
                    "Position",
                ],
                capture_output=True,
                text=True,
                timeout=1,
            )
            if result.returncode == 0:
                parts = result.stdout.strip().split()
                if len(parts) >= 2 and parts[0] == "x":
                    self.position_changed.emit(int(parts[1]))
        except Exception:
            pass # Pode dar erro se o player estiver fechando

    def _read_metadata_busctl(self) -> dict[str, object] | None:
        """Lê Metadata via `busctl --json=short get-property`.

        Retorna dict com valores já desembrulhados, ex:
          {"xesam:title": "Song", "xesam:artist": ["Artist"], ...}

        busctl está disponível em todo sistema com systemd (inclui Nobara/Fedora).
        Overhead: ~5ms por chamada local.
        """
        if not self._player_service:
            return None

        try:
            result = subprocess.run(
                [
                    "busctl", "--user", "--json=short", "get-property",
                    self._player_service,
                    MPRIS_PATH,
                    MPRIS_PLAYER_IFACE,
                    "Metadata",
                ],
                capture_output=True,
                text=True,
                timeout=2,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None

        if result.returncode != 0:
            return None

        try:
            parsed = json.loads(result.stdout)
        except json.JSONDecodeError:
            return None

        # busctl --json=short retorna: {"type":"a{sv}","data":{...}}
        # Cada valor dentro de "data" é {"type":"s","data":"value"}
        raw_data = parsed.get("data", {})
        metadata: dict[str, object] = {}
        for key, entry in raw_data.items():
            if isinstance(entry, dict):
                metadata[key] = entry.get("data")
            else:
                metadata[key] = entry
        return metadata

    # ── Controles (Slots públicos) ───────────────────────────────────

    @Slot()
    def play_pause(self) -> None:
        """Alterna entre play e pause no player ativo.

        Atualização otimista: inverte o estado na UI imediatamente,
        sem esperar o signal PropertiesChanged do player.
        """
        self._call_player_method("PlayPause")
        # Otimismo: inverte o estado local e emite
        self._last_is_playing = not self._last_is_playing
        self.playback_state_changed.emit(self._last_is_playing)

    @Slot()
    def next_track(self) -> None:
        """Avança para a próxima faixa."""
        self._call_player_method("Next")

    @Slot()
    def previous_track(self) -> None:
        """Volta para a faixa anterior."""
        self._call_player_method("Previous")

    @Slot(int)
    def set_position(self, pos_s: int) -> None:
        """Envia SetPosition via busctl com assinatura ox (ObjectPath + Int64).

        Motivo do subprocess:
        O PySide6 serializa int Python como D-Bus 'i' (Int32). A interface MPRIS
        exige 'x' (Int64). A única forma confiável de garantir o tipo correto no
        PySide6 é delegar ao busctl, que aceita a assinatura explícita 'ox'.
        Overhead: ~5ms por chamada local, idêntico ao que já usamos no busctl de Metadata.
        """
        if not self._player_service or not self._last_track_id:
            return

        pos_us = pos_s * 1_000_000  # Converter segundos → microssegundos (Int64)
        try:
            subprocess.run(
                [
                    "busctl", "--user", "call",
                    self._player_service,
                    MPRIS_PATH,
                    MPRIS_PLAYER_IFACE,
                    "SetPosition", "ox",
                    self._last_track_id,
                    str(pos_us),
                ],
                capture_output=True,
                timeout=2,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            print(f"[PEEK:MPRIS] Erro ao enviar SetPosition: {e}")

    def _call_player_method(self, method: str) -> None:
        """Chama um método void na interface do player MPRIS."""
        if not self._player_iface or not self._player_iface.isValid():
            return
        self._player_iface.call(method)

    def set_volume(self, volume: float) -> None:
        """Agenda sincronização de volume (0.0 a 1.0) no MPRIS com debounce (~80ms)."""
        if not self._player_service:
            return
        self._pending_volume = max(0.0, min(1.0, float(volume)))
        self._volume_timer.start()

    def _flush_volume(self) -> None:
        volume = self._pending_volume
        self._pending_volume = None
        if volume is None or not self._player_service:
            return
        try:
            subprocess.run(
                [
                    "busctl", "--user", "call",
                    self._player_service,
                    MPRIS_PATH,
                    "org.freedesktop.DBus.Properties",
                    "Set", "ssv",
                    MPRIS_PLAYER_IFACE,
                    "Volume", "d",
                    str(volume),
                ],
                capture_output=True,
                timeout=1,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            print(f"[PEEK:MPRIS] Erro ao sincronizar Volume no MPRIS: {e}")

    def list_players(self) -> list[dict[str, object]]:
        """Lista todos os players MPRIS ativos no D-Bus de sessão."""
        names = self._list_bus_names()
        mpris_names = [n for n in names if n.startswith(MPRIS_PREFIX)]
        players: list[dict[str, object]] = []
        for service in mpris_names:
            identity = self._read_busctl_property(
                service, MPRIS_PATH, "org.mpris.MediaPlayer2", "Identity"
            )
            if not identity:
                identity = service.removeprefix(MPRIS_PREFIX).capitalize()
            status = (
                self._read_busctl_property(
                    service, MPRIS_PATH, MPRIS_PLAYER_IFACE, "PlaybackStatus"
                )
                or "Stopped"
            )
            players.append({
                "service": service,
                "identity": identity,
                "status": status,
                "is_active": service == self._player_service,
            })
        return players

    @Slot(str)
    def select_player(self, service: str) -> None:
        """Fixa e conecta imediatamente ao player MPRIS escolhido pelo usuário."""
        if not service:
            return
        self._preferred_service = service
        if service != self._player_service:
            self._connect_to_player(service)
        else:
            self._refresh_state(force_emit=True)

    @property
    def active_player_name(self) -> str:
        return self._last_player_name

    @property
    def active_player_service(self) -> str:
        return self._player_service
