"""Regression tests for demand-driven idle resource optimizations (Tracks A-D)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QByteArray, QBuffer, QEventLoop, QIODevice, QTimer
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from services.art_downloader import (
    ArtDownloader,
    decode_pixmap_from_bytes,
    detect_image_format,
    load_local_pixmap,
)
from ui.components.media_player import MarqueeLabel, MediaPlayerWidget

_APP = QApplication.instance() or QApplication([])


def _make_encoded_image(fmt: str, w: int = 32, h: int = 32) -> bytes:
    img = QImage(w, h, QImage.Format.Format_RGB32)
    img.fill(QColor("#cba6f7"))
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    ok = img.save(buf, fmt)
    assert ok, f"Failed to encode {fmt}"
    return bytes(ba)


def _wait_ms(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


class TestTrackAArtFormatDetection(unittest.TestCase):
    def test_detect_image_format_signatures(self) -> None:
        self.assertEqual(detect_image_format(b"\x89PNG\r\n\x1a\n\x00\x00"), "PNG")
        self.assertEqual(detect_image_format(b"\xff\xd8\xff\xe0\x00\x10JFIF"), "JPEG")
        self.assertEqual(detect_image_format(b"RIFF\x12\x00\x00\x00WEBPextra"), "WEBP")
        self.assertEqual(detect_image_format(b"GIF87a\x01\x00"), "GIF")
        self.assertEqual(detect_image_format(b"GIF89a\x01\x00"), "GIF")

        # Invalid RIFF (WAV/AVI, not WEBP)
        self.assertIsNone(detect_image_format(b"RIFF\x12\x00\x00\x00WAVEfmt "))
        # Truncated / empty / unknown
        self.assertIsNone(detect_image_format(b""))
        self.assertIsNone(detect_image_format(b"\x89PNG"))
        self.assertIsNone(detect_image_format(b"\xff\xd8"))
        self.assertIsNone(detect_image_format(b"RIFF\x00\x00\x00\x00WEB"))
        self.assertIsNone(detect_image_format(b"BM\x00\x00\x00\x00"))
        self.assertIsNone(detect_image_format(QByteArray(b"unknown-bytes")))

    def test_decode_valid_empty_corrupt_and_extensionless_local(self) -> None:
        for fmt in ("PNG", "JPEG", "WEBP"):
            raw = _make_encoded_image(fmt)
            pm = decode_pixmap_from_bytes(raw)
            self.assertFalse(pm.isNull(), msg=f"Null pixmap for {fmt}")
            self.assertEqual((pm.width(), pm.height()), (32, 32))

        self.assertTrue(decode_pixmap_from_bytes(b"").isNull())
        self.assertTrue(decode_pixmap_from_bytes(QByteArray()).isNull())
        # Corrupt JPEG header should safely fall back without raising
        self.assertTrue(decode_pixmap_from_bytes(b"\xff\xd8\xffcorrupted-payload").isNull())

        # Extensionless local file (e.g. Chromium/Brave temp art) & wrong extension
        with tempfile.TemporaryDirectory() as tmp:
            no_ext = Path(tmp) / "brave_art_cache"
            no_ext.write_bytes(_make_encoded_image("JPEG"))
            pm_local = load_local_pixmap(no_ext)
            self.assertFalse(pm_local.isNull())
            self.assertEqual((pm_local.width(), pm_local.height()), (32, 32))

            wrong_ext = Path(tmp) / "actually_png.jpg"
            wrong_ext.write_bytes(_make_encoded_image("PNG"))
            pm_wrong = load_local_pixmap(wrong_ext)
            self.assertFalse(pm_wrong.isNull())

            self.assertTrue(load_local_pixmap(Path(tmp) / "missing").isNull())

    def test_fresh_process_avoids_imageformat_plugin_storm(self) -> None:
        png_hex = _make_encoded_image("PNG", 40, 40).hex()
        webp_hex = _make_encoded_image("WEBP", 40, 40).hex()
        code = f"""
