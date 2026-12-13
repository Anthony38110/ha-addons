#!/usr/bin/env python3
# ==============================================================================
# Serveur Web & API Ingress pour l'add-on Radio Aviation LFKP (RTL-Airband)
# ==============================================================================
# Expose sur 0.0.0.0:8099 (uniquement via HA Ingress / réseau Docker interne) :
#   - GET  /                     : Interface Web responsive (lecteur live + clips)
#   - GET  /stream/lfkp.mp3      : Relais temps réel sans tampon du flux Icecast
#   - GET  /api/health           : Sonde de santé légère
#   - GET  /api/status           : Statut global + métriques RF + compteurs
#   - GET  /api/recordings       : Liste des transmissions MP3 enregistrées
#   - GET  /recordings/<fichier> : Lecture/téléchargement MP3 avec support Range (iOS)
#   - DELETE /recordings/<fichier>: Suppression d'un clip MP3
# ==============================================================================

from __future__ import annotations

import argparse
import datetime as dt
import http.client
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import threading
import time
from typing import Any
from urllib.parse import unquote

OPTIONS_PATH = "/data/options.json"
STATS_PATH = "/tmp/rtl_airband_stats.prom"
RECORDINGS_DIR = "/data/recordings"
ICECAST_HOST = "127.0.0.1"
ICECAST_PORT = 8000
ICECAST_MOUNT = "/lfkp.mp3"
LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = 8099

SAFE_MP3_RE = re.compile(r"^[A-Za-z0-9._-]+\.mp3$")
PROM_LINE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+([-+0-9.eE]+|NaN|Inf|-Inf)$")

AIRBAND_PID: int | None = None
ICECAST_PID: int | None = None

_STATE_LOCK = threading.Lock()
_LAST_ACTIVITY_VALUE: float | None = None
_LAST_ACTIVITY_CHANGE_TS: float = 0.0


