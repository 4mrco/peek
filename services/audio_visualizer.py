"""Visualizador de espectro de áudio reativo por player via PipeWire (sob demanda).

Regras de projeto:
- Preferência estrita por stream do player MPRIS ativo (via `pw-cat --target=0` +
  `node.autoconnect=false node.passive=true stream.dont-reconnect=true` +
  `media.class=Stream/Input/Audio/Internal` + `pw-link`).
  O `media.class=Stream/Input/Audio/Internal` evita que o `pipewire-pulse` exponha
  o nó como `source-output` (o que acenderia o ícone de microfone na bandeja do KDE).
- Sem fallback silencioso para monitor do sink do sistema ou microfone: se não houver
  stream PipeWire compatível com o player MPRIS, emite status `"unavailable"` e
  mantém as barras zeradas.
- Zero atividade em idle: quando oculto, desabilitado ou pausado/assentado, não há
  subprocesso `pw-cat`, nó PipeWire, thread de leitura nem timer ativo.
- Zero uso de `pulsectl` (preserva isolamento da QThread de áudio).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from typing import Any

import numpy as np
from PySide6.QtCore import QObject, Qt, QTimer, Signal

SAMPLE_RATE: int = 48_000
CHANNELS: int = 2
FFT_SIZE: int = 2048
NUM_BANDS: int = 20
FRAME_INTERVAL_MS: int = 33  # ~30 FPS
STREAM_RETRY_SEC: float = 2.0
AUDIO_STALE_TIMEOUT_SEC: float = 1.0
SETTLE_EPS: float = 0.005
NOISE_FLOOR_RMS: float = 1e-4

_GENERIC_NAME_TOKENS = frozenset(
    {"org", "mpris", "mediaplayer2", "instance", "app", "player", "media", "playback", "audio"}
)
_INSTANCE_PID_RE = re.compile(r"\.instance(\d+)$")


def extract_mpris_pid_hint(mpris_service: str) -> int | None:
    """Extrai o PID embutido em nomes `org.mpris.MediaPlayer2.*.instance<PID>`."""
    m = _INSTANCE_PID_RE.search(mpris_service or "")
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    return None


def _tokenize_identity(text: str) -> set[str]:
    parts = re.split(r"[^a-z0-9]+", (text or "").lower())
    return {p for p in parts if len(p) >= 3 and p not in _GENERIC_NAME_TOKENS and not p.isdigit()}


def parse_pw_dump_streams(raw_json: str) -> list[dict[str, Any]]:
    """Extrai nós `Stream/Output/Audio` e suas portas de saída a partir do `pw-dump`."""
    try:
        objs = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(objs, list):
        return []

    streams: dict[int, dict[str, Any]] = {}
    ports_by_node: dict[int, list[str]] = {}

    for obj in objs:
        if not isinstance(obj, dict):
            continue
        otype = obj.get("type", "")
        info = obj.get("info")
        if not isinstance(info, dict):
            continue
        props = info.get("props")
        if not isinstance(props, dict):
            continue

        if otype == "PipeWire:Interface:Node" and props.get("media.class") == "Stream/Output/Audio":
            nid = obj.get("id")
            if not isinstance(nid, int):
                continue
            pid_raw = props.get("application.process.id")
            try:
                pid = int(pid_raw) if pid_raw is not None else None
            except (TypeError, ValueError):
                pid = None
            streams[nid] = {
                "id": nid,
                "name": str(props.get("node.name") or ""),
                "app": str(props.get("application.name") or ""),
                "binary": str(props.get("application.process.binary") or ""),
                "pid": pid,
                "serial": props.get("object.serial"),
                "output_ports": [],
            }
        elif otype == "PipeWire:Interface:Port" and props.get("port.direction") == "out":
            nid = props.get("node.id")
            pname = props.get("port.name")
            if isinstance(nid, int) and isinstance(pname, str) and pname:
                ports_by_node.setdefault(nid, []).append(pname)

    for nid, stream in streams.items():
        node_name = stream["name"]
        pnames = sorted(ports_by_node.get(nid, []))
        stream["output_ports"] = [f"{node_name}:{p}" for p in pnames] if node_name else []

    return list(streams.values())


def match_pipewire_stream(
    mpris_service: str,
    mpris_player_name: str,
    mpris_pid: int | None,
    streams: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Casa o player MPRIS ativo com um stream `Stream/Output/Audio` específico.

    Nunca faz fallback para monitor do sistema ou para um stream aleatório.
    """
    if not streams:
        return None

    pid_hint = mpris_pid or extract_mpris_pid_hint(mpris_service)
    if pid_hint is not None:
        for stream in streams:
            if stream.get("pid") == pid_hint:
                return stream

    mpris_tokens = _tokenize_identity(mpris_player_name) | _tokenize_identity(
        (mpris_service or "").removeprefix("org.mpris.MediaPlayer2.")
    )
    if not mpris_tokens:
        return None

    best_stream: dict[str, Any] | None = None
    best_score = 0
    for stream in streams:
        stream_tokens = (
            _tokenize_identity(str(stream.get("app") or ""))
            | _tokenize_identity(str(stream.get("binary") or ""))
            | _tokenize_identity(str(stream.get("name") or ""))
        )
        if not stream_tokens:
            continue
        exact_overlap = len(mpris_tokens & stream_tokens)
        partial_score = 0
        if exact_overlap == 0:
            for mt in mpris_tokens:
                for st in stream_tokens:
                    if mt in st or st in mt:
                        partial_score += 1
                        break
        score = exact_overlap * 3 + partial_score
        if score > best_score:
            best_score = score
            best_stream = stream

    return best_stream if best_score > 0 else None


