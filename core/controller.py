"""Controller — O cérebro do PEEK.

Registra-se no D-Bus (org.peek.App) e expõe toggle/slide_in/slide_out.
O KWin Script dispara esses métodos quando o mouse encosta na borda.
Gerencia o timer de auto-hide quando o mouse sai da sidebar."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import ClassInfo, QCoreApplication, QObject, QPoint, QTimer, Slot, Qt

from core.config import load_config
from core.dbus_service import register_dbus_service

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget

    from core.plugins.manager import PluginManager
    from services.art_downloader import ArtDownloader
    from services.audio_client import AudioClient
    from services.audio_visualizer import AudioVisualizer
    from services.mpris_client import MprisClient
    from ui.sidebar_window import SidebarWindow


@ClassInfo({"D-Bus Interface": "org.peek.App"})
class Controller(QObject):
    """Conecta o D-Bus (input externo) com a sidebar (UI).

    Fluxo:
    1. KWin Script detecta borda → chama Toggle via D-Bus.
    2. Controller mostra/esconde a sidebar.
    3. Mouse sai da sidebar → timer de 400ms → slide_out automático.
    4. Mouse re-entra na sidebar antes do timeout → timer cancelado.
    """

    HIDE_DELAY_MS: int = 350
    SURVIVAL_MS: int = 3_500  # Fecha sozinha se o mouse não entrar após abertura via D-Bus

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)

        # Lazy-init: UI e workers ficam em None no boot --daemon até o primeiro
        # Toggle/SlideIn para minimizar consumo de RAM em idle.
        self._initialized: bool = False
        self._anchor: QWidget | None = None
        self._sidebar: SidebarWindow | None = None
        self._mpris: MprisClient | None = None
        self._art_downloader: ArtDownloader | None = None
        self._audio: AudioClient | None = None
        self._visualizer: AudioVisualizer | None = None
        self._last_is_playing: bool = False
        self._is_service_active: bool = True  # Estado do serviço (pode ser pausado via GUI)
        self._menu_open: bool = False
        self._config: dict = load_config()
        self._plugin_manager: PluginManager | None = None

        # Timer de auto-hide: ativado quando o mouse SAI da sidebar
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.setInterval(self.HIDE_DELAY_MS)
        self._hide_timer.timeout.connect(self._do_slide_out)

        # Survival timer: ativado quando a sidebar ABRE via D-Bus.
        # Se o mouse não entrar na janela antes do timeout, ela fecha sozinha.
        self._survival_timer = QTimer(self)
        self._survival_timer.setSingleShot(True)
        self._survival_timer.setInterval(self.SURVIVAL_MS)
        self._survival_timer.timeout.connect(self._do_slide_out)

    def _ensure_initialized(self) -> None:
        """Instancia âncora (fallback), sidebar, workers e conecta sinais na primeira demanda."""
        if self._initialized:
            return

        from PySide6.QtGui import QGuiApplication
        from PySide6.QtWidgets import QWidget

        from core.layer_shell import is_layer_shell_available
        from core.plugins.manager import PluginManager
        from services.art_downloader import ArtDownloader
        from services.audio_client import AudioClient
        from services.audio_visualizer import AudioVisualizer
        from services.mpris_client import MprisClient
        from ui.sidebar_window import SidebarWindow

        if is_layer_shell_available():
            self._anchor = None
            self._sidebar = SidebarWindow(parent=None, use_layer_shell=True)
            print("[PEEK:Daemon] Sidebar em modo LayerShell (LayerOverlay, sem foco).")
        else:
            # Fallback para ambientes sem LayerShellQt: âncora invisível para Qt.ToolTip
            self._anchor = QWidget()
            self._anchor.setWindowFlags(
                Qt.WindowType.Tool
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowTransparentForInput
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            self._anchor.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            self._anchor.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self._anchor.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                self._anchor.setGeometry(screen.availableGeometry())
            self._anchor.hide()  # Inicia oculta no background (taskbar limpa)

            self._sidebar = SidebarWindow(self._anchor, use_layer_shell=False)
            self._sidebar.hidden_fully.connect(self._anchor.hide)

        self._apply_config_to_sidebar()
        self._plugin_manager = PluginManager(self._sidebar, self)
        self._plugin_manager.sync_config(
            self._config["enabled_plugins"],
            self._config["plugin_settings"],
        )
        self._mpris = MprisClient(self)
        self._art_downloader = ArtDownloader(self)
        self._audio = AudioClient(self)
        self._visualizer = AudioVisualizer(self)

        self._connect_signals()
        self._apply_visualizer_config()
        self._initialized = True
        print("[PEEK:Daemon] UI e workers inicializados sob demanda.")

    def _connect_signals(self) -> None:
        assert self._sidebar is not None
        assert self._mpris is not None
        assert self._art_downloader is not None
        assert self._audio is not None

        # Sidebar hide/show & guarda de menus Wayland
        self._sidebar.mouse_entered.connect(self._on_mouse_entered)
        self._sidebar.mouse_left.connect(self._schedule_hide)
        self._sidebar.menu_opened.connect(self._on_menu_opened)
        self._sidebar.menu_closed.connect(self._on_menu_closed)
        self._sidebar.hidden_fully.connect(self._on_overlay_hidden)
        app = QCoreApplication.instance()
        if app is not None:
            if self._plugin_manager is not None:
                app.aboutToQuit.connect(self._plugin_manager.teardown_all)
            app.aboutToQuit.connect(self._audio.stop)
            if self._visualizer is not None:
                app.aboutToQuit.connect(self._visualizer.stop)
        self._sidebar.output_menu_requested.connect(self._on_output_menu_requested)
        self._sidebar.mic_menu_requested.connect(self._on_mic_menu_requested)
        self._sidebar.player_menu_requested.connect(self._on_player_menu_requested)

        # MPRIS serviço → UI (Conectados! O fluxo está ativo)
        media = self._sidebar.media_player
        self._mpris.track_changed.connect(media.update_track)
        self._mpris.playback_state_changed.connect(media.update_playback_state)
        self._mpris.navigation_caps_changed.connect(media.update_navigation_caps)
        self._mpris.player_name_changed.connect(media.update_player_name)
        self._mpris.position_changed.connect(media.update_position)
        self._mpris.duration_changed.connect(media.update_duration)

        # MPRIS → ArtDownloader → UI (pipeline de capa do álbum)
        self._mpris.art_url_changed.connect(self._art_downloader.fetch)
        self._art_downloader.art_ready.connect(media.update_art)
        self._art_downloader.art_cleared.connect(media.clear_art)

        # UI → MPRIS serviço
        media.play_pause_clicked.connect(self._mpris.play_pause)
        media.next_clicked.connect(self._mpris.next_track)
        media.previous_clicked.connect(self._mpris.previous_track)
        media.seek_requested.connect(self._mpris.set_position)

        # MPRIS → AudioVisualizer (opcional, por player, sob demanda)
        if self._visualizer is not None:
            self._mpris.playback_state_changed.connect(self._on_visualizer_playback_state)
            self._mpris.player_name_changed.connect(self._on_visualizer_player_changed)
            self._visualizer.bands_updated.connect(media.update_spectrum)
            self._visualizer.status_changed.connect(media.update_visualizer_status)

        # Audio (Backend) → UI
        vol_slider = self._sidebar.volume_slider
        self._audio.master_volume_changed.connect(vol_slider.set_volume)
        self._audio.master_mute_changed.connect(vol_slider.set_muted)
        self._audio.app_volumes_changed.connect(self._sidebar.update_app_sliders)
        self._audio.mic_mute_changed.connect(self._sidebar.on_mic_mute_changed)

        # UI → Audio (Backend)
        vol_slider.volume_changed.connect(self._audio.set_master_volume)
        self._sidebar.app_volume_changed.connect(self._on_app_volume_changed)
        self._sidebar.app_mute_toggled.connect(self._audio.toggle_stream_mute)
        self._sidebar.master_mute_requested.connect(self._audio.toggle_master_mute)
        self._sidebar.mic_mute_requested.connect(self._audio.toggle_mic_mute)
        self._sidebar.mic_gain_adjusted.connect(self._audio.adjust_mic_volume)
        self._sidebar.output_cycle_requested.connect(self._audio.cycle_default_sink)
        self._sidebar.sink_selected.connect(self._audio.set_default_sink)
        self._sidebar.source_selected.connect(self._audio.set_default_source)
        self._sidebar.player_selected.connect(self._mpris.select_player)
        self._sidebar.balance_changed.connect(self._audio.set_master_balance)
        self._sidebar.mono_toggled.connect(self._audio.set_mono_mode)
        
        # Força o MPRIS a popular a UI após todas as conexões terem sido feitas
        self._mpris.force_sync_ui()

    # ── Handlers internos (NÃO são @Slot, não aparecem no D-Bus) ────

    def _on_app_volume_changed(self, stream_index: int, vol_percent: int) -> None:
        """Sincroniza o volume do app no PulseAudio e, se for o player ativo, no MPRIS."""
        if self._audio is None or self._mpris is None:
            return
        self._audio.set_app_volume(stream_index, vol_percent)
        
        stream_name = self._audio.get_stream_name(stream_index)
        active_player = self._mpris.active_player_name
        
        if stream_name and active_player:
            # Comparação case-insensitive (ex: "spotify" in "Spotify")
            if stream_name.lower() in active_player.lower() or active_player.lower() in stream_name.lower():
                self._mpris.set_volume(vol_percent / 100.0)

    def _apply_visualizer_config(self) -> None:
        enabled = bool(self._config.get("visualizer_enabled", False))
        if self._sidebar is not None:
            self._sidebar.media_player.set_visualizer_enabled(enabled)
        if self._visualizer is not None:
            self._visualizer.set_enabled(enabled)
            if self._mpris is not None:
                self._visualizer.set_mpris_state(
                    self._mpris.active_player_service,
                    self._mpris.active_player_name,
                    self._last_is_playing,
                )

    def _on_visualizer_playback_state(self, is_playing: bool) -> None:
        self._last_is_playing = bool(is_playing)
        if self._visualizer is not None and self._mpris is not None:
            self._visualizer.set_mpris_state(
                self._mpris.active_player_service,
                self._mpris.active_player_name,
                self._last_is_playing,
            )

    def _on_visualizer_player_changed(self, player_name: str) -> None:
        if self._visualizer is not None and self._mpris is not None:
            self._visualizer.set_mpris_state(
                self._mpris.active_player_service,
                player_name,
                self._last_is_playing,
            )

    def _apply_config_to_sidebar(self) -> None:
        if self._sidebar is None:
            return
        self._sidebar.set_trigger_edge(self._config["trigger_edge"])
        self._sidebar.apply_appearance(
            self._config["bg_color"],
            self._config["primary_color"],
            self._config["bg_opacity"],
        )
        self._apply_visualizer_config()

    def _on_output_menu_requested(self, global_pos: QPoint) -> None:
        if self._sidebar is None or self._audio is None:
            return
        self._sidebar.show_output_menu(
            self._audio.get_sinks(),
            self._audio.is_master_muted(),
            self._audio.get_master_balance(),
            self._audio.is_mono_enabled(),
            global_pos,
        )

    def _on_mic_menu_requested(self, global_pos: QPoint) -> None:
        if self._sidebar is None or self._audio is None:
            return
        self._sidebar.show_mic_menu(
            self._audio.get_sources(),
            self._audio.is_mic_muted(),
            global_pos,
            mic_volume=self._audio.get_mic_volume(),
        )

    def _on_player_menu_requested(self, global_pos: QPoint) -> None:
        if self._sidebar is None or self._mpris is None:
            return
        self._sidebar.show_player_menu(self._mpris.list_players(), global_pos)

    def _on_menu_opened(self) -> None:
        """Trava o auto-hide enquanto um QMenu de contexto estiver aberto no Wayland."""
        self._menu_open = True
        self._hide_timer.stop()
        self._survival_timer.stop()

    def _on_menu_closed(self) -> None:
        """Libera a trava após fechar o popup; só agenda hide se cursor não estiver dentro."""
        self._menu_open = False
        if (
            self._sidebar is not None
            and self._sidebar.is_visible
            and not self._sidebar.is_pointer_inside_surface()
        ):
            self._hide_timer.start()

    def _on_mouse_entered(self) -> None:
        """Mouse entrou na sidebar: cancela hide timer E survival timer."""
        self._hide_timer.stop()
        self._survival_timer.stop()

    def _cancel_hide(self) -> None:
        self._hide_timer.stop()

    def _schedule_hide(self) -> None:
        if self._menu_open:
            return
        self._hide_timer.start()

    def _do_slide_out(self) -> None:
        if self._menu_open:
            return
        if self._sidebar is not None:
            self._sidebar.slide_out()

    def _sync_mpris_on_open(self) -> None:
        if self._sidebar is not None and self._sidebar.is_visible and self._mpris is not None:
            self._mpris.on_overlay_opening()

    def _on_overlay_hidden(self) -> None:
        """Suspende timers e polling periódico quando a sidebar está totalmente oculta."""
        if self._sidebar is not None and self._sidebar.is_visible:
            return
        self._hide_timer.stop()
        self._survival_timer.stop()
        if self._sidebar is not None and not self._sidebar.has_open_menu():
            self._menu_open = False
        if self._sidebar is not None:
            self._sidebar.media_player.set_overlay_visible(False)
        if self._audio is not None:
            self._audio.on_overlay_hidden()
        if self._visualizer is not None:
            self._visualizer.set_overlay_visible(False)
        if self._mpris is not None:
            self._mpris.on_overlay_hidden()
        if self._plugin_manager is not None:
            self._plugin_manager.on_overlay_hidden()

    def _open_overlay(self) -> None:
        """Fluxo unificado de abertura (usado por Toggle e SlideIn)."""
        if self._initialized and self._sidebar is not None and self._sidebar.is_visible:
            self._hide_timer.stop()
            return
        was_initialized = self._initialized
        self._ensure_initialized()
        assert self._sidebar is not None
        self._hide_timer.stop()

        if was_initialized and self._audio is not None:
            self._audio.on_overlay_opening()

        if self._anchor is not None:
            self._anchor.show()  # Mostra a âncora antes da animação (modo fallback)
        self._sidebar.slide_in()
        self._sidebar.media_player.set_overlay_visible(True)
        if self._visualizer is not None:
            self._visualizer.set_overlay_visible(True)

        if self._plugin_manager is not None:
            self._plugin_manager.on_overlay_shown()

        if was_initialized and self._mpris is not None:
            QTimer.singleShot(0, self._sync_mpris_on_open)

        self._survival_timer.start()  # Arma o timer de sobrevivência

    # ── API pública — exposta diretamente no D-Bus ────────────────────

    @Slot()
    def Toggle(self) -> None:
        """Alterna visibilidade da sidebar (bloqueado se serviço pausado)."""
        if not self._is_service_active:
            return
        if self._initialized and self._sidebar is not None and self._sidebar.is_visible:
            self._hide_timer.stop()
            self._survival_timer.stop()
            self._sidebar.slide_out()
        else:
            self._open_overlay()

    @Slot()
    def SlideIn(self) -> None:
        """Mostra a sidebar (bloqueado se serviço pausado)."""
        if not self._is_service_active:
            return
        self._open_overlay()

    @Slot()
    def SlideOut(self) -> None:
        """Esconde a sidebar (idempotente)."""
        self._hide_timer.stop()
        self._survival_timer.stop()
        if self._sidebar is not None:
            self._sidebar.slide_out()

    @Slot(bool)
    def SetServiceActive(self, active: bool) -> None:  # noqa: N802
        """Pausa ou retoma a detecção de borda. Chamado pelo Control Center via D-Bus."""
        self._is_service_active = active
        if not active:
            # Fecha a sidebar imediatamente ao pausar
            self._hide_timer.stop()
            self._survival_timer.stop()
            if self._sidebar is not None:
                self._sidebar.slide_out()

    @Slot()
    def ReloadConfig(self) -> None:  # noqa: N802
        """Recarrega config.json e reaplica aparência/borda/Peeklets na sidebar."""
        self._config = load_config()
        self._apply_config_to_sidebar()
        if self._plugin_manager is not None:
            self._plugin_manager.sync_config(
                self._config["enabled_plugins"],
                self._config["plugin_settings"],
            )

    @Slot(str, str, int)
    def PreviewAppearance(self, bg_color: str, primary_color: str, bg_opacity: int) -> None:  # noqa: N802
        """Aplica prévia em tempo real de aparência sem gravar em disco."""
        if self._sidebar is not None:
            self._sidebar.apply_appearance(bg_color, primary_color, bg_opacity)
        if self._plugin_manager is not None:
            self._plugin_manager.on_accent_color_changed(primary_color)

    @Slot(result=bool)
    def IsServiceActive(self) -> bool:  # noqa: N802
        """Retorna se a detecção de borda está ativa (usado pelo Control Center)."""
        return self._is_service_active

    # ── Inicialização ────────────────────────────────────────────

    def start(self) -> None:
        """Registra o D-Bus. A sidebar começa escondida."""
        if not register_dbus_service(self):
            print("[PEEK] AVISO: D-Bus não registrado. Use 'qdbus' para diagnóstico.")