def load_options() -> dict[str, Any]:
    """Charge les options courantes de l'add-on depuis /data/options.json."""
    try:
        with open(OPTIONS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def is_pid_alive(pid: int | None) -> bool:
    """Vérifie qu'un processus enfant est toujours actif."""
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def parse_prometheus_stats() -> dict[str, Any]:
    """Lit le fichier stats_filepath écrit par rtl_airband et extrait les métriques."""
    metrics: dict[str, float] = {}
    raw: list[dict[str, Any]] = []
    if not os.path.exists(STATS_PATH):
        return {"metrics": metrics, "raw": raw}

    try:
        with open(STATS_PATH, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                m = PROM_LINE_RE.match(s)
                if not m:
                    continue
                name, labels, val_str = m.group(1), m.group(2) or "", m.group(3)
                try:
                    val = float(val_str)
                except ValueError:
                    continue
                raw.append({"name": name, "labels": labels, "value": val})
                # Conserve la dernière valeur par nom simple pour les indicateurs résumés
                metrics[name] = val
    except Exception:
        pass
    return {"metrics": metrics, "raw": raw}


def query_icecast_status() -> dict[str, Any]:
    """Interroge l'API JSON locale d'Icecast (127.0.0.1:8000/status-json.xsl)."""
    conn = None
    try:
        conn = http.client.HTTPConnection(ICECAST_HOST, ICECAST_PORT, timeout=1.2)
        conn.request("GET", "/status-json.xsl")
        resp = conn.getresponse()
        if resp.status != 200:
            return {"icecast_up": False, "mounted": False, "listeners": 0}
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        icestats = payload.get("icestats", {})
        sources = icestats.get("source")
        if sources is None:
            source_list: list[dict[str, Any]] = []
        elif isinstance(sources, list):
            source_list = sources
        else:
            source_list = [sources]

        for src in source_list:
            listenurl = str(src.get("listenurl", ""))
            if listenurl.endswith(ICECAST_MOUNT) or src.get("mount") == ICECAST_MOUNT:
                return {
                    "icecast_up": True,
                    "mounted": True,
                    "listeners": int(src.get("listeners", 0) or 0),
                    "bitrate": src.get("bitrate"),
                }
        return {"icecast_up": True, "mounted": False, "listeners": 0}
    except Exception:
        return {"icecast_up": False, "mounted": False, "listeners": 0}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def list_recordings() -> list[dict[str, Any]]:
    """Retourne les fichiers MP3 enregistrés triés du plus récent au plus ancien."""
    if not os.path.isdir(RECORDINGS_DIR):
        return []
    items: list[tuple[float, dict[str, Any]]] = []
    try:
        for entry in os.scandir(RECORDINGS_DIR):
            if not entry.is_file():
                continue
            if not SAFE_MP3_RE.match(entry.name):
                continue
            st = entry.stat()
            if st.st_size <= 0:
                continue
            mtime = st.st_mtime
            iso = dt.datetime.fromtimestamp(mtime).astimezone().isoformat(timespec="seconds")
            display = dt.datetime.fromtimestamp(mtime).astimezone().strftime("%d/%m %H:%M:%S")
            # Estimation approximative à 32 kbps (~4 Ko/s) pour l'affichage UI
            est_sec = max(1, round(st.st_size / 4000))
            items.append(
                (
                    mtime,
                    {
                        "name": entry.name,
                        "size_bytes": st.st_size,
                        "mtime": mtime,
                        "iso": iso,
                        "display_time": display,
                        "est_duration_s": est_sec,
                    },
                )
            )
    except Exception:
        return []
    items.sort(key=lambda x: x[0], reverse=True)
    return [it for _, it in items]


def purge_old_recordings(max_recordings: int) -> int:
    """Supprime les clips MP3 les plus anciens au-delà de max_recordings."""
    if max_recordings < 1:
        return 0
    recs = list_recordings()
    if len(recs) <= max_recordings:
        return 0
    removed = 0
    for rec in recs[max_recordings:]:
        path = os.path.join(RECORDINGS_DIR, rec["name"])
        try:
            os.remove(path)
            removed += 1
        except OSError:
            pass
    return removed


def cleanup_loop() -> None:
    """Thread de purge périodique toutes les 10 minutes."""
    while True:
        time.sleep(600)
        opts = load_options()
        max_rec = int(opts.get("max_recordings", 100))
        removed = purge_old_recordings(max_rec)
        if removed > 0:
            print(f"[Radio LFKP] Purge automatique : {removed} ancien(s) clip(s) supprimé(s).")


def build_status() -> dict[str, Any]:
    """Assemble l'état complet du récepteur pour /api/status et Home Assistant."""
    global _LAST_ACTIVITY_VALUE, _LAST_ACTIVITY_CHANGE_TS

    opts = load_options()
    ice = query_icecast_status()
    prom = parse_prometheus_stats()
    metrics = prom["metrics"]
    recs = list_recordings()

    airband_alive = is_pid_alive(AIRBAND_PID)
    icecast_alive = is_pid_alive(ICECAST_PID)

    # Extraction des métriques Prometheus réelles produites par rtl_airband v7+
    noise_dbfs = metrics.get("channel_dbfs_noise_level")
    if noise_dbfs is None:
        noise_dbfs = metrics.get("noise_level")

    signal_dbfs = metrics.get("channel_dbfs_signal_level")
    if signal_dbfs is None:
        signal_dbfs = metrics.get("signal_level")

    activity_counter = metrics.get("channel_activity_counter")
    squelch_counter = metrics.get("channel_squelch_counter")
    overruns = metrics.get("output_overrun_count")
    if overruns is None:
        overruns = metrics.get("output_overruns_count")

    now = time.time()
    rx_active = False
    with _STATE_LOCK:
        if activity_counter is not None:
            if _LAST_ACTIVITY_VALUE is not None and activity_counter > _LAST_ACTIVITY_VALUE:
                _LAST_ACTIVITY_CHANGE_TS = now
            _LAST_ACTIVITY_VALUE = activity_counter
        # Considère la réception active si le compteur a bougé dans les 4 dernières secondes
        if _LAST_ACTIVITY_CHANGE_TS > 0 and (now - _LAST_ACTIVITY_CHANGE_TS) <= 4.0:
            rx_active = True

    if airband_alive and ice.get("mounted"):
        status = "online"
    elif airband_alive or icecast_alive:
        status = "degraded"
    else:
        status = "offline"

    last_rec = recs[0] if recs else None
    return {
        "status": status,
        "airband_running": airband_alive,
        "icecast_running": icecast_alive,
        "icecast_mounted": bool(ice.get("mounted")),
        "listeners": int(ice.get("listeners", 0)),
        "channel_label": str(opts.get("channel_label") or "LFKP 119.615 (A/A)"),
        "frequency_mhz": float(opts.get("channel_freq_mhz", 119.616667)),
        "center_freq_mhz": float(opts.get("center_freq_mhz", 119.8)),
        "gain": float(opts.get("gain", 38.6)),
        "squelch_snr_db": float(opts.get("squelch_snr_db", 0.0)),
        "record_transmissions": bool(opts.get("record_transmissions", True)),
        "rx_active": rx_active,
        "noise_dbfs": round(noise_dbfs, 1) if noise_dbfs is not None else None,
        "signal_dbfs": round(signal_dbfs, 1) if signal_dbfs is not None else None,
        "activity_counter": int(activity_counter) if activity_counter is not None else None,
        "squelch_counter": int(squelch_counter) if squelch_counter is not None else None,
        "output_overruns": int(overruns) if overruns is not None else None,
        "recordings_count": len(recs),
        "last_tx_iso": last_rec["iso"] if last_rec else None,
        "last_tx_display": last_rec["display_time"] if last_rec else None,
        "last_tx_file": last_rec["name"] if last_rec else None,
        "prom_metrics": metrics,
    }


INDEX_HTML = """<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
  <title>Radio Aviation LFKP — 119.615 MHz</title>
  <style>
    :root {
      --bg: #0f1419;
      --card: #18212b;
      --card-2: #1f2a37;
      --border: rgba(255,255,255,0.08);
      --text: #eef2f7;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --accent-2: #0284c7;
      --ok: #22c55e;
      --warn: #f59e0b;
      --err: #ef4444;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 16px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }
    .wrap { max-width: 820px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 16px;
    }
    .header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
    }
    .title { font-size: 1.2rem; font-weight: 700; display: flex; align-items: center; gap: 8px; }
    .sub { color: var(--muted); font-size: 0.86rem; margin-top: 2px; }
    .badge {
      display: inline-flex; align-items: center; gap: 7px;
      padding: 6px 12px; border-radius: 999px; font-size: 0.82rem; font-weight: 600;
      background: var(--card-2); border: 1px solid var(--border);
    }
    .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--muted); }
    .dot.ok { background: var(--ok); box-shadow: 0 0 8px var(--ok); }
    .dot.rx { background: var(--warn); box-shadow: 0 0 12px var(--warn); animation: pulse 0.9s infinite; }
    .dot.err { background: var(--err); }
    @keyframes pulse { 0%, 100% { transform: scale(1); } 50% { transform: scale(1.35); } }

    .player-row {
      display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-top: 14px;
    }
    button {
      border: 0; border-radius: 12px; padding: 10px 16px;
      font-size: 0.92rem; font-weight: 600; cursor: pointer;
      color: var(--text); background: var(--card-2); border: 1px solid var(--border);
      transition: transform 0.08s ease, background 0.15s ease;
    }
    button:active { transform: scale(0.97); }
    button.primary { background: linear-gradient(135deg, var(--accent), var(--accent-2)); color: #04131f; border: 0; }
    button.danger { color: #fca5a5; padding: 6px 10px; font-size: 0.8rem; }
    .vol-wrap { display: flex; align-items: center; gap: 8px; margin-left: auto; color: var(--muted); font-size: 0.85rem; }
    input[type=range] { accent-color: var(--accent); width: 110px; }
    audio.live-native { width: 100%; margin-top: 12px; height: 38px; border-radius: 10px; }

    .grid {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px;
    }
    .metric {
      background: var(--card-2); border-radius: 12px; padding: 11px 12px; border: 1px solid var(--border);
    }
    .metric-k { font-size: 0.76rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
    .metric-v { font-size: 1.05rem; font-weight: 700; margin-top: 3px; }

    .rec-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }
    .rec-list { display: flex; flex-direction: column; gap: 8px; }
    .rec-item {
      display: flex; flex-wrap: wrap; align-items: center; gap: 10px;
      background: var(--card-2); border: 1px solid var(--border);
      border-radius: 12px; padding: 10px 12px;
    }
    .rec-meta { min-width: 175px; flex: 1; }
    .rec-name { font-size: 0.88rem; font-weight: 600; word-break: break-all; }
    .rec-sub { font-size: 0.78rem; color: var(--muted); }
    .rec-audio { height: 34px; max-width: 280px; flex: 1 1 220px; }
    .empty { color: var(--muted); font-size: 0.88rem; padding: 8px 0; }
    .note { color: var(--muted); font-size: 0.8rem; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <div class="header">
        <div>
          <div class="title">📡 <span id="lbl-title">LFKP 119.615 (A/A)</span></div>
          <div class="sub" id="lbl-sub">Nooelec NESDR SMArt v5 · Modulation AM · Pas 8,33 kHz</div>
        </div>
        <div class="badge" id="status-badge">
          <span class="dot" id="status-dot"></span>
          <span id="status-text">Connexion…</span>
        </div>
      </div>

      <div class="player-row">
        <button class="primary" id="btn-play" onclick="toggleLive()">▶ Écouter en direct</button>
        <button onclick="reconnectLive()">↻ Reconnecter</button>
        <div class="vol-wrap">
          <span>🔊</span>
          <input type="range" id="vol" min="0" max="1" step="0.05" value="0.9" oninput="setVolume(this.value)">
        </div>
      </div>

      <audio id="live-audio" class="live-native" controls preload="none"></audio>
      <div class="note" style="margin-top:8px;">
        Flux MP3 continu avec squelch automatique : silence total hors trafic aérien, reprise instantanée dès qu'un appareil émet.
      </div>
    </div>

    <div class="card">
      <div class="grid">
        <div class="metric">
          <div class="metric-k">Porteuse réelle</div>
          <div class="metric-v" id="m-freq">—</div>
        </div>
        <div class="metric">
          <div class="metric-k">Gain SDR</div>
          <div class="metric-v" id="m-gain">—</div>
        </div>
        <div class="metric">
          <div class="metric-k">Bruit / Activité</div>
          <div class="metric-v" id="m-rf">—</div>
        </div>
        <div class="metric">
          <div class="metric-k">Auditeurs</div>
          <div class="metric-v" id="m-listeners">—</div>
        </div>
        <div class="metric">
          <div class="metric-k">Dernière émission</div>
          <div class="metric-v" id="m-last">—</div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="rec-head">
        <div>
          <strong>🎙️ Transmissions enregistrées</strong>
          <span class="sub" id="rec-count"></span>
        </div>
        <button onclick="loadRecordings()">↻ Actualiser</button>
      </div>
      <div class="rec-list" id="rec-list">
        <div class="empty">Chargement de l'historique…</div>
      </div>
    </div>
  </div>

  <script>
    const audioEl = document.getElementById('live-audio');
    const btnPlay = document.getElementById('btn-play');
    let isPlaying = false;

    function streamUrl() {
      return './stream/lfkp.mp3?t=' + Date.now();
    }

    function toggleLive() {
      if (!isPlaying) {
        audioEl.src = streamUrl();
        audioEl.volume = parseFloat(document.getElementById('vol').value || '0.9');
        audioEl.play().then(() => {
          isPlaying = true;
          btnPlay.textContent = '⏸ Mettre en pause';
        }).catch(() => {});
      } else {
        audioEl.pause();
        audioEl.removeAttribute('src');
        audioEl.load();
        isPlaying = false;
        btnPlay.textContent = '▶ Écouter en direct';
      }
    }

    function reconnectLive() {
      audioEl.pause();
      audioEl.src = streamUrl();
      audioEl.play().then(() => {
        isPlaying = true;
        btnPlay.textContent = '⏸ Mettre en pause';
      }).catch(() => {});
    }

    function setVolume(v) {
      audioEl.volume = parseFloat(v);
    }

    audioEl.addEventListener('play', () => {
      isPlaying = true;
      btnPlay.textContent = '⏸ Mettre en pause';
    });
    audioEl.addEventListener('pause', () => {
      isPlaying = false;
      btnPlay.textContent = '▶ Écouter en direct';
    });

    async function refreshStatus() {
      try {
        const res = await fetch('./api/status', { cache: 'no-store' });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const d = await res.json();

        document.getElementById('lbl-title').textContent = d.channel_label || 'LFKP 119.615 (A/A)';
        const sqText = d.squelch_snr_db > 0 ? ('SNR ' + d.squelch_snr_db + ' dB') : 'Squelch auto';
        document.getElementById('lbl-sub').textContent =
          'Nooelec NESDR SMArt v5 · Centre ' + Number(d.center_freq_mhz).toFixed(3) + ' MHz · ' + sqText;

        const dot = document.getElementById('status-dot');
        const txt = document.getElementById('status-text');
        dot.className = 'dot';
        if (d.status === 'online') {
          if (d.rx_active) {
            dot.classList.add('rx');
            txt.textContent = 'RX ACTIF';
          } else {
            dot.classList.add('ok');
            txt.textContent = 'En ligne · Veille';
          }
        } else if (d.status === 'degraded') {
          txt.textContent = 'Démarrage / Dégradé';
        } else {
          dot.classList.add('err');
          txt.textContent = 'Hors ligne';
        }

        document.getElementById('m-freq').textContent = Number(d.frequency_mhz).toFixed(6) + ' MHz';
        document.getElementById('m-gain').textContent = Number(d.gain).toFixed(1) + ' dB';

        let rfText = '—';
        if (d.noise_dbfs !== null && d.noise_dbfs !== undefined) {
          rfText = d.noise_dbfs + ' dBFS';
        } else if (d.activity_counter !== null && d.activity_counter !== undefined) {
          rfText = 'Act. ' + d.activity_counter;
        }
        document.getElementById('m-rf').textContent = rfText;
        document.getElementById('m-listeners').textContent = String(d.listeners ?? 0);
        document.getElementById('m-last').textContent = d.last_tx_display || 'Aucune';
      } catch (e) {
        document.getElementById('status-dot').className = 'dot err';
        document.getElementById('status-text').textContent = 'Injoignable';
      }
    }

    async function loadRecordings() {
      const box = document.getElementById('rec-list');
      try {
        const res = await fetch('./api/recordings', { cache: 'no-store' });
        const d = await res.json();
        const items = d.recordings || [];
        document.getElementById('rec-count').textContent = ' (' + items.length + ')';
        if (!items.length) {
          box.innerHTML = '<div class="empty">Aucune transmission enregistrée pour le moment. Dès qu\\'un ULM ou avion émet sur 119.615, le clip MP3 apparaît ici.</div>';
          return;
        }
        box.innerHTML = '';
        for (const r of items) {
          const row = document.createElement('div');
          row.className = 'rec-item';

          const meta = document.createElement('div');
          meta.className = 'rec-meta';
          const kb = (r.size_bytes / 1024).toFixed(1);
          meta.innerHTML =
            '<div class="rec-name">' + r.display_time + '</div>' +
            '<div class="rec-sub">' + r.name + ' · ~' + r.est_duration_s + ' s · ' + kb + ' Ko</div>';

          const au = document.createElement('audio');
          au.className = 'rec-audio';
          au.controls = true;
          au.preload = 'none';
          au.src = './recordings/' + encodeURIComponent(r.name);

          const del = document.createElement('button');
          del.className = 'danger';
          del.textContent = 'Suppr.';
          del.onclick = async () => {
            await fetch('./recordings/' + encodeURIComponent(r.name), { method: 'DELETE' });
            loadRecordings();
          };

          row.appendChild(meta);
          row.appendChild(au);
          row.appendChild(del);
          box.appendChild(row);
        }
      } catch (e) {
        box.innerHTML = '<div class="empty">Erreur de chargement des enregistrements.</div>';
      }
    }

    refreshStatus();
    loadRecordings();
    setInterval(refreshStatus, 2500);
    setInterval(loadRecordings, 15000);
  </script>
</body>
</html>
"""


class AirbandHandler(BaseHTTPRequestHandler):
    """Gestionnaire HTTP pour le portail Ingress, le proxy MP3 et l'API REST."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Réduit le bruit dans les logs Supervisor (ne logue pas chaque poll /api/status)
        if args and "/api/" in str(args[0]):
            return
        super().log_message(format, *args)

    def _send_json(self, code: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _proxy_stream(self) -> None:
        """Relais streaming temps réel sans mise en tampon vers Icecast."""
        conn = None
        try:
            conn = http.client.HTTPConnection(ICECAST_HOST, ICECAST_PORT, timeout=15)
            conn.request("GET", ICECAST_MOUNT, headers={"Icy-MetaData": "0"})
            resp = conn.getresponse()
            if resp.status != 200:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Flux Icecast indisponible"})
                return

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Pragma", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            while True:
                # read1() renvoie dès que des trames MP3 arrivent sans attendre de remplir 4 Ko
                chunk = resp.read1(2048) if hasattr(resp, "read1") else resp.read(512)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            try:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": "Erreur relais stream"})
            except Exception:
                pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _serve_recording(self, filename: str) -> None:
        """Sert un fichier MP3 enregistré avec gestion des en-têtes Range (Safari/iOS)."""
        if not SAFE_MP3_RE.match(filename):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Nom de fichier invalide"})
            return
        full_path = os.path.realpath(os.path.join(RECORDINGS_DIR, filename))
        if not full_path.startswith(os.path.realpath(RECORDINGS_DIR) + os.sep) or not os.path.isfile(full_path):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Fichier introuvable"})
            return

        size = os.path.getsize(full_path)
        range_hdr = self.headers.get("Range")
        start, end = 0, size - 1
        partial = False

        if range_hdr and range_hdr.startswith("bytes="):
            m = re.match(r"bytes=(\d*)-(\d*)", range_hdr)
            if m:
                s_str, e_str = m.group(1), m.group(2)
                if s_str:
                    start = int(s_str)
                if e_str:
                    end = min(int(e_str), size - 1)
                elif not s_str:
                    # suffix-byte-range
                    start = max(0, size - int(e_str or 0))
                if start >= size or start > end:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                partial = True

        length = end - start + 1
        self.send_response(HTTPStatus.PARTIAL_CONTENT if partial else HTTPStatus.OK)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        try:
            with open(full_path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    buf = f.read(min(16384, remaining))
                    if not buf:
                        break
                    self.wfile.write(buf)
                    remaining -= len(buf)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send_html(INDEX_HTML)
        elif path == "/stream/lfkp.mp3":
            self._proxy_stream()
        elif path == "/api/health":
            st = build_status()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": st["status"] == "online",
                    "status": st["status"],
                    "icecast_mounted": st["icecast_mounted"],
                    "rtl_airband_running": st["airband_running"],
                },
            )
        elif path == "/api/status":
            self._send_json(HTTPStatus.OK, build_status())
        elif path == "/api/recordings":
            self._send_json(HTTPStatus.OK, {"recordings": list_recordings()})
        elif path.startswith("/recordings/"):
            fname = unquote(path[len("/recordings/") :])
            self._serve_recording(fname)
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Route inconnue"})

    def do_DELETE(self) -> None:
        path = self.path.split("?", 1)[0]
        if not path.startswith("/recordings/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Route inconnue"})
            return
        fname = unquote(path[len("/recordings/") :])
        if not SAFE_MP3_RE.match(fname):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Nom de fichier invalide"})
            return
        full_path = os.path.realpath(os.path.join(RECORDINGS_DIR, fname))
        if not full_path.startswith(os.path.realpath(RECORDINGS_DIR) + os.sep) or not os.path.isfile(full_path):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Fichier introuvable"})
            return
        try:
            os.remove(full_path)
            self._send_json(HTTPStatus.OK, {"deleted": fname})
        except OSError as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    global AIRBAND_PID, ICECAST_PID
    parser = argparse.ArgumentParser(description="Portail Ingress Radio Aviation LFKP")
    parser.add_argument("--airband-pid", type=int, default=None)
    parser.add_argument("--icecast-pid", type=int, default=None)
    args = parser.parse_args()
    AIRBAND_PID = args.airband_pid
    ICECAST_PID = args.icecast_pid

    os.makedirs(RECORDINGS_DIR, exist_ok=True)
    threading.Thread(target=cleanup_loop, daemon=True).start()

    srv = ReusableThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), AirbandHandler)
    print(f"[Radio LFKP] Serveur Ingress prêt sur http://{LISTEN_HOST}:{LISTEN_PORT}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
