#!/usr/bin/env python3
# ==============================================================================
# Serveur Web, Relais Audio & HLS PiP à la demande — Babyphone iPhone
# ==============================================================================
# Exposé sur 0.0.0.0:8098 uniquement via HA Ingress / réseau Docker interne :
#   - GET /                        : Interface Web sombre mode nuit (iPhone/Safari)
#   - GET /audio/<src>.mp3         : Flux audio continu (hugo | gael | mix)
#   - GET /hls/<cam>/index.m3u8    : Playlist HLS Apple (H.264 copy + AAC 64k)
#   - GET /hls/<cam>/seg_XXXXX.ts  : Segments MPEG-TS éphémères (/tmp/hls)
#   - GET /api/health              : Sonde de santé Docker / Supervisor
#   - GET /api/status              : État JSON (auditeurs, HLS actifs, dBFS)
#
# Sobriété CPU :
#   - Aucun processus ffmpeg ne tourne au repos.
#   - Chaque flux audio ou HLS est mutualisé entre tous les clients connectés et
#     s'arrête proprement après `idle_timeout_s` secondes sans activité.
# ==============================================================================

from __future__ import annotations

import errno
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
import queue
import re
import shutil
import signal
import subprocess
import struct
import threading
import time
from typing import Any

OPTIONS_PATH = "/data/options.json"
LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = 8098
HLS_ROOT = "/tmp/hls"

AUDIO_SOURCES = ("hugo", "gael", "mix")
HLS_CAMS = ("hugo", "gael")
HLS_SEG_RE = re.compile(r"^seg_\d{5}\.ts$")

# File bornée par client MP3 : ~60 paquets * ~1 Ko ≈ 8 s max de tampon avant drop,
# évitant toute dérive de latence sur réseau mobile instable.
CLIENT_QUEUE_MAX = 64


def load_options() -> dict[str, Any]:
    """Charge les options de l'add-on depuis /data/options.json avec valeurs sûres."""
    defaults = {
        "rtsp_hugo": "rtsp://172.30.32.1:8554/Hugo_Stable",
        "rtsp_gael": "rtsp://172.30.32.1:8554/Gael",
        "audio_bitrate_kbps": 64,
        "idle_timeout_s": 25,
    }
    try:
        with open(OPTIONS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            defaults.update({k: v for k, v in data.items() if v is not None})
    except Exception:
        pass
    return defaults


def terminate_process(proc: subprocess.Popen[bytes] | None) -> None:
    """Arrête proprement un sous-processus ffmpeg (SIGTERM puis SIGKILL si besoin)."""
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=1.5)
        except Exception:
            pass
    except Exception:
        pass