def compute_raw_bands(
    samples: np.ndarray,
    sample_rate: int = SAMPLE_RATE,
    num_bands: int = NUM_BANDS,
    min_hz: float = 60.0,
    max_hz: float = 14_000.0,
) -> list[float]:
    """Calcula magnitudes cruas ponderadas por banda logarítmica a partir de PCM float32 mono."""
    if samples.size < 64 or num_bands <= 0:
        return [0.0] * max(0, num_bands)

    rms = float(np.sqrt(np.mean(samples * samples)))
    if rms < NOISE_FLOOR_RMS:
        return [0.0] * num_bands

    n = int(samples.size)
    window = np.hanning(n).astype(np.float32)
    spec = np.abs(np.fft.rfft(samples * window)) / (n * 0.5)
    freqs = np.fft.rfftfreq(n, d=1.0 / sample_rate)

    edges = np.geomspace(min_hz, min(max_hz, sample_rate * 0.48), num_bands + 1)
    raw_bands: list[float] = []
    for i in range(num_bands):
        lo, hi = edges[i], edges[i + 1]
        mask = (freqs >= lo) & (freqs < hi)
        if np.any(mask):
            seg = spec[mask]
            mag = float(0.65 * np.max(seg) + 0.35 * np.sqrt(np.mean(seg * seg)))
        else:
            idx = int(np.argmin(np.abs(freqs - lo)))
            mag = float(spec[idx])
        # Inclinação perceptiva suave para compensar roll-off natural em agudos
        tilt = 1.0 + (i / max(1, num_bands - 1)) * 2.2
        raw_bands.append(mag * tilt)
    return raw_bands


def normalize_bands_agc(
    raw_bands: list[float],
    agc_peak: float,
) -> tuple[list[float], float]:
    """Normaliza bandas via AGC suave (autosens) para responder bem em qualquer volume."""
    frame_peak = max(raw_bands, default=0.0)
    if frame_peak <= 1e-6:
        new_peak = max(1e-4, agc_peak * 0.96)
        return [0.0] * len(raw_bands), new_peak

    if agc_peak <= 1e-6:
        new_peak = frame_peak
    elif frame_peak >= agc_peak:
        new_peak = agc_peak * 0.65 + frame_peak * 0.35
    else:
        new_peak = max(1e-4, agc_peak * 0.985 + frame_peak * 0.015)

    scale = max(new_peak * 1.05, 1e-5)
    norm = [min(1.0, max(0.0, (v / scale) ** 0.72)) for v in raw_bands]
    return norm, new_peak