import os
from PySide6.QtWidgets import QApplication
from services.art_downloader import decode_pixmap_from_bytes
app = QApplication([])
pm1 = decode_pixmap_from_bytes(bytes.fromhex("{png_hex}"))
assert not pm1.isNull()
maps1 = open(f"/proc/{{os.getpid()}}/maps").read()
imgs1 = {{l.split()[-1] for l in maps1.splitlines() if "/imageformats/" in l}}
assert len(imgs1) == 0, f"Expected 0 plugins for PNG, got {{imgs1}}"
pm2 = decode_pixmap_from_bytes(bytes.fromhex("{webp_hex}"))
assert not pm2.isNull()
maps2 = open(f"/proc/{{os.getpid()}}/maps").read()
imgs2 = {{l.split()[-1] for l in maps2.splitlines() if "/imageformats/" in l}}
assert len(imgs2) <= 1, f"Expected <=1 plugin for WebP, got {{imgs2}}"
assert not any("libQt6Pdf" in l or "libQt6PrintSupport" in l for l in maps2.splitlines())
"""
        res = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "QT_QPA_PLATFORM": "offscreen", "HOME": str(Path.home())},
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)


class TestTrackBVisibilityAwareMediaTimers(unittest.TestCase):
    def test_marquee_dormant_when_hidden_or_short(self) -> None:
        lbl = MarqueeLabel("A very long track title that definitely overflows 120px width")
        lbl.setFixedSize(120, 20)
        # Never active on construction
        self.assertFalse(lbl._timer.isActive())
        self.assertFalse(lbl._pause_timer.isActive())

        # setText while hidden must not arm timers
        lbl.setText("Another very long track title that overflows 120px width")
        self.assertFalse(lbl._timer.isActive())
        self.assertFalse(lbl._pause_timer.isActive())

        # Show and activate -> pause timer arms for long text
        lbl.show()
        _APP.processEvents()
        lbl.set_active(True)
        self.assertTrue(lbl._pause_timer.isActive())
        self.assertFalse(lbl._timer.isActive())

        # Deactivate -> both timers stop immediately
        lbl.set_active(False)
        self.assertFalse(lbl._timer.isActive())
        self.assertFalse(lbl._pause_timer.isActive())

        # Short title while active -> no timers armed
        lbl.set_active(True)
        lbl.setText("Short")
        self.assertFalse(lbl._timer.isActive())
        self.assertFalse(lbl._pause_timer.isActive())
        lbl.deleteLater()

    def test_media_player_position_timer_pause_and_elapsed_catchup(self) -> None:
        mp = MediaPlayerWidget()
        mp.show()
        _APP.processEvents()

        mp.set_overlay_visible(True)
        mp.update_duration(300_000_000)
        mp.update_track("A Very Long Title That Overflows The 192px Details Column Easily", "Artist")
        mp.update_position(20_000_000)
        mp.update_playback_state(True)

        self.assertTrue(mp._local_pos_timer.isActive())
        self.assertTrue(mp._title_label._pause_timer.isActive())

        # Hide overlay -> both timers stop, anchor preserved
        mp.set_overlay_visible(False)
        self.assertFalse(mp._local_pos_timer.isActive())
        self.assertFalse(mp._title_label._timer.isActive())
        self.assertFalse(mp._title_label._pause_timer.isActive())

        # Simulate 3.2s elapsed while hidden and playing
        mp._pos_anchor_mono = time.monotonic() - 3.2
        mp.set_overlay_visible(True)
        self.assertTrue(mp._local_pos_timer.isActive())
        self.assertGreaterEqual(mp._current_pos_s, 23)
        self.assertLessEqual(mp._current_pos_s, 24)

        # Pause while hidden -> reopening must NOT advance position
        mp.set_overlay_visible(False)
        mp.update_playback_state(False)
        pos_before = mp._current_pos_s
        mp.set_overlay_visible(True)
        self.assertFalse(mp._local_pos_timer.isActive())
        self.assertEqual(mp._current_pos_s, pos_before)

        mp.deleteLater()


class _FakePulse:
    """Thread-safe fake pulsectl.Pulse for Track C unit tests."""

    state = {
        "master_vol": 0.40,
        "master_mute": False,
        "mic_mute": False,
        "mic_vol": 0.80,
        "default_sink": "sink_a",
        "default_source": "src_a",
        "apps": [{"index": 1, "name": "Brave", "vol": 0.50, "mute": False}],
        "fail_once": False,
    }

    def __init__(self, name: str = "fake") -> None:
        self.name = name

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def close(self) -> None:
        pass

    def server_info(self):
        import pulsectl
        if self.state["fail_once"]:
            self.state["fail_once"] = False
            raise pulsectl.PulseError("Simulated disconnect")
        return SimpleNamespace(
            default_sink_name=self.state["default_sink"],
            default_source_name=self.state["default_source"],
        )

    def sink_list(self):
        return [
            SimpleNamespace(
                index=0,
                name="sink_a",
                description="Speaker A",
                mute=int(self.state["master_mute"]),
                volume=SimpleNamespace(values=[self.state["master_vol"], self.state["master_vol"]]),
            )
        ]

    def sink_input_list(self):
        return [
            SimpleNamespace(
                index=a["index"],
                name=a["name"],
                mute=int(a["mute"]),
                volume=SimpleNamespace(values=[a["vol"], a["vol"]]),
                proplist={"application.name": a["name"]},
            )
            for a in self.state["apps"]
        ]

    def source_list(self):
        return [
            SimpleNamespace(
                index=0,
                name="src_a",
                description="Mic A",
                mute=int(self.state["mic_mute"]),
                monitor_of_sink_name=None,
                volume=SimpleNamespace(values=[self.state["mic_vol"], self.state["mic_vol"]]),
            )
        ]


class TestTrackCAudioDemandDrivenSync(unittest.TestCase):
    def test_audio_pauses_when_hidden_and_syncs_immediately_on_open(self) -> None:
        from services.audio_client import AudioClient

        _FakePulse.state.update({
            "master_vol": 0.40,
            "master_mute": False,
            "mic_mute": False,
            "mic_vol": 0.80,
            "apps": [{"index": 1, "name": "Brave", "vol": 0.50, "mute": False}],
            "fail_once": False,
        })

        with patch("services.audio_client.pulsectl.Pulse", _FakePulse):
            client = AudioClient()
            vols: list[int] = []
            mutes: list[bool] = []
            mic_vols: list[int] = []
            apps_seen: list[list] = []
            syncs: list[float] = []
            client.master_volume_changed.connect(vols.append)
            client.master_mute_changed.connect(mutes.append)
            client.mic_volume_changed.connect(mic_vols.append)
            client.app_volumes_changed.connect(apps_seen.append)
            client.sync_completed.connect(lambda: syncs.append(time.monotonic()))

            # Wait for initial start() poll
            _wait_ms(120)
            self.assertEqual(vols[-1], 40)
            self.assertEqual(mic_vols[-1], 80)
            self.assertTrue(client.is_polling_active())

            # Hide -> polling stops
            client.on_overlay_hidden()
            _wait_ms(80)
            self.assertFalse(client.is_polling_active())
            sync_count_hidden = len(syncs)

            # Mutate external state while hidden -> should NOT poll while hidden
            _FakePulse.state["master_vol"] = 0.77
            _FakePulse.state["mic_mute"] = True
            _FakePulse.state["mic_vol"] = 0.65
            _FakePulse.state["apps"].append({"index": 2, "name": "Spotify", "vol": 0.65, "mute": False})
            _wait_ms(600)
            self.assertEqual(len(syncs), sync_count_hidden)
            self.assertEqual(vols[-1], 40)
            self.assertEqual(mic_vols[-1], 80)

            # Reopen -> immediate async refresh (< 120ms, far below 500ms)
            t0 = time.monotonic()
            client.on_overlay_opening()
            _wait_ms(120)
            self.assertGreater(len(syncs), sync_count_hidden)
            self.assertLess(syncs[-1] - t0, 0.25)
            self.assertEqual(vols[-1], 77)
            self.assertEqual(mic_vols[-1], 65)
            self.assertTrue(client.is_mic_muted())
            self.assertEqual(len(apps_seen[-1]), 2)

            # Simulate PulseError -> reconnects cleanly on next opening
            _FakePulse.state["fail_once"] = True
            _FakePulse.state["master_vol"] = 0.55
            client.on_overlay_hidden()
            _wait_ms(60)
            client.on_overlay_opening()
            _wait_ms(150)
            # First poll saw PulseError and cleared _pulse; second poll or next tick reconnects
            _wait_ms(550)
            self.assertEqual(vols[-1], 55)

            client.stop()

    def test_write_sequence_prevents_stale_poll_overwrite(self) -> None:
        from services.audio_client import _AudioWorker

        _FakePulse.state["master_vol"] = 0.25
        with patch("services.audio_client.pulsectl.Pulse", _FakePulse):
            worker = _AudioWorker()
            worker._pulse = _FakePulse("w")
            emitted: list[int] = []
            worker.master_volume_changed.connect(emitted.append)

            seq_before = worker._get_write_seq()
            worker.mark_user_write()  # simulate user write while poll in-flight
            worker._poll_master(seq_before=seq_before)
            self.assertEqual(emitted, [])


class TestTrackDMprisVisibilityLifecycle(unittest.TestCase):
    def test_mpris_dormant_when_hidden_and_syncs_on_open(self) -> None:
        from services.mpris_client import MprisClient

        with patch.object(MprisClient, "_discover_player", return_value=None):
            client = MprisClient()

        client._player_service = "org.mpris.MediaPlayer2.brave"
        client._player_iface = MagicMock()
        client._player_iface.isValid.return_value = True

        # Hide -> rediscover timer stops, signals while hidden set dirty flag with 0 busctl calls
        client.on_overlay_hidden()
        self.assertFalse(client._rediscover_timer.isActive())

        art_urls: list[str] = []
        client.art_url_changed.connect(art_urls.append)

        with (
            patch.object(client, "_refresh_state") as mock_refresh,
            patch.object(client, "_poll_position") as mock_pos,
            patch.object(client, "_discover_player") as mock_disc,
        ):
            client._on_properties_changed()
            client._on_seeked(55_000_000)
            self.assertTrue(client._dirty_while_hidden)
            mock_refresh.assert_not_called()
            mock_pos.assert_not_called()
            self.assertEqual(art_urls, [])

            # Opening triggers immediate discovery + state + position sync & restarts timer
            client.on_overlay_opening()
            self.assertFalse(client._dirty_while_hidden)
            mock_disc.assert_called_once()
            mock_refresh.assert_called_once()
            mock_pos.assert_called_once()
            self.assertTrue(client._rediscover_timer.isActive())

        # _clear_player while hidden must NOT restart rediscover timer
        client.on_overlay_hidden()
        client._clear_player()
        self.assertFalse(client._rediscover_timer.isActive())
        client.deleteLater()


if __name__ == "__main__":
    unittest.main()