class AudioStreamWorker:
    """Gère un processus ffmpeg mutualisé pour une source audio (MP3 + dBFS)."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.lock = threading.Lock()
        self.clients: set[queue.Queue[bytes]] = set()
        self.proc: subprocess.Popen[bytes] | None = None
        self.running = False
        self.last_client_ts = 0.0
        self.last_audio_ts = 0.0
        self.dbfs: float | None = None
        self._gen = 0

    def add_client(self) -> queue.Queue[bytes]:
        """Inscrit un nouvel auditeur HTTP et démarre ffmpeg si inactif."""
        q: queue.Queue[bytes] = queue.Queue(maxsize=CLIENT_QUEUE_MAX)
        with self.lock:
            self.clients.add(q)
            self.last_client_ts = time.monotonic()
            if not self.running:
                self._start_locked()
        return q

    def remove_client(self, q: queue.Queue[bytes]) -> None:
        """Désinscrit un auditeur HTTP (l'arrêt effectif attend idle_timeout_s)."""
        with self.lock:
            self.clients.discard(q)
            if not self.clients:
                self.last_client_ts = time.monotonic()

    def _build_ffmpeg_cmd(self, pcm_fd: int) -> list[str]:
        opts = load_options()
        hugo_url = str(opts["rtsp_hugo"])
        gael_url = str(opts["rtsp_gael"])
        bitrate = int(opts.get("audio_bitrate_kbps", 64))

        base_in = ["-hide_banner", "-loglevel", "warning", "-nostats"]
        rtsp_in = [
            "-thread_queue_size",
            "64",
            "-rtsp_transport",
            "tcp",
            "-timeout",
            "10000000",
            "-use_wallclock_as_timestamps",
            "1",
            "-analyzeduration",
            "1500000",
            "-probesize",
            "1500000",
        ]

        if self.source == "mix":
            inputs = rtsp_in + ["-i", hugo_url] + rtsp_in + ["-i", gael_url]
            # Mix des deux chambres avec resynchronisation temporelle et filtre passe-haut 120 Hz
            flt = (
                "[0:a]aresample=async=1:first_pts=0,aresample=22050,aformat=channel_layouts=mono[a0];"
                "[1:a]aresample=async=1:first_pts=0,aresample=22050,aformat=channel_layouts=mono[a1];"
                "[a0][a1]amix=inputs=2:duration=longest:dropout_transition=2,"
                "highpass=f=120,asplit=2[mp3out][pcmout]"
            )
        else:
            url = hugo_url if self.source == "hugo" else gael_url
            inputs = rtsp_in + ["-i", url]
            flt = (
                "[0:a]aresample=async=1:first_pts=0,aresample=22050,aformat=channel_layouts=mono,"
                "highpass=f=120,asplit=2[mp3out][pcmout]"
            )

        return (
            ["ffmpeg"]
            + base_in
            + inputs
            + [
                "-vn",
                "-filter_complex",
                flt,
                "-map",
                "[mp3out]",
                "-c:a",
                "libmp3lame",
                "-b:a",
                f"{bitrate}k",
                "-ar",
                "22050",
                "-ac",
                "1",
                "-flush_packets",
                "1",
                "-write_xing",
                "0",
                "-f",
                "mp3",
                "pipe:1",
                "-map",
                "[pcmout]",
                "-c:a",
                "pcm_s16le",
                "-ar",
                "4000",
                "-ac",
                "1",
                "-flush_packets",
                "1",
                "-f",
                "s16le",
                f"pipe:{pcm_fd}",
            ]
        )

    def _start_locked(self) -> None:
        self._gen += 1
        gen = self._gen
        r_fd, w_fd = os.pipe()
        cmd = self._build_ffmpeg_cmd(w_fd)
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=(w_fd,),
                bufsize=0,
            )
        except Exception as exc:
            os.close(r_fd)
            os.close(w_fd)
            print(f"[Babyphone][Audio:{self.source}] Erreur lancement ffmpeg : {exc}")
            return
        os.close(w_fd)
        self.proc = proc
        self.running = True
        self.dbfs = None
        self.last_audio_ts = time.monotonic()

        threading.Thread(
            target=self._pump_mp3, args=(proc, gen), daemon=True
        ).start()
        threading.Thread(
            target=self._pump_pcm, args=(r_fd, gen), daemon=True
        ).start()
        threading.Thread(
            target=self._drain_stderr, args=(proc,), daemon=True
        ).start()
        print(f"[Babyphone][Audio:{self.source}] Flux ffmpeg démarré (PID {proc.pid}).")

    def _drain_stderr(self, proc: subprocess.Popen[bytes]) -> None:
        if proc.stderr is None:
            return
        try:
            for raw in iter(proc.stderr.readline, b""):
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    print(f"[Babyphone][Audio:{self.source}][ffmpeg] {line}")
        except Exception:
            pass

    def _pump_mp3(self, proc: subprocess.Popen[bytes], gen: int) -> None:
        assert proc.stdout is not None
        try:
            while True:
                chunk = proc.stdout.read(2048)
                if not chunk:
                    break
                with self.lock:
                    if gen != self._gen:
                        break
                    self.last_audio_ts = time.monotonic()
                    dead: list[queue.Queue[bytes]] = []
                    for q in self.clients:
                        if q.full():
                            # Purge le plus ancien paquet pour garder le direct sans dérive
                            try:
                                q.get_nowait()
                            except queue.Empty:
                                pass
                        try:
                            q.put_nowait(chunk)
                        except queue.Full:
                            pass
                    for q in dead:
                        self.clients.discard(q)
        except Exception:
            pass
        finally:
            rc = proc.poll()
            if rc is None:
                terminate_process(proc)
            has_clients = False
            with self.lock:
                if gen == self._gen:
                    self.running = False
                    self.proc = None
                    self.dbfs = None
                    has_clients = len(self.clients) > 0
            # Reconnexion automatique si des auditeurs écoutent encore
            if has_clients:
                print(
                    f"[Babyphone][Audio:{self.source}] Flux interrompu avec auditeurs actifs — relance dans 2 s."
                )
                time.sleep(2.0)
                with self.lock:
                    if len(self.clients) > 0 and not self.running:
                        self._start_locked()

    def _pump_pcm(self, r_fd: int, gen: int) -> None:
        """Lit le PCM 4 kHz (8000 octets/s) et calcule le RMS en dBFS toutes les 250 ms."""
        buf = bytearray()
        window_bytes = 2000  # 1000 échantillons 16 bits = 250 ms à 4000 Hz
        try:
            while True:
                chunk = os.read(r_fd, 2000)
                if not chunk:
                    break
                buf.extend(chunk)
                while len(buf) >= window_bytes:
                    frame = bytes(buf[:window_bytes])
                    del buf[:window_bytes]
                    total_sq = 0.0
                    count = window_bytes // 2
                    for (sample,) in struct.iter_unpack("<h", frame):
                        total_sq += sample * sample
                    rms = math.sqrt(total_sq / count)
                    dbfs = -60.0 if rms <= 1.0 else max(-60.0, min(0.0, 20.0 * math.log10(rms / 32768.0)))
                    with self.lock:
                        if gen == self._gen:
                            self.dbfs = round(dbfs, 1)
        except Exception:
            pass
        finally:
            try:
                os.close(r_fd)
            except OSError:
                pass

    def check_idle(self, idle_timeout_s: int) -> None:
        """Arrête ffmpeg si aucun auditeur n'est connecté depuis idle_timeout_s."""
        proc_to_stop: subprocess.Popen[bytes] | None = None
        with self.lock:
            if (
                self.running
                and not self.clients
                and (time.monotonic() - self.last_client_ts) >= idle_timeout_s
            ):
                proc_to_stop = self.proc
                self._gen += 1
                self.running = False
                self.proc = None
                self.dbfs = None
        if proc_to_stop is not None:
            print(f"[Babyphone][Audio:{self.source}] Inactif > {idle_timeout_s}s : arrêt ffmpeg.")
            terminate_process(proc_to_stop)

    def stop_now(self) -> None:
        with self.lock:
            proc_to_stop = self.proc
            self._gen += 1
            self.running = False
            self.proc = None
            self.dbfs = None
        terminate_process(proc_to_stop)

    def status(self) -> dict[str, Any]:
        with self.lock:
            age = round(time.monotonic() - self.last_audio_ts, 1) if self.running else None
            return {
                "active": self.running,
                "listeners": len(self.clients),
                "dbfs": self.dbfs,
                "last_frame_age_s": age,
            }