def compute_spectrum_bands(
    samples: np.ndarray,
    sample_rate: int = SAMPLE_RATE,
    num_bands: int = NUM_BANDS,
    min_hz: float = 60.0,
    max_hz: float = 14_000.0,
) -> list[float]:
    """Calcula bandas logarítmicas normalizadas [0.0, 1.0] a partir de PCM float32 mono."""
    raw = compute_raw_bands(samples, sample_rate, num_bands, min_hz, max_hz)
    peak = max(raw, default=0.0)
    if peak <= 1e-6:
        return [0.0] * max(0, num_bands)
    norm, _ = normalize_bands_agc(raw, peak)
    return norm


def apply_envelope(
    current: list[float],
    target: list[float],
    attack: float = 0.55,
    decay: float = 0.22,
) -> list[float]:
    """Envelope com ataque rápido e decaimento gradual."""
    out: list[float] = []
    for c, t in zip(current, target):
        if t >= c:
            v = c + (t - c) * attack
        else:
            v = c + (t - c) * decay
        out.append(0.0 if v < SETTLE_EPS else min(1.0, v))
    return out


class AudioVisualizer(QObject):
    """Captura sob demanda do stream PipeWire do player MPRIS ativo e análise FFT."""

    bands_updated = Signal(list)
    status_changed = Signal(str)  # "inactive" | "active" | "unavailable"
    _capture_setup_finished = Signal(int, str)

    def __init__(self, parent: QObject | None = None, num_bands: int = NUM_BANDS) -> None:
        super().__init__(parent)
        self._num_bands = num_bands
        self._enabled: bool = False
        self._overlay_visible: bool = False
        self._mpris_service: str = ""
        self._mpris_player_name: str = ""
        self._is_playing: bool = False
        self._status: str = "inactive"
        self._levels: list[float] = [0.0] * num_bands

        self._node_name: str = f"peek-vis-{os.getpid()}"
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._buf_lock = threading.Lock()
        self._capture_lock = threading.Lock()
        self._capture_gen: int = 0
        self._setup_in_progress: bool = False
        self._setup_thread: threading.Thread | None = None
        self._active_cancel_event: threading.Event | None = None
        self._ring = np.zeros(FFT_SIZE, dtype=np.float32)
        self._has_fresh_audio: bool = False
        self._last_audio_mono: float = 0.0
        self._last_capture_attempt: float = 0.0
        self._matched_node_id: int | None = None
        self._agc_peak: float = 0.0

        self._frame_timer = QTimer(self)
        self._frame_timer.setInterval(FRAME_INTERVAL_MS)
        self._frame_timer.timeout.connect(self._on_frame_tick)

        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.setInterval(int(STREAM_RETRY_SEC * 1000))
        self._retry_timer.timeout.connect(self._on_retry_tick)

        self._capture_setup_finished.connect(
            self._on_capture_setup_finished, Qt.ConnectionType.QueuedConnection
        )

    @property
    def is_capturing(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[bytes] | None) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=0.4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=0.3)
        except OSError:
            pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass

    @property
    def status(self) -> str:
        return self._status

    def _set_status(self, new_status: str) -> None:
        if new_status != self._status:
            self._status = new_status
            self.status_changed.emit(new_status)

    def set_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self._enabled:
            return
        self._enabled = enabled
        self._reconcile_state()

    def set_overlay_visible(self, visible: bool) -> None:
        visible = bool(visible)
        if visible == self._overlay_visible:
            return
        self._overlay_visible = visible
        self._reconcile_state()

    def set_mpris_state(self, service: str, player_name: str, is_playing: bool) -> None:
        player_changed = (
            service != self._mpris_service or player_name != self._mpris_player_name
        )
        self._mpris_service = service or ""
        self._mpris_player_name = player_name or ""
        self._is_playing = bool(is_playing)
        if player_changed:
            self._last_capture_attempt = 0.0
            self._retry_timer.stop()
            if self.is_capturing or self._setup_in_progress:
                self._stop_capture()
        self._reconcile_state()

    def _reconcile_state(self) -> None:
        # Estritamente dormente quando desabilitado ou overlay oculto.
        if not self._enabled or not self._overlay_visible:
            self._frame_timer.stop()
            self._retry_timer.stop()
            self._stop_capture()
            self._last_capture_attempt = 0.0
            if any(v > 0.0 for v in self._levels):
                self._levels = [0.0] * self._num_bands
                self.bands_updated.emit(list(self._levels))
            self._set_status("inactive")
            return

        if not self._is_playing or not (self._mpris_service or self._mpris_player_name):
            self._retry_timer.stop()
            self._stop_capture()
            self._set_status("inactive")
            if any(v > 0.0 for v in self._levels) and not self._frame_timer.isActive():
                self._frame_timer.start()
            return

        # Visível, habilitado e tocando: garante captura assíncrona sem bloquear a UI.
        if self.is_capturing:
            self._retry_timer.stop()
            if not self._frame_timer.isActive():
                self._frame_timer.start()
            return

        if not self._setup_in_progress:
            now = time.monotonic()
            if now - self._last_capture_attempt >= STREAM_RETRY_SEC:
                self._start_capture_for_active_player()
            elif not self._retry_timer.isActive():
                remaining_ms = max(
                    50, int((STREAM_RETRY_SEC - (now - self._last_capture_attempt)) * 1000)
                )
                self._retry_timer.start(remaining_ms)

        if any(v > 0.0 for v in self._levels) and not self._frame_timer.isActive():
            self._frame_timer.start()

    def _query_pipewire_streams(self) -> list[dict[str, Any]]:
        try:
            res = subprocess.run(
                ["pw-dump"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if res.returncode != 0:
                return []
            return parse_pw_dump_streams(res.stdout)
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return []

    def _resolve_mpris_pid(self, mpris_service: str | None = None) -> int | None:
        service = self._mpris_service if mpris_service is None else mpris_service
        pid_hint = extract_mpris_pid_hint(service)
        if pid_hint is not None:
            return pid_hint
        if not service:
            return None
        try:
            res = subprocess.run(
                [
                    "busctl",
                    "--user",
                    "call",
                    "org.freedesktop.DBus",
                    "/org/freedesktop/DBus",
                    "org.freedesktop.DBus",
                    "GetConnectionUnixProcessID",
                    "s",
                    service,
                ],
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            if res.returncode == 0:
                parts = res.stdout.strip().split()
                if len(parts) == 2 and parts[1].isdigit():
                    return int(parts[1])
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            pass
        return None

    def _start_capture_for_active_player(self) -> None:
        self._last_capture_attempt = time.monotonic()
        self._retry_timer.stop()
        service = self._mpris_service
        player_name = self._mpris_player_name
        with self._capture_lock:
            self._capture_gen += 1
            gen = self._capture_gen
            if self._active_cancel_event is not None:
                self._active_cancel_event.set()
            cancel_event = threading.Event()
            self._active_cancel_event = cancel_event
            self._setup_in_progress = True
            worker = threading.Thread(
                target=self._capture_worker,
                args=(gen, service, player_name, cancel_event),
                daemon=True,
                name="peek-vis-setup",
            )
            self._setup_thread = worker
        worker.start()

    def _capture_worker(
        self,
        gen: int,
        service: str,
        player_name: str,
        cancel_event: threading.Event,
    ) -> None:
        if cancel_event.is_set():
            return
        streams = self._query_pipewire_streams()
        if cancel_event.is_set():
            return
        mpris_pid = self._resolve_mpris_pid(service)
        if cancel_event.is_set():
            return
        matched = match_pipewire_stream(service, player_name, mpris_pid, streams)
        if matched is None:
            if not cancel_event.is_set():
                self._capture_setup_finished.emit(gen, "unavailable")
            return

        out_ports = list(matched.get("output_ports") or [])
        node_name = str(matched.get("name") or "")
        if not out_ports and node_name:
            out_ports = [f"{node_name}:output_FL", f"{node_name}:output_FR"]
        if not out_ports:
            if not cancel_event.is_set():
                self._capture_setup_finished.emit(gen, "unavailable")
            return

        if cancel_event.is_set():
            return

        props = (
            f"{{ node.name={self._node_name} node.autoconnect=false "
            "node.passive=true stream.dont-reconnect=true "
            "media.class=Stream/Input/Audio/Internal }"
        )
        cmd = [
            "pw-cat",
            "--record",
            "--raw",
            "--format=f32",
            f"--rate={SAMPLE_RATE}",
            f"--channels={CHANNELS}",
            "--target=0",
            "--latency=25ms",
            "-P",
            props,
            "-",
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except (FileNotFoundError, OSError):
            if not cancel_event.is_set():
                self._capture_setup_finished.emit(gen, "unavailable")
            return

        with self._capture_lock:
            if cancel_event.is_set() or gen != self._capture_gen:
                self._terminate_proc(proc)
                return
            self._proc = proc
            self._matched_node_id = matched.get("id")

        if not self._link_capture_ports(out_ports, proc=proc, cancel_event=cancel_event) or cancel_event.is_set():
            with self._capture_lock:
                if self._proc is proc:
                    self._proc = None
                    self._matched_node_id = None
            self._terminate_proc(proc)
            if not cancel_event.is_set():
                self._capture_setup_finished.emit(gen, "unavailable")
            return

        with self._capture_lock:
            if cancel_event.is_set() or gen != self._capture_gen:
                if self._proc is proc:
                    self._proc = None
                    self._matched_node_id = None
                self._terminate_proc(proc)
                return
            with self._buf_lock:
                self._has_fresh_audio = False
                self._last_audio_mono = time.monotonic()
            self._stop_event.clear()
            reader = threading.Thread(
                target=self._reader_loop,
                args=(proc, cancel_event),
                daemon=True,
                name="peek-vis-reader",
            )
            self._reader_thread = reader
        reader.start()
        if not cancel_event.is_set():
            self._capture_setup_finished.emit(gen, "active")

    def _on_capture_setup_finished(self, gen: int, result_status: str) -> None:
        with self._capture_lock:
            if gen == self._capture_gen:
                self._setup_in_progress = False
        if (
            gen != self._capture_gen
            or not self._enabled
            or not self._overlay_visible
            or not self._is_playing
        ):
            if self.is_capturing:
                self._stop_capture()
            return
        if result_status == "active" and self.is_capturing:
            self._retry_timer.stop()
            self._set_status("active")
            if not self._frame_timer.isActive():
                self._frame_timer.start()
        else:
            self._set_status("unavailable")
            if all(v == 0.0 for v in self._levels):
                self._frame_timer.stop()
            self._retry_timer.start(int(STREAM_RETRY_SEC * 1000))

    def _on_retry_tick(self) -> None:
        if (
            self._enabled
            and self._overlay_visible
            and self._is_playing
            and not self.is_capturing
            and not self._setup_in_progress
        ):
            self._start_capture_for_active_player()

    def _link_capture_ports(
        self,
        source_ports: list[str],
        proc: subprocess.Popen[bytes] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        """Aguarda portas `peek-vis:input_*` e conecta explicitamente ao stream do player."""
        target_proc = proc if proc is not None else self._proc
        in_ports: list[str] = []
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return False
            if target_proc is None or target_proc.poll() is not None:
                return False
            try:
                res = subprocess.run(
                    ["pw-link", "-i"],
                    capture_output=True,
                    text=True,
                    timeout=0.5,
                    check=False,
                )
                if res.returncode == 0:
                    prefix = f"{self._node_name}:"
                    in_ports = sorted(
                        line.strip()
                        for line in res.stdout.splitlines()
                        if line.strip().startswith(prefix)
                    )
                    if in_ports:
                        break
            except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
                return False
            if cancel_event is not None:
                if cancel_event.wait(0.03):
                    return False
            else:
                time.sleep(0.03)

        if not in_ports or (cancel_event is not None and cancel_event.is_set()):
            return False

        linked = 0
        # Pareia por canal (FL->FL, FR->FR) ou fallback posicional para mono.
        for inp in in_ports:
            if cancel_event is not None and cancel_event.is_set():
                return False
            suffix = inp.split(":", 1)[1].replace("input_", "")
            src = next(
                (p for p in source_ports if p.endswith(f"_{suffix}")),
                source_ports[min(linked, len(source_ports) - 1)],
            )
            try:
                res = subprocess.run(
                    ["pw-link", src, inp],
                    capture_output=True,
                    text=True,
                    timeout=0.5,
                    check=False,
                )
                if res.returncode == 0:
                    linked += 1
            except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
                continue
        return linked > 0

    def _reader_loop(
        self,
        proc: subprocess.Popen[bytes],
        cancel_event: threading.Event | None = None,
    ) -> None:
        chunk_frames = 512
        chunk_bytes = chunk_frames * CHANNELS * 4
        stdout = proc.stdout
        if stdout is None:
            return
        while not self._stop_event.is_set() and (cancel_event is None or not cancel_event.is_set()):
            data = stdout.read(chunk_bytes)
            if not data:
                break
            valid_len = len(data) - (len(data) % (CHANNELS * 4))
            if valid_len <= 0:
                continue
            arr = np.frombuffer(data[:valid_len], dtype=np.float32)
            mono = arr.reshape(-1, CHANNELS).mean(axis=1)
            n = mono.size
            with self._buf_lock:
                if n >= FFT_SIZE:
                    self._ring[:] = mono[-FFT_SIZE:]
                else:
                    self._ring[:-n] = self._ring[n:]
                    self._ring[-n:] = mono
                self._has_fresh_audio = True
                self._last_audio_mono = time.monotonic()

    def _stop_capture(self) -> None:
        with self._capture_lock:
            self._capture_gen += 1
            self._setup_in_progress = False
            if self._active_cancel_event is not None:
                self._active_cancel_event.set()
                self._active_cancel_event = None
            self._stop_event.set()
            proc = self._proc
            self._proc = None
            self._matched_node_id = None
            t = self._reader_thread
            self._reader_thread = None

        self._terminate_proc(proc)
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=0.3)
        with self._buf_lock:
            self._ring.fill(0.0)
            self._has_fresh_audio = False
            self._last_audio_mono = 0.0
        self._agc_peak = 0.0

    def _on_frame_tick(self) -> None:
        if not self._enabled or not self._overlay_visible:
            self._reconcile_state()
            return

        target = [0.0] * self._num_bands
        stale_capture = False
        if self.is_capturing:
            with self._buf_lock:
                samples = self._ring.copy()
                fresh = self._has_fresh_audio
                self._has_fresh_audio = False
                last_audio = self._last_audio_mono
            if fresh:
                raw = compute_raw_bands(samples, SAMPLE_RATE, self._num_bands)
                target, self._agc_peak = normalize_bands_agc(raw, self._agc_peak)
            elif last_audio > 0.0 and (time.monotonic() - last_audio) > AUDIO_STALE_TIMEOUT_SEC:
                stale_capture = True

        if stale_capture:
            self._stop_capture()
            if self._enabled and self._overlay_visible and self._is_playing and not self._retry_timer.isActive():
                self._retry_timer.start(int(STREAM_RETRY_SEC * 1000))

        next_levels = apply_envelope(self._levels, target)
        changed = any(abs(a - b) > 1e-4 for a, b in zip(next_levels, self._levels))
        self._levels = next_levels
        if changed:
            self.bands_updated.emit(list(self._levels))

        # Para o timer automaticamente quando pausado/indisponível e já assentado em zero.
        if (
            not self._is_playing
            or self._status == "unavailable"
            or (not self.is_capturing and not self._setup_in_progress)
        ) and all(v == 0.0 for v in self._levels):
            self._frame_timer.stop()

    def stop(self) -> None:
        """Encerramento limpo (chamado em aboutToQuit)."""
        self._enabled = False
        self._overlay_visible = False
        self._frame_timer.stop()
        self._retry_timer.stop()
        self._stop_capture()
        self._set_status("inactive")
