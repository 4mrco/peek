"""Cliente PulseAudio — monitora e controla volumes via pulsectl.

Roda em uma QThread separada para nunca bloquear a UI.

Arquitetura:
  - _AudioWorker: vive na thread dedicada, faz polling do PulseAudio
    a cada 500ms e emite sinais quando volumes mudam.
  - AudioClient: QObject na thread principal, expõe os sinais do worker
    e slots para a UI alterar volumes.

Sinais emitidos (thread-safe via Qt::QueuedConnection automático):
  - master_volume_changed(int)  — volume do sink principal (0–100).
  - master_mute_changed(bool)   — mute do sink principal.
  - app_volumes_changed(list)   — lista de dicts com info de cada app.

Slots para a UI:
  - set_master_volume(int)      — define volume do sink principal.
  - toggle_master_mute()        — alterna mute do sink principal.
  - toggle_stream_mute(index)   — alterna mute de um sink input específico.
  - toggle_mic_mute()           — alterna mute da source padrão (microfone).
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
import traceback
from typing import Any

import pulsectl

from PySide6.QtCore import QMetaObject, QObject, QThread, QTimer, Qt, Signal, Slot


# Intervalo de polling (ms) — pulsectl event_callback é bloqueante,
# polling leve é mais seguro e previsível com Qt.
POLL_INTERVAL_MS: int = 500
MONO_SINK_NAME: str = "peek_mono_sink"


def _channels_to_balance(values: list[float]) -> float:
    """Converte volumes por canal [L, R, ...] em balanço normalizado [-1.0, 1.0]."""
    if len(values) < 2:
        return 0.0
    left = float(values[0])
    right = float(values[1])
    peak = max(left, right)
    if peak <= 1e-6:
        return 0.0
    if left >= right:
        bal = -(1.0 - (right / left))
    else:
        bal = 1.0 - (left / right)
    return max(-1.0, min(1.0, bal))


def _apply_balance_to_volume(vol_norm: float, balance: float, n_channels: int) -> list[float]:
    """Calcula os volumes por canal preservando pico (vol_norm) e balanço [-1.0, 1.0]."""
    vol = max(0.0, min(1.0, float(vol_norm)))
    bal = max(-1.0, min(1.0, float(balance)))
    if n_channels < 2:
        return [vol] * max(1, n_channels)
    if bal <= 0.0:
        left = vol
        right = vol * (1.0 + bal)
    else:
        left = vol * (1.0 - bal)
        right = vol
    if n_channels == 2:
        return [left, right]
    return [left, right] + [vol] * (n_channels - 2)


class _AudioWorker(QObject):
    """Worker que roda na thread dedicada do PulseAudio.

    Faz polling periódico do estado do PulseAudio e emite sinais
    quando detecta mudanças no volume ou mute.
    """

    master_volume_changed = Signal(int)
    master_mute_changed   = Signal(bool)
    app_volumes_changed   = Signal(list)
    mic_mute_changed      = Signal(bool)  # estado de mute do microfone padrão
    mic_volume_changed    = Signal(int)   # ganho da source padrão (0–150)
    sync_completed        = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._pulse: pulsectl.Pulse | None = None
        self._timer: QTimer | None = None
        self._polling_active: bool = True
        self._write_seq: int = 0
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending_master_vol: int | None = None
        self._pending_app_vols: dict[int, int] = {}
        self._pending_balance: float | None = None
        self._drain_scheduled: bool = False

        # Cache para só emitir quando mudar
        self._last_master_vol:  int            = -1
        self._last_master_mute: bool | None    = None
        self._last_apps:        list[dict[str, Any]] = []
        self._last_mic_mute:    bool | None    = None
        self._last_mic_vol:     int            = 100
        self._sinks_cache:      list[dict[str, Any]] = []
        self._sources_cache:    list[dict[str, Any]] = []
        self._last_balance:     float                = 0.0
        self._is_mono:          bool                 = False
        self._mono_base_sink:   str                  = ""
        self._ever_connected:   bool                 = False

    def mark_user_write(self) -> None:
        """Registra escrita do usuário para impedir que um poll em voo sobrescreva o estado."""
        with self._write_lock:
            self._write_seq += 1

    def _get_write_seq(self) -> int:
        with self._write_lock:
            return self._write_seq

    def _close_pulse(self) -> None:
        """Fecha e limpa a conexão persistente de leitura com o PulseAudio."""
        if self._pulse is not None:
            try:
                self._pulse.close()
            except Exception:
                pass
            self._pulse = None

    def _ensure_connected(self) -> bool:
        if self._pulse is not None:
            return True
        try:
            self._pulse = pulsectl.Pulse("peek-volume")
            if not self._ever_connected:
                self._ever_connected = True
                print("[PEEK:Audio] Conectado ao PulseAudio.")
            return True
        except Exception as e:
            print(f"[PEEK:Audio] Falha ao conectar ao PulseAudio: {e}")
            self._close_pulse()
            return False

    @Slot()
    def start(self) -> None:
        """Inicializa a conexão com PulseAudio e o timer de polling.

        Chamado automaticamente quando a thread inicia (via QThread.started).
        """
        self._timer = QTimer(self)
        self._timer.setInterval(POLL_INTERVAL_MS)
        self._timer.timeout.connect(self._poll)

        if self._ensure_connected():
            self._poll()

        with self._state_lock:
            active = self._polling_active
        if active:
            self._timer.start()

    @Slot(bool)
    def set_polling_active(self, active: bool) -> None:
        """Ativa (com refresh imediato) ou pausa o polling na AudioThread."""
        active = bool(active)
        with self._state_lock:
            self._polling_active = active
        if active:
            self._poll()
            if self._timer is not None and not self._timer.isActive():
                self._timer.start()
        else:
            if self._timer is not None and self._timer.isActive():
                self._timer.stop()
            self._close_pulse()

    @Slot()
    def stop(self) -> None:
        """Para o timer, fecha a conexão e limpa peek_mono_sink se ativo."""
        with self._state_lock:
            self._polling_active = False
            was_mono = self._is_mono
        if self._timer:
            self._timer.stop()
        self._close_pulse()
        if was_mono:
            self.set_mono_mode(False)

    def _poll(self) -> None:
        """Lê o estado atual do PulseAudio e emite sinais se mudou."""
        if not self._ensure_connected():
            return

        seq_before = self._get_write_seq()
        try:
            self._poll_master(seq_before)
            self._poll_apps(seq_before)
            self._poll_mic(seq_before)
            self.sync_completed.emit()
        except (pulsectl.PulseError, OSError) as e:
            print(f"[PEEK:Audio] Conexão PulseAudio perdida ({e}); reconectará sob demanda.")
            self._close_pulse()
        except Exception:
            print("[PEEK:Audio] Erro no polling:")
            traceback.print_exc()

    def _poll_master(self, seq_before: int | None = None) -> None:
        """Lê volume e mute do sink padrão."""
        assert self._pulse is not None

        server_info = self._pulse.server_info()
        default_name = server_info.default_sink_name
        sinks = self._pulse.sink_list()
        if seq_before is not None and self._get_write_seq() != seq_before:
            return

        recovered_base = ""
        if default_name == MONO_SINK_NAME:
            with self._state_lock:
                has_base = bool(self._mono_base_sink)
            if not has_base:
                recovered_base = self._extract_mono_master_from_modules(self._pulse)

        with self._state_lock:
            self._is_mono = (default_name == MONO_SINK_NAME)
            if default_name and default_name != MONO_SINK_NAME:
                self._mono_base_sink = default_name
            elif recovered_base:
                self._mono_base_sink = recovered_base
            active_hw_name = self._mono_base_sink if self._is_mono else default_name
            self._sinks_cache = [
                {
                    "name": s.name,
                    "description": s.description or s.name,
                    "is_default": s.name == active_hw_name,
                }
                for s in sinks
                if s.name != MONO_SINK_NAME
            ]

        default_sink = None
        for s in sinks:
            if s.name == default_name:
                default_sink = s
                break

        if default_sink is None and sinks:
            default_sink = sinks[0]

        if default_sink is None:
            return

        # Pico dos canais preserva o balanço L/R sem derrubar o slider
        ch_vals = list(default_sink.volume.values)
        peak = max(ch_vals) if ch_vals else 0.0
        vol_pct = max(0, min(100, round(peak * 100)))
        bal = _channels_to_balance(ch_vals)
        muted = bool(default_sink.mute)

        emit_vol: int | None = None
        emit_mute: bool | None = None
        with self._state_lock:
            self._last_balance = bal
            if vol_pct != self._last_master_vol:
                self._last_master_vol = vol_pct
                emit_vol = vol_pct
            if muted != self._last_master_mute:
                self._last_master_mute = muted
                emit_mute = muted

        if emit_vol is not None:
            self.master_volume_changed.emit(emit_vol)
        if emit_mute is not None:
            self.master_mute_changed.emit(emit_mute)

    def _poll_apps(self, seq_before: int | None = None) -> None:
        """Lê volumes dos sink inputs (aplicativos)."""
        assert self._pulse is not None

        inputs = self._pulse.sink_input_list()
        if seq_before is not None and self._get_write_seq() != seq_before:
            return

        apps: list[dict[str, Any]] = []

        for si in inputs:
            props = si.proplist or {}
            name = props.get("application.name", si.name or "?")
            raw_pid = str(props.get("application.process.id", "") or "").strip()
            pid = int(raw_pid) if raw_pid.isdigit() else 0
            vol_avg = sum(si.volume.values) / len(si.volume.values)
            vol_pct = max(0, min(100, round(vol_avg * 100)))

            apps.append({
                "index": si.index,
                "name": name,
                "icon_name": props.get("application.icon_name", "") or props.get("media.icon_name", "") or "",
                "app_id": props.get("application.id", "") or props.get("pipewire.access.portal.app_id", "") or "",
                "binary": props.get("application.process.binary", "") or "",
                "pid": pid,
                "volume": vol_pct,
                "mute": bool(si.mute),
            })

        # Compara com cache (por conteúdo)
        emit_apps: list[dict[str, Any]] | None = None
        with self._state_lock:
            if apps != self._last_apps:
                self._last_apps = apps
                emit_apps = [dict(a) for a in apps]
        if emit_apps is not None:
            self.app_volumes_changed.emit(emit_apps)

    def _poll_mic(self, seq_before: int | None = None) -> None:
        """Lê o estado de mute da source padrão (microfone)."""
        assert self._pulse is not None
        server_info = self._pulse.server_info()
        default_src = getattr(server_info, "default_source_name", "") or ""
        sources = self._pulse.source_list()
        if seq_before is not None and self._get_write_seq() != seq_before:
            return

        sources_cache = [
            {
                "name": src.name,
                "description": src.description or src.name,
                "is_default": src.name == default_src,
            }
            for src in sources
            if getattr(src, "monitor_of_sink_name", None) is None
            and not src.name.endswith(".monitor")
        ]
        with self._state_lock:
            self._sources_cache = sources_cache

        if not default_src:
            return

        for src in sources:
            if src.name == default_src:
                muted = bool(src.mute)
                vol_obj = getattr(src, "volume", None)
                ch_vals = list(vol_obj.values) if vol_obj is not None else []
                vol_pct: int | None = None
                if ch_vals:
                    vol_pct = max(0, min(150, round((sum(ch_vals) / len(ch_vals)) * 100)))
                emit_mic_mute: bool | None = None
                emit_mic_vol: int | None = None
                with self._state_lock:
                    if muted != self._last_mic_mute:
                        self._last_mic_mute = muted
                        emit_mic_mute = muted
                    if vol_pct is not None and vol_pct != self._last_mic_vol:
                        self._last_mic_vol = vol_pct
                        emit_mic_vol = vol_pct
                if emit_mic_mute is not None:
                    self.mic_mute_changed.emit(emit_mic_mute)
                if emit_mic_vol is not None:
                    self.mic_volume_changed.emit(emit_mic_vol)
                break

    # ── Métodos chamados da thread principal (via slots) ─────────────

    @Slot(int)
    def set_master_volume(self, value: int) -> None:
        """Define o volume do sink padrão (0–100), preservando o balanço L/R."""
        try:
            with pulsectl.Pulse('peek-writer') as p:
                server_info = p.server_info()
                default_name = server_info.default_sink_name

                for s in p.sink_list():
                    if s.name == default_name:
                        cur_vals = list(s.volume.values)
                        bal = _channels_to_balance(cur_vals)
                        target_vals = _apply_balance_to_volume(value / 100.0, bal, len(cur_vals))
                        p.volume_set(s, pulsectl.PulseVolumeInfo(target_vals))
                        break
        except Exception as e:
            print(f"[PEEK:Audio] Erro ao definir volume master: {e}")

    @Slot()
    def toggle_master_mute(self) -> None:
        """Alterna mute do sink padrão."""
        try:
            with pulsectl.Pulse('peek-writer') as p:
                server_info = p.server_info()
                default_name = server_info.default_sink_name

                for s in p.sink_list():
                    if s.name == default_name:
                        p.mute(s, not s.mute)
                        break
        except Exception as e:
            print(f"[PEEK:Audio] Erro ao alternar mute master: {e}")

    @Slot(int, int)
    def set_app_volume(self, index: int, value: int) -> None:
        """Define o volume de um app específico pelo index (0-100)."""
        try:
            with pulsectl.Pulse('peek-writer') as p:
                for si in p.sink_input_list():
                    if si.index == index:
                        vol = pulsectl.PulseVolumeInfo(value / 100.0, len(si.volume.values))
                        p.volume_set(si, vol)
                        break
        except Exception as e:
            print(f"[PEEK:Audio] Erro ao definir volume do app {index}: {e}")

    def get_stream_name(self, index: int) -> str | None:
        """Recupera o nome do app a partir do seu index no PulseAudio."""
        with self._state_lock:
            for stream in self._last_apps:
                if stream.get("index") == index:
                    return stream.get("name")
        return None

    @Slot(int)
    def toggle_stream_mute(self, index: int) -> None:
        """Alterna o mute de um sink input específico pelo index."""
        try:
            with pulsectl.Pulse('peek-mute-writer') as p:
                for si in p.sink_input_list():
                    if si.index == index:
                        p.mute(si, not bool(si.mute))
                        break
        except Exception as e:
            print(f"[PEEK:Audio] Erro ao alternar mute do stream {index}: {e}")

    @Slot()
    def toggle_mic_mute(self) -> None:
        """Alterna o mute da source padrão (microfone)."""
        try:
            with pulsectl.Pulse('peek-mic-writer') as p:
                server_info = p.server_info()
                default_src = server_info.default_source_name
                for src in p.source_list():
                    if src.name == default_src:
                        p.mute(src, not bool(src.mute))
                        break
        except Exception as e:
            print(f"[PEEK:Audio] Erro ao alternar mute do mic: {e}")

    @Slot(int)
    def set_mic_volume(self, value: int) -> None:
        """Define o ganho da source padrão (microfone) entre 0% e 150%."""
        target = max(0, min(150, int(value)))
        try:
            with pulsectl.Pulse('peek-mic-writer') as p:
                server_info = p.server_info()
                default_src = server_info.default_source_name
                for src in p.source_list():
                    if src.name == default_src:
                        n_ch = max(1, len(src.volume.values))
                        p.volume_set(src, pulsectl.PulseVolumeInfo(target / 100.0, n_ch))
                        emit_vol = False
                        with self._state_lock:
                            if target != self._last_mic_vol:
                                self._last_mic_vol = target
                                emit_vol = True
                        if emit_vol:
                            self.mic_volume_changed.emit(target)
                        break
        except Exception as e:
            print(f"[PEEK:Audio] Erro ao definir ganho do mic: {e}")

    @Slot(int)
    def adjust_mic_volume(self, delta: int) -> int:
        """Ajusta o ganho do microfone padrão por delta (ex.: -5 / +5), clampado em 0–150%."""
        with self._state_lock:
            base_vol = self._last_mic_vol
        new_vol = max(0, min(150, base_vol + int(delta)))
        try:
            with pulsectl.Pulse('peek-mic-writer') as p:
                server_info = p.server_info()
                default_src = server_info.default_source_name
                for src in p.source_list():
                    if src.name == default_src:
                        ch_vals = list(src.volume.values)
                        cur_pct = round((sum(ch_vals) / len(ch_vals)) * 100) if ch_vals else base_vol
                        new_vol = max(0, min(150, cur_pct + int(delta)))
                        p.volume_set(src, pulsectl.PulseVolumeInfo(new_vol / 100.0, max(1, len(ch_vals))))
                        with self._state_lock:
                            self._last_mic_vol = new_vol
                        self.mic_volume_changed.emit(new_vol)
                        break
        except Exception as e:
            print(f"[PEEK:Audio] Erro ao ajustar ganho do mic: {e}")
        return new_vol

    @Slot()
    def cycle_default_sink(self) -> None:
        """Alterna a saída de áudio para o próximo Sink disponível e move os streams ativos."""
        try:
            with pulsectl.Pulse('peek-route-writer') as p:
                sinks = p.sink_list()
                if len(sinks) <= 1:
                    return

                server_info = p.server_info()
                current_default = server_info.default_sink_name

                # Encontra o index do Sink atual na lista
                current_idx = -1
                for i, sink in enumerate(sinks):
                    if sink.name == current_default:
                        current_idx = i
                        break

                # Próximo Sink na lista (circular)
                next_idx = (current_idx + 1) % len(sinks)
                next_sink = sinks[next_idx]

                # Define como padrão
                p.default_set(next_sink)

                # Move todos os Sink Inputs ativos para o novo Sink
                for si in p.sink_input_list():
                    try:
                        p.sink_input_move(si.index, next_sink.index)
                    except Exception as e:
                        print(f"[PEEK:Audio] Erro ao mover stream {si.index} para sink {next_sink.index}: {e}")

                print(f"[PEEK:Audio] Saída de áudio alterada para: {next_sink.description}")
        except Exception as e:
            print(f"[PEEK:Audio] Erro ao alternar a saída de áudio: {e}")

    def is_polling_active(self) -> bool:
        with self._state_lock:
            return self._polling_active

    def get_sinks(self) -> list[dict[str, Any]]:
        """Retorna cópia rasa da lista cacheada de saídas (sinks)."""
        with self._state_lock:
            return [dict(item) for item in self._sinks_cache]

    def get_sources(self) -> list[dict[str, Any]]:
        """Retorna cópia rasa da lista cacheada de entradas (sources sem monitors)."""
        with self._state_lock:
            return [dict(item) for item in self._sources_cache]

    def is_master_muted(self) -> bool:
        with self._state_lock:
            return bool(self._last_master_mute)

    def is_mic_muted(self) -> bool:
        with self._state_lock:
            return bool(self._last_mic_mute)

    def get_mic_volume(self) -> int:
        with self._state_lock:
            return int(self._last_mic_vol)

    def get_master_balance(self) -> float:
        with self._state_lock:
            return self._last_balance

    def is_mono_enabled(self) -> bool:
        with self._state_lock:
            return self._is_mono

    def enqueue_master_volume(self, value: int) -> bool:
        """Agenda escrita coalescida de volume master; retorna True se precisa emitir drain."""
        with self._pending_lock:
            self._pending_master_vol = int(value)
            if not self._drain_scheduled:
                self._drain_scheduled = True
                return True
            return False

    def enqueue_app_volume(self, index: int, value: int) -> bool:
        """Agenda escrita coalescida de volume de app; retorna True se precisa emitir drain."""
        with self._pending_lock:
            self._pending_app_vols[int(index)] = int(value)
            if not self._drain_scheduled:
                self._drain_scheduled = True
                return True
            return False

    def enqueue_master_balance(self, balance: float) -> bool:
        """Agenda escrita coalescida de balanço L/R; retorna True se precisa emitir drain."""
        with self._pending_lock:
            self._pending_balance = float(balance)
            if not self._drain_scheduled:
                self._drain_scheduled = True
                return True
            return False

    @Slot()
    def drain_pending_sliders(self) -> None:
        """Consome apenas o último valor pendente de sliders na AudioThread."""
        while True:
            with self._pending_lock:
                master_vol = self._pending_master_vol
                self._pending_master_vol = None
                app_vols = self._pending_app_vols
                self._pending_app_vols = {}
                balance = self._pending_balance
                self._pending_balance = None
                if master_vol is None and not app_vols and balance is None:
                    self._drain_scheduled = False
                    return

            if master_vol is not None:
                self.set_master_volume(master_vol)
            for idx, val in app_vols.items():
                self.set_app_volume(idx, val)
            if balance is not None:
                self.set_master_balance(balance)

    @Slot(float)
    def set_master_balance(self, balance: float) -> None:
        """Define o balanço L/R (-1.0 a 1.0) no sink padrão sem perder o volume de pico."""
        bal = max(-1.0, min(1.0, float(balance)))
        with self._state_lock:
            self._last_balance = bal
        try:
            with pulsectl.Pulse("peek-balance-writer") as p:
                default_name = p.server_info().default_sink_name
                for s in p.sink_list():
                    if s.name == default_name:
                        cur_vals = list(s.volume.values)
                        peak = max(cur_vals) if cur_vals else 0.5
                        target_vals = _apply_balance_to_volume(peak, bal, len(cur_vals))
                        p.volume_set(s, pulsectl.PulseVolumeInfo(target_vals))
                        break
        except Exception as e:
            print(f"[PEEK:Audio] Erro ao definir balanço master: {e}")

    def _find_mono_module_index(self, p: pulsectl.Pulse) -> int | None:
        try:
            modules = p.module_list()
        except (AttributeError, pulsectl.PulseError, OSError):
            return None
        for mod in modules:
            arg = getattr(mod, "argument", "") or ""
            if MONO_SINK_NAME in arg:
                return mod.index
        return None

    def _extract_mono_master_from_modules(self, p: pulsectl.Pulse) -> str:
        """Recupera master=<sink> dos argumentos de module-remap-sink (sobrevive a restart)."""
        try:
            modules = p.module_list()
        except (AttributeError, pulsectl.PulseError, OSError):
            return ""
        for mod in modules:
            arg = getattr(mod, "argument", "") or ""
            if MONO_SINK_NAME not in arg:
                continue
            match = re.search(r'(?:^|\s)master=("[^"]+"|\'[^\']+\'|\S+)', arg)
            if match:
                master = match.group(1).strip("\"'")
                if master and master != MONO_SINK_NAME:
                    return master
        return ""

    @Slot(bool)
    def set_mono_mode(self, enabled: bool) -> None:
        """Ativa ou desativa downmix Mono via module-remap-sink mantendo volume/mute."""
        try:
            with pulsectl.Pulse("peek-mono-writer") as p:
                server_info = p.server_info()
                default_name = server_info.default_sink_name
                sinks = p.sink_list()

                if enabled:
                    with self._state_lock:
                        cached_base = self._mono_base_sink
                    base_name = default_name if default_name and default_name != MONO_SINK_NAME else cached_base
                    if not base_name:
                        hw = next((s for s in sinks if s.name != MONO_SINK_NAME), None)
                        base_name = hw.name if hw is not None else ""
                    if not base_name:
                        return
                    with self._state_lock:
                        self._mono_base_sink = base_name
                    base_sink = next((s for s in sinks if s.name == base_name), None)

                    mono_sink = next((s for s in sinks if s.name == MONO_SINK_NAME), None)
                    if mono_sink is None:
                        args = (
                            f"sink_name={MONO_SINK_NAME} master={base_name} "
                            "channels=2 channel_map=mono,mono remix=yes "
                            "sink_properties=\"device.description='Mono (PEEK)'\""
                        )
                        try:
                            p.module_load("module-remap-sink", args)
                        except Exception:
                            subprocess.run(
                                ["pactl", "load-module", "module-remap-sink", *args.split()],
                                capture_output=True,
                                check=False,
                                timeout=2,
                            )
                        for _ in range(10):
                            time.sleep(0.03)
                            mono_sink = next((s for s in p.sink_list() if s.name == MONO_SINK_NAME), None)
                            if mono_sink is not None:
                                break

                    if mono_sink is None:
                        return

                    if base_sink is not None:
                        base_vals = list(base_sink.volume.values)
                        p.volume_set(mono_sink, pulsectl.PulseVolumeInfo(base_vals[:len(mono_sink.volume.values)]))
                        p.mute(mono_sink, bool(base_sink.mute))

                    p.default_set(mono_sink)
                    for si in p.sink_input_list():
                        try:
                            p.sink_input_move(si.index, mono_sink.index)
                        except Exception:
                            pass
                    with self._state_lock:
                        self._is_mono = True
                    print(f"[PEEK:Audio] Áudio Mono ativado sobre {base_name}")
                else:
                    with self._state_lock:
                        target_name = self._mono_base_sink
                    if not target_name:
                        target_name = self._extract_mono_master_from_modules(p)
                    target_sink = next((s for s in sinks if s.name == target_name and s.name != MONO_SINK_NAME), None)
                    if target_sink is None:
                        target_sink = next((s for s in sinks if s.name != MONO_SINK_NAME), None)

                    mono_sink = next((s for s in sinks if s.name == MONO_SINK_NAME), None)
                    if target_sink is not None:
                        if mono_sink is not None:
                            mono_vals = list(mono_sink.volume.values)
                            p.volume_set(target_sink, pulsectl.PulseVolumeInfo(mono_vals[:len(target_sink.volume.values)]))
                            p.mute(target_sink, bool(mono_sink.mute))
                        p.default_set(target_sink)
                        for si in p.sink_input_list():
                            try:
                                p.sink_input_move(si.index, target_sink.index)
                            except Exception:
                                pass

                    mod_idx = self._find_mono_module_index(p)
                    if mod_idx is not None:
                        p.module_unload(mod_idx)
                    with self._state_lock:
                        self._is_mono = False
                    print("[PEEK:Audio] Áudio Estéreo restaurado")
        except Exception as e:
            print(f"[PEEK:Audio] Erro ao alternar modo Mono/Estéreo: {e}")

    @Slot(str)
    def set_default_sink(self, sink_name: str) -> None:
        """Define um sink específico como padrão e move os streams ativos para ele."""
        if not sink_name or sink_name == MONO_SINK_NAME:
            return
        with self._state_lock:
            was_mono = self._is_mono
        if was_mono:
            self.set_mono_mode(False)
        with self._state_lock:
            self._mono_base_sink = sink_name
        try:
            with pulsectl.Pulse("peek-route-writer") as p:
                target = next((s for s in p.sink_list() if s.name == sink_name), None)
                if target is None:
                    return
                p.default_set(target)
                for si in p.sink_input_list():
                    try:
                        p.sink_input_move(si.index, target.index)
                    except Exception as e:
                        print(f"[PEEK:Audio] Erro ao mover stream {si.index}: {e}")
                print(f"[PEEK:Audio] Saída selecionada: {target.description}")
        except Exception as e:
            print(f"[PEEK:Audio] Erro ao selecionar saída '{sink_name}': {e}")
        if was_mono:
            self.set_mono_mode(True)

    @Slot(str)
    def set_default_source(self, source_name: str) -> None:
        """Define uma source específica como padrão e move source outputs ativos."""
        try:
            with pulsectl.Pulse("peek-route-writer") as p:
                target = next((s for s in p.source_list() if s.name == source_name), None)
                if target is None:
                    return
                p.default_set(target)
                for so in p.source_output_list():
                    try:
                        p.source_output_move(so.index, target.index)
                    except Exception as e:
                        print(f"[PEEK:Audio] Erro ao mover entrada {so.index}: {e}")
                print(f"[PEEK:Audio] Microfone selecionado: {target.description}")
        except Exception as e:
            print(f"[PEEK:Audio] Erro ao selecionar entrada '{source_name}': {e}")


class AudioClient(QObject):
    """Proxy thread-safe para o worker de áudio.

    Instanciado na thread principal. Cria uma QThread dedicada
    e move o _AudioWorker para ela. Todos os sinais cruzam
    a barreira de thread automaticamente via Qt::QueuedConnection.
    """

    # Sinais re-expostos do worker (para o Controller conectar à UI)
    master_volume_changed = Signal(int)
    master_mute_changed   = Signal(bool)
    app_volumes_changed   = Signal(list)
    mic_mute_changed      = Signal(bool)  # estado de mute do microfone
    mic_volume_changed    = Signal(int)   # ganho do microfone (0–150)
    sync_completed        = Signal()
    _req_set_polling      = Signal(bool)
    _req_drain_sliders    = Signal()
    _req_toggle_master_mute = Signal()
    _req_toggle_stream_mute = Signal(int)
    _req_toggle_mic_mute  = Signal()
    _req_set_mic_volume   = Signal(int)
    _req_adjust_mic_volume = Signal(int)
    _req_cycle_default_sink = Signal()
    _req_set_default_sink = Signal(str)
    _req_set_default_source = Signal(str)
    _req_set_mono_mode    = Signal(bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)

        self._stopped: bool = False
        self._thread = QThread(self)
        self._thread.setObjectName("AudioThread")

        self._worker = _AudioWorker()
        self._worker.moveToThread(self._thread)

        # Worker signals → proxy signals (cross-thread auto)
        self._worker.master_volume_changed.connect(self.master_volume_changed)
        self._worker.master_mute_changed.connect(self.master_mute_changed)
        self._worker.app_volumes_changed.connect(self.app_volumes_changed)
        self._worker.mic_mute_changed.connect(self.mic_mute_changed)
        self._worker.mic_volume_changed.connect(self.mic_volume_changed)
        self._worker.sync_completed.connect(self.sync_completed)
        self._req_set_polling.connect(
            self._worker.set_polling_active,
            Qt.ConnectionType.QueuedConnection,
        )
        self._req_drain_sliders.connect(
            self._worker.drain_pending_sliders,
            Qt.ConnectionType.QueuedConnection,
        )
        self._req_toggle_master_mute.connect(
            self._worker.toggle_master_mute,
            Qt.ConnectionType.QueuedConnection,
        )
        self._req_toggle_stream_mute.connect(
            self._worker.toggle_stream_mute,
            Qt.ConnectionType.QueuedConnection,
        )
        self._req_toggle_mic_mute.connect(
            self._worker.toggle_mic_mute,
            Qt.ConnectionType.QueuedConnection,
        )
        self._req_set_mic_volume.connect(
            self._worker.set_mic_volume,
            Qt.ConnectionType.QueuedConnection,
        )
        self._req_adjust_mic_volume.connect(
            self._worker.adjust_mic_volume,
            Qt.ConnectionType.QueuedConnection,
        )
        self._req_cycle_default_sink.connect(
            self._worker.cycle_default_sink,
            Qt.ConnectionType.QueuedConnection,
        )
        self._req_set_default_sink.connect(
            self._worker.set_default_sink,
            Qt.ConnectionType.QueuedConnection,
        )
        self._req_set_default_source.connect(
            self._worker.set_default_source,
            Qt.ConnectionType.QueuedConnection,
        )
        self._req_set_mono_mode.connect(
            self._worker.set_mono_mode,
            Qt.ConnectionType.QueuedConnection,
        )

        # Thread lifecycle
        self._thread.started.connect(self._worker.start)
        self._thread.finished.connect(self._worker.deleteLater)

        # Inicia a thread
        self._thread.start()

    def on_overlay_opening(self) -> None:
        """Dispara refresh assíncrono imediato e retoma polling enquanto visível."""
        self._req_set_polling.emit(True)

    def on_overlay_hidden(self) -> None:
        """Pausa o polling periódico na AudioThread quando o overlay está oculto."""
        self._req_set_polling.emit(False)

    def is_polling_active(self) -> bool:
        return self._worker.is_polling_active()

    # ── Slots públicos (chamados pela UI na thread principal) ────────

    @Slot(int)
    def set_master_volume(self, value: int) -> None:
        """Define o volume master (0–100) via AudioThread com coalescência. Thread-safe."""
        self._worker.mark_user_write()
        if self._worker.enqueue_master_volume(value):
            self._req_drain_sliders.emit()

    @Slot()
    def toggle_master_mute(self) -> None:
        """Alterna mute master via AudioThread. Thread-safe."""
        self._worker.mark_user_write()
        self._req_toggle_master_mute.emit()

    @Slot(int, int)
    def set_app_volume(self, index: int, value: int) -> None:
        """Define o volume de um aplicativo pelo index (0-100) via AudioThread. Thread-safe."""
        self._worker.mark_user_write()
        if self._worker.enqueue_app_volume(index, value):
            self._req_drain_sliders.emit()

    @Slot(int)
    def toggle_stream_mute(self, index: int) -> None:
        """Alterna mute de um sink input específico via AudioThread. Thread-safe."""
        self._worker.mark_user_write()
        self._req_toggle_stream_mute.emit(index)

    @Slot()
    def toggle_mic_mute(self) -> None:
        """Alterna mute da source padrão (microfone) via AudioThread. Thread-safe."""
        self._worker.mark_user_write()
        self._req_toggle_mic_mute.emit()

    @Slot(int)
    def set_mic_volume(self, value: int) -> None:
        """Define o ganho da source padrão (microfone) entre 0% e 150% via AudioThread. Thread-safe."""
        self._worker.mark_user_write()
        self._req_set_mic_volume.emit(value)

    @Slot(int)
    def adjust_mic_volume(self, delta: int) -> None:
        """Ajusta o ganho do microfone padrão por delta (ex.: -5 / +5) via AudioThread. Thread-safe."""
        self._worker.mark_user_write()
        self._req_adjust_mic_volume.emit(delta)

    @Slot()
    def cycle_default_sink(self) -> None:
        """Avança para a próxima saída de áudio e move os streams via AudioThread. Thread-safe."""
        self._worker.mark_user_write()
        self._req_cycle_default_sink.emit()

    @Slot(str)
    def set_default_sink(self, sink_name: str) -> None:
        """Seleciona a saída de áudio padrão pelo nome via AudioThread. Thread-safe."""
        self._worker.mark_user_write()
        self._req_set_default_sink.emit(sink_name)

    @Slot(str)
    def set_default_source(self, source_name: str) -> None:
        """Seleciona a entrada de áudio (mic) padrão pelo nome via AudioThread. Thread-safe."""
        self._worker.mark_user_write()
        self._req_set_default_source.emit(source_name)

    def get_sinks(self) -> list[dict[str, Any]]:
        """Retorna os sinks cacheados pelo worker."""
        return self._worker.get_sinks()

    def get_sources(self) -> list[dict[str, Any]]:
        """Retorna as sources (sem monitors) cacheadas pelo worker."""
        return self._worker.get_sources()

    def is_master_muted(self) -> bool:
        return self._worker.is_master_muted()

    def is_mic_muted(self) -> bool:
        return self._worker.is_mic_muted()

    def get_mic_volume(self) -> int:
        return self._worker.get_mic_volume()

    def get_master_balance(self) -> float:
        return self._worker.get_master_balance()

    def is_mono_enabled(self) -> bool:
        return self._worker.is_mono_enabled()

    @Slot(float)
    def set_master_balance(self, balance: float) -> None:
        """Define o balanço L/R master (-1.0 a 1.0) via AudioThread com coalescência. Thread-safe."""
        self._worker.mark_user_write()
        if self._worker.enqueue_master_balance(balance):
            self._req_drain_sliders.emit()

    @Slot(bool)
    def set_mono_mode(self, enabled: bool) -> None:
        """Ativa/desativa o downmix Mono via module-remap-sink na AudioThread. Thread-safe."""
        self._worker.mark_user_write()
        self._req_set_mono_mode.emit(enabled)

    def stop(self) -> None:
        """Para a thread de áudio graciosamente e limpa recursos/peek_mono_sink."""
        if self._stopped:
            return
        self._stopped = True
        if self._thread.isRunning():
            if QThread.currentThread() is not self._thread:
                QMetaObject.invokeMethod(
                    self._worker,
                    "stop",
                    Qt.ConnectionType.BlockingQueuedConnection,
                )
            else:
                self._worker.stop()
            self._thread.quit()
            self._thread.wait(2000)

    def get_stream_name(self, index: int) -> str | None:
        """Expõe a busca do nome do stream a partir do worker."""
        return self._worker.get_stream_name(index)