class HlsStreamWorker:
    """Gère un segmenter HLS à la demande (H.264 copy + AAC 64k) pour iOS PiP."""

    def __init__(self, cam: str) -> None:
        self.cam = cam
        self.dir = os.path.join(HLS_ROOT, cam)
        self.lock = threading.Lock()
        self.proc: subprocess.Popen[bytes] | None = None
        self.running = False
        self.last_access_ts = 0.0

    def ensure_started(self) -> bool:
        """Démarre le flux HLS si absent et attend la disponibilité du premier segment."""
        with self.lock:
            self.last_access_ts = time.monotonic()
            need_start = not self.running or (self.proc is not None and self.proc.poll() is not None)
            if need_start:
                self._start_locked()

        # Attend jusqu'à 15 s que index.m3u8 contienne au moins un segment .ts
        playlist_path = os.path.join(self.dir, "index.m3u8")
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if os.path.exists(playlist_path):
                try:
                    with open(playlist_path, "r", encoding="utf-8") as f:
                        content = f.read()
                    if ".ts" in content:
                        return True
                except OSError:
                    pass
            with self.lock:
                if self.proc is not None and self.proc.poll() is not None:
                    return False
            time.sleep(0.25)
        return os.path.exists(playlist_path)

    def touch(self) -> None:
        with self.lock:
            self.last_access_ts = time.monotonic()

    def _start_locked(self) -> None:
        terminate_process(self.proc)
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir, exist_ok=True)

        opts = load_options()
        url = str(opts["rtsp_hugo"] if self.cam == "hugo" else opts["rtsp_gael"])
        playlist_path = os.path.join(self.dir, "index.m3u8")
        seg_pattern = os.path.join(self.dir, "seg_%05d.ts")

        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-nostats",
            "-thread_queue_size",
            "64",
            "-rtsp_transport",
            "tcp",
            "-timeout",
            "10000000",
            "-use_wallclock_as_timestamps",
            "1",
            "-analyzeduration",
            "1500000",
            "-probesize",
            "1500000",
            "-avoid_negative_ts",
            "make_zero",
            "-i",
            url,
            "-c:v",
            "copy",
            "-af",
            "aresample=async=1:first_pts=0",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-ar",
            "44100",
            "-ac",
            "1",
            "-f",
            "hls",
            "-hls_time",
            "2",
            "-hls_list_size",
            "4",
            "-hls_flags",
            "delete_segments+independent_segments+omit_endlist",
            "-hls_segment_filename",
            seg_pattern,
            playlist_path,
        ]
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            self.running = True
            threading.Thread(
                target=self._watch_proc, args=(self.proc,), daemon=True
            ).start()
            print(f"[Babyphone][HLS:{self.cam}] Segmenter HLS démarré (PID {self.proc.pid}).")
        except Exception as exc:
            self.proc = None
            self.running = False
            print(f"[Babyphone][HLS:{self.cam}] Erreur démarrage ffmpeg : {exc}")

    def _watch_proc(self, proc: subprocess.Popen[bytes]) -> None:
        if proc.stderr is not None:
            try:
                for raw in iter(proc.stderr.readline, b""):
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line:
                        print(f"[Babyphone][HLS:{self.cam}][ffmpeg] {line}")
            except Exception:
                pass
        proc.wait()
        with self.lock:
            if self.proc is proc:
                self.running = False
                self.proc = None

    def check_idle(self, idle_timeout_s: int) -> None:
        proc_to_stop: subprocess.Popen[bytes] | None = None
        with self.lock:
            if self.running and (time.monotonic() - self.last_access_ts) >= idle_timeout_s:
                proc_to_stop = self.proc
                self.running = False
                self.proc = None
        if proc_to_stop is not None:
            print(f"[Babyphone][HLS:{self.cam}] Inactif > {idle_timeout_s}s : arrêt HLS.")
            terminate_process(proc_to_stop)
            shutil.rmtree(self.dir, ignore_errors=True)

    def stop_now(self) -> None:
        with self.lock:
            proc_to_stop = self.proc
            self.running = False
            self.proc = None
        terminate_process(proc_to_stop)
        shutil.rmtree(self.dir, ignore_errors=True)

    def status(self) -> dict[str, Any]:
        with self.lock:
            playlist_path = os.path.join(self.dir, "index.m3u8")
            age = None
            if self.running and os.path.exists(playlist_path):
                try:
                    age = round(time.time() - os.path.getmtime(playlist_path), 1)
                except OSError:
                    pass
            return {
                "active": self.running,
                "last_frame_age_s": age,
            }


AUDIO_WORKERS: dict[str, AudioStreamWorker] = {
    src: AudioStreamWorker(src) for src in AUDIO_SOURCES
}
HLS_WORKERS: dict[str, HlsStreamWorker] = {
    cam: HlsStreamWorker(cam) for cam in HLS_CAMS
}


def build_status() -> dict[str, Any]:
    """Assemble le statut complet de l'add-on pour l'UI et la sonde HA."""
    audio_info = {src: w.status() for src, w in AUDIO_WORKERS.items()}
    hls_info = {cam: w.status() for cam, w in HLS_WORKERS.items()}
    active_listeners = sum(v["listeners"] for v in audio_info.values())
    active_hls = [cam for cam, v in hls_info.items() if v["active"]]

    return {
        "status": "online",
        "active_audio_listeners": active_listeners,
        "active_hls_cams": active_hls,
        "hugo_dbfs": audio_info["hugo"]["dbfs"],
        "gael_dbfs": audio_info["gael"]["dbfs"],
        "mix_dbfs": audio_info["mix"]["dbfs"],
        "mix_listeners": audio_info["mix"]["listeners"],
        "audio": audio_info,
        "hls": hls_info,
    }


def idle_reaper_loop() -> None:
    """Thread de surveillance qui coupe les flux ffmpeg inactifs."""
    while True:
        time.sleep(3.0)
        idle_s = int(load_options().get("idle_timeout_s", 25))
        for w in AUDIO_WORKERS.values():
            w.check_idle(idle_s)
        for h in HLS_WORKERS.values():
            h.check_idle(idle_s)


INDEX_HTML = """<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <title>Babyphone — Hugo &amp; Gaël</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #070b12;
      --card: #111826;
      --card-2: #172033;
      --border: #25324a;
      --text: #eef3fb;
      --muted: #8fa1bd;
      --accent: #38bdf8;
      --accent-soft: rgba(56, 189, 248, 0.16);
      --ok: #34d399;
      --warn: #fbbf24;
      --err: #f87171;
    }
    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
    body {
      margin: 0;
      padding: 16px 14px 28px;
      background: radial-gradient(circle at top, #0f172a 0%, var(--bg) 60%);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, sans-serif;
      min-height: 100vh;
    }
    .wrap { max-width: 540px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }
    header {
      display: flex; align-items: center; justify-content: space-between; gap: 10px;
      padding: 4px 2px;
    }
    .brand { display: flex; align-items: center; gap: 10px; }
    .dot {
      width: 11px; height: 11px; border-radius: 50%; background: var(--ok);
      box-shadow: 0 0 10px var(--ok); flex-shrink: 0;
    }
    .dot.warn { background: var(--warn); box-shadow: 0 0 10px var(--warn); }
    .dot.err { background: var(--err); box-shadow: 0 0 12px var(--err); animation: pulse 1s infinite; }
    @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: .35; } }
    h1 { margin: 0; font-size: 19px; font-weight: 700; letter-spacing: -0.2px; }
    .sub { font-size: 12px; color: var(--muted); margin-top: 2px; }
    .safari-btn {
      background: var(--card-2); color: var(--text); border: 1px solid var(--border);
      border-radius: 10px; padding: 8px 11px; font-size: 12px; font-weight: 600;
      cursor: pointer; white-space: nowrap;
    }
    .alert {
      display: none; padding: 11px 13px; border-radius: 12px;
      background: rgba(248, 113, 113, 0.14); border: 1px solid rgba(248, 113, 113, 0.45);
      color: #fecaca; font-size: 13px; line-height: 1.4;
    }
    .alert.show { display: block; }
    .card {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 16px; padding: 14px;
    }
    .seg-label { font-size: 11px; text-transform: uppercase; letter-spacing: .7px; color: var(--muted); margin-bottom: 8px; }
    .segmented {
      display: grid; gap: 8px; grid-template-columns: repeat(2, 1fr);
    }
    .segmented.three { grid-template-columns: repeat(3, 1fr); }
    .btn {
      appearance: none; border: 1px solid var(--border); background: var(--card-2);
      color: var(--text); border-radius: 12px; padding: 12px 10px;
      font-size: 14px; font-weight: 600; cursor: pointer; text-align: center;
      transition: all .15s ease;
    }
    .btn.active {
      background: var(--accent-soft); border-color: var(--accent); color: #e0f2fe;
      box-shadow: 0 0 0 1px rgba(56, 189, 248, 0.25) inset;
    }
    .btn:disabled { opacity: .4; cursor: not-allowed; }
    .btn-primary {
      width: 100%; padding: 14px 16px; font-size: 15px; font-weight: 700;
      background: linear-gradient(135deg, #0284c7, #0ea5e9); border-color: #38bdf8; color: #fff;
    }
    .btn-stop {
      width: 100%; padding: 12px 14px; font-size: 14px; font-weight: 600;
      background: rgba(248, 113, 113, 0.12); border-color: rgba(248, 113, 113, 0.35); color: #fecaca;
    }
    .row-actions { display: flex; flex-direction: column; gap: 10px; margin-top: 10px; }
    audio, video {
      width: 100%; border-radius: 12px; background: #000; outline: none;
    }
    audio { height: 46px; }
    video { aspect-ratio: 16 / 9; max-height: 360px; }
    .vu-wrap { margin-top: 12px; }
    .vu-head { display: flex; justify-content: space-between; font-size: 12px; color: var(--muted); margin-bottom: 6px; }
    .vu-bar-bg {
      height: 10px; border-radius: 999px; background: #0a0f1a;
      border: 1px solid var(--border); overflow: hidden;
    }
    .vu-bar {
      height: 100%; width: 0%; border-radius: 999px;
      background: linear-gradient(90deg, #34d399 0%, #fbbf24 72%, #f87171 100%);
      transition: width .22s ease-out;
    }
    .status-line {
      margin-top: 10px; font-size: 13px; color: var(--muted);
      display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap;
    }
    .tip {
      font-size: 12.5px; color: var(--muted); line-height: 1.48;
      background: rgba(15, 23, 42, 0.7); border: 1px dashed var(--border);
      border-radius: 14px; padding: 12px 13px;
    }
    .tip strong { color: var(--text); }
    .hidden { display: none !important; }
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div class="brand">
        <span id="healthDot" class="dot"></span>
        <div>
          <h1>Babyphone Nuit</h1>
          <div id="healthLabel" class="sub">Prêt · Flux local chiffré</div>
        </div>
      </div>
      <button id="openTopBtn" class="safari-btn" type="button">Ouvrir seul (Safari)</button>
    </header>

    <div id="alertBox" class="alert"></div>

    <div class="card">
      <div class="seg-label">1. Mode d'écoute</div>
      <div class="segmented">
        <button id="modeAudioBtn" class="btn active" type="button">🌙 Écoute Nuit</button>
        <button id="modePipBtn" class="btn" type="button">📺 PiP Vidéo (HLS)</button>
      </div>

      <div class="seg-label" style="margin-top:14px;">2. Chambre</div>
      <div class="segmented three">
        <button id="camHugoBtn" class="btn active" type="button">Hugo</button>
        <button id="camGaelBtn" class="btn" type="button">Gaël</button>
        <button id="camMixBtn" class="btn" type="button">Mix 2 ch.</button>
      </div>
    </div>

    <!-- Panneau Écoute Nuit (écran verrouillé) -->
    <div id="audioPanel" class="card">
      <audio id="nightAudio" playsinline controls preload="none"></audio>
      <div class="row-actions">
        <button id="startAudioBtn" class="btn btn-primary" type="button">▶ Lancer l'écoute écran verrouillé</button>
        <button id="stopAudioBtn" class="btn btn-stop hidden" type="button">■ Arrêter l'écoute</button>
      </div>
      <div class="vu-wrap">
        <div class="vu-head">
          <span>Niveau micro chambre</span>
          <span id="dbfsText">— dBFS</span>
        </div>
        <div class="vu-bar-bg"><div id="vuBar" class="vu-bar"></div></div>
      </div>
      <div class="status-line">
        <span id="audioState">En veille (0 % CPU serveur)</span>
        <span id="retryCount"></span>
      </div>
    </div>

    <!-- Panneau PiP Vidéo HLS -->
    <div id="pipPanel" class="card hidden">
      <video id="hlsVideo" playsinline webkit-playsinline controls preload="none"></video>
      <div class="row-actions">
        <button id="startVideoBtn" class="btn btn-primary" type="button">▶ Charger le flux HLS</button>
        <button id="launchPipBtn" class="btn" type="button">⧉ Activer PiP / Plein écran</button>
        <button id="stopVideoBtn" class="btn btn-stop hidden" type="button">■ Fermer le flux vidéo</button>
      </div>
      <div class="status-line">
        <span id="videoState">En veille · H.264 + AAC Apple natif</span>
      </div>
    </div>

    <div class="tip">
      <strong>Astuce iPhone :</strong> l'app Companion HA coupe WebRTC dès qu'on verrouille l'écran.
      Tape sur <strong>Ouvrir seul (Safari)</strong> puis lance l'<strong>Écoute Nuit</strong> (le son continue écran verrouillé avec Play/Pause) ou le <strong>PiP Vidéo</strong> pour garder l'image en vignette par-dessus tes autres apps.
    </div>
  </div>

  <script>
    (function () {
      const state = {
        mode: "audio",     // "audio" | "pip"
        cam: "hugo",       // "hugo" | "gael" | "mix"
        audioActive: false,
        videoActive: false,
        retries: 0,
        retryTimer: null,
        pollTimer: null
      };

      const $ = (id) => document.getElementById(id);
      const nightAudio = $("nightAudio");
      const hlsVideo = $("hlsVideo");
      const alertBox = $("alertBox");
      const healthDot = $("healthDot");
      const healthLabel = $("healthLabel");
      const audioState = $("audioState");
      const retryCount = $("retryCount");
      const videoState = $("videoState");
      const vuBar = $("vuBar");
      const dbfsText = $("dbfsText");

      function showAlert(msg) {
        if (!msg) {
          alertBox.classList.remove("show");
          alertBox.textContent = "";
        } else {
          alertBox.textContent = msg;
          alertBox.classList.add("show");
        }
      }

      function camLabel(cam) {
        if (cam === "hugo") return "Chambre Hugo";
        if (cam === "gael") return "Chambre Gaël";
        return "Hugo + Gaël (Mix)";
      }

      function updateButtons() {
        $("modeAudioBtn").classList.toggle("active", state.mode === "audio");
        $("modePipBtn").classList.toggle("active", state.mode === "pip");
        $("audioPanel").classList.toggle("hidden", state.mode !== "audio");
        $("pipPanel").classList.toggle("hidden", state.mode !== "pip");

        $("camMixBtn").disabled = (state.mode === "pip");
        if (state.mode === "pip" && state.cam === "mix") {
          state.cam = "hugo";
        }
        $("camHugoBtn").classList.toggle("active", state.cam === "hugo");
        $("camGaelBtn").classList.toggle("active", state.cam === "gael");
        $("camMixBtn").classList.toggle("active", state.cam === "mix");

        $("startAudioBtn").classList.toggle("hidden", state.audioActive);
        $("stopAudioBtn").classList.toggle("hidden", !state.audioActive);
        $("startVideoBtn").classList.toggle("hidden", state.videoActive);
        $("stopVideoBtn").classList.toggle("hidden", !state.videoActive);
      }

      function setupMediaSession() {
        if (!("mediaSession" in navigator)) return;
        navigator.mediaSession.metadata = new MediaMetadata({
          title: "Babyphone · " + camLabel(state.cam),
          artist: "Maison",
          album: "Veille Nuit Locale"
        });
        navigator.mediaSession.setActionHandler("play", () => startAudio());
        navigator.mediaSession.setActionHandler("pause", () => stopAudio());
        navigator.mediaSession.setActionHandler("stop", () => stopAudio());
      }

      function startAudio() {
        clearTimeout(state.retryTimer);
        state.audioActive = true;
        updateButtons();
        showAlert("");
        const url = "./audio/" + state.cam + ".mp3?ts=" + Date.now();
        nightAudio.src = url;
        setupMediaSession();
        audioState.textContent = "Connexion " + camLabel(state.cam) + "…";
        nightAudio.play().then(() => {
          state.retries = 0;
          retryCount.textContent = "";
          audioState.textContent = "Écoute active · " + camLabel(state.cam);
        }).catch((err) => {
          audioState.textContent = "Appuie sur ▶ pour autoriser le son iOS";
          console.warn(err);
        });
      }

      function stopAudio() {
        clearTimeout(state.retryTimer);
        state.audioActive = false;
        state.retries = 0;
        nightAudio.pause();
        nightAudio.removeAttribute("src");
        nightAudio.load();
        audioState.textContent = "En veille (0 % CPU serveur)";
        retryCount.textContent = "";
        showAlert("");
        updateButtons();
      }

      function scheduleAudioReconnect(reason) {
        if (!state.audioActive) return;
        state.retries += 1;
        const delays = [2000, 5000, 10000];
        const delay = delays[Math.min(state.retries - 1, delays.length - 1)];
        showAlert("⚠️ Flux audio interrompu (" + reason + "). Reconnexion automatique dans " + (delay / 1000) + " s…");
        healthDot.className = "dot err";
        retryCount.textContent = "Tentative #" + state.retries;
        clearTimeout(state.retryTimer);
        state.retryTimer = setTimeout(() => {
          if (state.audioActive) startAudio();
        }, delay);
      }

      nightAudio.addEventListener("playing", () => {
        state.retries = 0;
        retryCount.textContent = "";
        showAlert("");
        healthDot.className = "dot";
        audioState.textContent = "Écoute active · " + camLabel(state.cam);
      });
      nightAudio.addEventListener("stalled", () => scheduleAudioReconnect("flux figé"));
      nightAudio.addEventListener("error", () => scheduleAudioReconnect("erreur réseau"));
      nightAudio.addEventListener("ended", () => scheduleAudioReconnect("fin de flux"));

      function startVideo() {
        state.videoActive = true;
        updateButtons();
        showAlert("");
        const cam = state.cam === "mix" ? "hugo" : state.cam;
        videoState.textContent = "Démarrage HLS " + camLabel(cam) + " (2–4 s)…";
        hlsVideo.src = "./hls/" + cam + "/index.m3u8?ts=" + Date.now();
        hlsVideo.play().then(() => {
          videoState.textContent = "HLS actif · " + camLabel(cam);
        }).catch(() => {
          videoState.textContent = "Flux prêt — appuie sur ▶ ou PiP";
        });
      }

      function stopVideo() {
        state.videoActive = false;
        hlsVideo.pause();
        hlsVideo.removeAttribute("src");
        hlsVideo.load();
        videoState.textContent = "En veille · H.264 + AAC Apple natif";
        updateButtons();
      }

      async function activatePip() {
        if (!state.videoActive) startVideo();
        try {
          if (typeof hlsVideo.webkitSetPresentationMode === "function") {
            const next = hlsVideo.webkitPresentationMode === "picture-in-picture" ? "inline" : "picture-in-picture";
            hlsVideo.webkitSetPresentationMode(next);
            return;
          }
          if (document.pictureInPictureElement) {
            await document.exitPictureInPicture();
            return;
          }
          if (typeof hlsVideo.requestPictureInPicture === "function") {
            await hlsVideo.requestPictureInPicture();
            return;
          }
          if (typeof hlsVideo.webkitEnterFullscreen === "function") {
            hlsVideo.webkitEnterFullscreen();
            return;
          }
          showAlert("Astuce Safari : passe la vidéo en plein écran puis appuie sur l'icône PiP en haut à gauche.");
        } catch (err) {
          showAlert("Active d'abord la lecture vidéo (▶), puis appuie à nouveau sur PiP.");
          console.warn(err);
        }
      }

      function setMode(mode) {
        if (state.mode === mode) return;
        if (mode === "pip" && state.audioActive) stopAudio();
        if (mode === "audio" && state.videoActive) stopVideo();
        state.mode = mode;
        updateButtons();
      }

      function setCam(cam) {
        if (state.cam === cam) return;
        state.cam = cam;
        updateButtons();
        if (state.mode === "audio" && state.audioActive) startAudio();
        if (state.mode === "pip" && state.videoActive) startVideo();
      }

      $("modeAudioBtn").addEventListener("click", () => setMode("audio"));
      $("modePipBtn").addEventListener("click", () => setMode("pip"));
      $("camHugoBtn").addEventListener("click", () => setCam("hugo"));
      $("camGaelBtn").addEventListener("click", () => setCam("gael"));
      $("camMixBtn").addEventListener("click", () => setCam("mix"));
      $("startAudioBtn").addEventListener("click", startAudio);
      $("stopAudioBtn").addEventListener("click", stopAudio);
      $("startVideoBtn").addEventListener("click", startVideo);
      $("stopVideoBtn").addEventListener("click", stopVideo);
      $("launchPipBtn").addEventListener("click", activatePip);
      $("openTopBtn").addEventListener("click", () => {
        window.open(window.location.href, "_top");
      });

      async function pollStatus() {
        if (document.hidden) return;
        try {
          const resp = await fetch("./api/status", { cache: "no-store" });
          if (!resp.ok) throw new Error("HTTP " + resp.status);
          const data = await resp.json();
          if (!state.retries) {
            healthDot.className = "dot";
            healthLabel.textContent = "En ligne · " + data.active_audio_listeners + " écoute(s) · " + data.active_hls_cams.length + " vidéo";
          }
          const srcInfo = data.audio && data.audio[state.cam];
          const dbfs = srcInfo ? srcInfo.dbfs : null;
          if (typeof dbfs === "number") {
            const pct = Math.max(2, Math.min(100, Math.round(((dbfs + 60) / 60) * 100)));
            vuBar.style.width = pct + "%";
            dbfsText.textContent = dbfs.toFixed(1) + " dBFS";
          } else {
            vuBar.style.width = "0%";
            dbfsText.textContent = "— dBFS";
          }
        } catch (err) {
          healthDot.className = "dot warn";
          healthLabel.textContent = "Sonde serveur indisponible";
        }
      }

      document.addEventListener("visibilitychange", () => {
        if (!document.hidden) pollStatus();
      });

      updateButtons();
      pollStatus();
      state.pollTimer = setInterval(pollStatus, 750);
    })();
  </script>
</body>
</html>
"""


class BabyphoneHandler(BaseHTTPRequestHandler):
    """Gestionnaire HTTP pour HA Ingress, flux audio MP3 et segments HLS."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Évite de polluer les logs sur les requêtes répétitives /api/status et HLS
        pass

    def _send_json(self, code: int, obj: dict[str, Any]) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_text(self, code: int, msg: str) -> None:
        body = msg.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]

        if path == "/" or path == "/index.html":
            body = INDEX_HTML.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if path == "/api/status":
            self._send_json(HTTPStatus.OK, build_status())
            return

        # Flux audio continu MP3 : /audio/hugo.mp3 | /audio/gael.mp3 | /audio/mix.mp3
        if path.startswith("/audio/") and path.endswith(".mp3"):
            source = path[len("/audio/") : -len(".mp3")]
            worker = AUDIO_WORKERS.get(source)
            if worker is None:
                self._send_error_text(HTTPStatus.NOT_FOUND, "Source audio inconnue")
                return
            self._serve_audio_stream(worker)
            return

        # Flux HLS vidéo PiP : /hls/<cam>/index.m3u8 ou /hls/<cam>/seg_XXXXX.ts
        if path.startswith("/hls/"):
            parts = path[len("/hls/") :].split("/")
            if len(parts) != 2:
                self._send_error_text(HTTPStatus.NOT_FOUND, "Chemin HLS invalide")
                return
            cam, filename = parts
            hls_worker = HLS_WORKERS.get(cam)
            if hls_worker is None:
                self._send_error_text(HTTPStatus.NOT_FOUND, "Caméra HLS inconnue")
                return
            self._serve_hls_file(hls_worker, filename)
            return

        self._send_error_text(HTTPStatus.NOT_FOUND, "Ressource introuvable")

    def _serve_audio_stream(self, worker: AudioStreamWorker) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()

        q = worker.add_client()
        try:
            while True:
                try:
                    chunk = q.get(timeout=5.0)
                except queue.Empty:
                    # Vérifie que la socket client est toujours vivante (send 0 octet ne détecte pas toujours)
                    continue
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            if getattr(exc, "errno", None) not in (errno.EPIPE, errno.ECONNRESET, None):
                pass
        finally:
            worker.remove_client(q)

    def _serve_hls_file(self, worker: HlsStreamWorker, filename: str) -> None:
        if filename == "index.m3u8":
            if not worker.ensure_started():
                self._send_error_text(
                    HTTPStatus.SERVICE_UNAVAILABLE, "Flux HLS indisponible"
                )
                return
            content_type = "application/vnd.apple.mpegurl"
        elif HLS_SEG_RE.match(filename):
            worker.touch()
            content_type = "video/mp2t"
        else:
            self._send_error_text(HTTPStatus.NOT_FOUND, "Fichier HLS non autorisé")
            return

        fpath = os.path.join(worker.dir, filename)
        try:
            with open(fpath, "rb") as f:
                data = f.read()
        except OSError:
            self._send_error_text(HTTPStatus.NOT_FOUND, "Segment HLS expiré")
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


class ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    os.makedirs(HLS_ROOT, exist_ok=True)
    threading.Thread(target=idle_reaper_loop, daemon=True).start()

    server = ReusableHTTPServer((LISTEN_HOST, LISTEN_PORT), BabyphoneHandler)

    def shutdown_handler(signum: int, frame: Any) -> None:
        print(f"[Babyphone] Signal {signum} reçu : arrêt des flux ffmpeg...")
        for w in AUDIO_WORKERS.values():
            w.stop_now()
        for h in HLS_WORKERS.values():
            h.stop_now()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown_handler)
    signal.signal(signal.SIGINT, shutdown_handler)

    try:
        server.serve_forever()
    finally:
        for w in AUDIO_WORKERS.values():
            w.stop_now()
        for h in HLS_WORKERS.values():
            h.stop_now()


if __name__ == "__main__":
    main()
