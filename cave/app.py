#!/usr/bin/env python3
# ==============================================================================
# Serveur Web & API SQLite — Cave à Vin (Climadiff)
# ==============================================================================
# Exposé uniquement en interne sur 0.0.0.0:8097 via HA Ingress (0 port LAN).
#
# Fonctionnalités principales :
#   - Base SQLite locale persistante (/data/cave.db) + photos (/data/photos)
#   - Plan physique pré-configuré pour l'armoire Climadiff 6 niveaux (C1..C6)
#   - Scan photo d'étiquette & sommelier IA via Home Assistant `ai_task`
#   - Scan code-barres EAN (base locale + Open Food Facts)
#   - Suivi physique Température / Humidité / Point de rosée / Porte
#   - Export CSV / JSON et Import JSON
# ==============================================================================

from __future__ import annotations

import base64
import csv
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
import os
import re
import signal
import sqlite3
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

from PIL import Image, ImageOps

LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = 8097
DATA_DIR = "/data"
DB_PATH = os.path.join(DATA_DIR, "cave.db")
PHOTOS_DIR = os.path.join(DATA_DIR, "photos")
MEDIA_TMP_DIR = "/media/cave_tmp"
OPTIONS_PATH = os.path.join(DATA_DIR, "options.json")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# Limite de taille HTTP POST (12 Mo pour absorber les photos d'étiquettes)
MAX_POST_BYTES = 12 * 1024 * 1024
ENV_POLL_INTERVAL_S = 600
ENV_RETENTION_DAYS = 90
SAFE_PHOTO_RE = re.compile(r"^[a-f0-9]{32}\.jpg$")
SAFE_ZONE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,16}$")

VALID_COLORS = ("Rouge", "Blanc", "Rosé", "Effervescent", "Moelleux", "Autre")

# Plan initial par défaut de la cave Climadiff :
# - C1..C2 : clayettes hautes en bois adaptées à l'empilage (3 niveaux logiques)
# - C3..C5 : clayettes fil avec fronton bois (2 rangs Avant / Arrière)
# - C6     : fond de cave bas pour bulles, magnums ou caisses
DEFAULT_CLIMADIFF_ZONES: list[tuple[str, str, str, int, int, list[str], str]] = [
    ("C1", "Clayette 1 · Haut (Bois · Empilage)", "bois", 1, 6, ["Avant", "Arrière", "Empilé"], "Clayette bois supérieure"),
    ("C2", "Clayette 2 · Bois (Empilage)", "bois", 2, 6, ["Avant", "Arrière", "Empilé"], "Clayette bois d'empilage"),
    ("C3", "Clayette 3 · Fil (Collerettes)", "fil", 3, 6, ["Avant", "Arrière"], "Clayette fil métallique avec fronton bois"),
    ("C4", "Clayette 4 · Fil", "fil", 4, 6, ["Avant", "Arrière"], "Clayette fil métallique avec fronton bois"),
    ("C5", "Clayette 5 · Fil", "fil", 5, 6, ["Avant", "Arrière"], "Clayette fil métallique avec fronton bois"),
    ("C6", "Fond de cave · Bas (Bulles / Magnums)", "fond", 6, 6, ["Sol"], "Niveau bas de la Climadiff"),
]

DB_LOCK = threading.RLock()
STOP_EVENT = threading.Event()


def now_iso() -> str:
    """Horodatage ISO local lisible (Europe/Paris)."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def load_addon_options() -> dict[str, Any]:
    """Charge les options Supervisor depuis /data/options.json avec repli sûr."""
    defaults: dict[str, Any] = {
        "ai_task_entity": "ai_task.google_ai_task",
        "temp_entity": "",
        "humidity_entity": "",
        "door_entity": "",
        "temp_min": 10.0,
        "temp_max": 16.0,
        "humidity_min": 55.0,
        "humidity_max": 80.0,
    }
    try:
        with open(OPTIONS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for k, v in data.items():
                if v is not None:
                    defaults[k] = v
    except Exception:
        pass
    return defaults


def get_supervisor_token() -> str:
    """Récupère le token Supervisor injecté par HA dans l'environnement."""
    tok = os.environ.get("SUPERVISOR_TOKEN", "").strip()
    if tok:
        return tok
    token_file = "/run/s6/container_environment/SUPERVISOR_TOKEN"
    try:
        with open(token_file, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def ha_api_request(
    path: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> tuple[int, Any]:
    """Appelle l'API Home Assistant via le proxy Supervisor interne."""
    token = get_supervisor_token()
    if not token:
        return 0, {"error": "SUPERVISOR_TOKEN absent"}
    url = f"http://supervisor/core/api{path}"
    data = None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return resp.status, {"raw": raw}
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            return err.code, json.loads(raw) if raw else {"error": str(err)}
        except json.JSONDecodeError:
            return err.code, {"error": raw or str(err)}
    except Exception as exc:
        return 0, {"error": str(exc)}


def compute_dew_point(temp_c: float | None, humidity_pct: float | None) -> float | None:
    """Calcule le point de rosée (°C) selon la formule de Magnus-Tetens."""
    if temp_c is None or humidity_pct is None or humidity_pct <= 0:
        return None
    a = 17.625
    b = 243.04
    try:
        gamma = math.log(humidity_pct / 100.0) + (a * temp_c) / (b + temp_c)
        dp = (b * gamma) / (a - gamma)
        return round(dp, 1)
    except (ValueError, ZeroDivisionError):
        return None


def compute_apogee_status(
    apogee_debut: int | None,
    apogee_fin: int | None,
    current_year: int | None = None,
) -> tuple[str, str]:
    """Détermine le statut d'apogée (code interne, libellé français)."""
    y = current_year or datetime.now().year
    if apogee_debut is None and apogee_fin is None:
        return "inconnu", "Non renseignée"
    if apogee_debut is not None and y < apogee_debut:
        return "trop_jeune", f"En garde (dès {apogee_debut})"
    if apogee_fin is not None and y > apogee_fin:
        return "passee", f"Déclin (fin {apogee_fin})"
    if apogee_fin is not None and (apogee_fin - y) <= 1:
        return "a_boire_vite", f"À boire vite (≤ {apogee_fin})"
    if apogee_debut is not None and apogee_fin is not None:
        return "apogee", f"À l'apogée ({apogee_debut}–{apogee_fin})"
    if apogee_debut is not None:
        return "apogee", f"Prête (dès {apogee_debut})"
    return "apogee", f"Prête (jusqu'à {apogee_fin})"


def get_conn() -> sqlite3.Connection:
    """Ouvre une connexion SQLite configurée (WAL + clés étrangères)."""
    conn = sqlite3.connect(DB_PATH, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    """Initialise le schéma SQLite et pré-peuple les 6 zones Climadiff si vide."""
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(PHOTOS_DIR, exist_ok=True)
    os.makedirs(MEDIA_TMP_DIR, exist_ok=True)

    with DB_LOCK:
        conn = get_conn()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS zones (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    shelf_type TEXT NOT NULL DEFAULT 'fil',
                    order_idx INTEGER NOT NULL DEFAULT 1,
                    cols INTEGER NOT NULL DEFAULT 6,
                    rows_json TEXT NOT NULL DEFAULT '["Avant","Arrière"]',
                    notes TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS wines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    domaine TEXT NOT NULL,
                    cuvee TEXT DEFAULT '',
                    appellation TEXT DEFAULT '',
                    region TEXT DEFAULT '',
                    pays TEXT DEFAULT 'France',
                    couleur TEXT NOT NULL DEFAULT 'Rouge',
                    millesime INTEGER,
                    cepages TEXT DEFAULT '',
                    format_cl REAL NOT NULL DEFAULT 75.0,
                    degre_alcool REAL,
                    prix_unitaire REAL,
                    lieu_achat TEXT DEFAULT '',
                    date_achat TEXT DEFAULT '',
                    apogee_debut INTEGER,
                    apogee_fin INTEGER,
                    temp_service_c TEXT DEFAULT '',
                    carafage_min INTEGER DEFAULT 0,
                    accords_mets TEXT DEFAULT '',
                    ean TEXT DEFAULT '',
                    photo_file TEXT DEFAULT '',
                    notes_perso TEXT DEFAULT '',
                    favori INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bottles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    wine_id INTEGER NOT NULL REFERENCES wines(id) ON DELETE CASCADE,
                    status TEXT NOT NULL DEFAULT 'in_stock',
                    zone_id TEXT REFERENCES zones(id) ON DELETE SET NULL,
                    row_idx INTEGER,
                    col_idx INTEGER,
                    added_at TEXT NOT NULL,
                    consumed_at TEXT DEFAULT '',
                    tasting_rating INTEGER,
                    tasting_notes TEXT DEFAULT '',
                    tasting_with TEXT DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_bottles_wine ON bottles(wine_id);
                CREATE INDEX IF NOT EXISTS idx_bottles_slot ON bottles(status, zone_id, row_idx, col_idx);

                CREATE TABLE IF NOT EXISTS env_readings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    temp_c REAL,
                    humidity_pct REAL,
                    dew_point_c REAL,
                    door_open INTEGER
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

            # Pré-peuplement Climadiff uniquement si la table zones est vide
            count_zones = conn.execute("SELECT COUNT(*) FROM zones").fetchone()[0]
            if count_zones == 0:
                for zid, name, stype, order_idx, cols, rows_list, notes in DEFAULT_CLIMADIFF_ZONES:
                    conn.execute(
                        "INSERT INTO zones (id, name, shelf_type, order_idx, cols, rows_json, notes) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (zid, name, stype, order_idx, cols, json.dumps(rows_list, ensure_ascii=False), notes),
                    )

            # Initialisation des clés settings depuis options.json si absentes
            opts = load_addon_options()
            for key in (
                "ai_task_entity",
                "temp_entity",
                "humidity_entity",
                "door_entity",
                "temp_min",
                "temp_max",
                "humidity_min",
                "humidity_max",
            ):
                existing = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?)",
                        (key, str(opts.get(key, ""))),
                    )
            conn.commit()
        finally:
            conn.close()


def get_settings_dict(conn: sqlite3.Connection) -> dict[str, Any]:
    """Lit les réglages actifs depuis SQLite (avec types numériques convertis)."""
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    raw = {r["key"]: r["value"] for r in rows}
    opts = load_addon_options()

    def _flt(k: str, default: float) -> float:
        try:
            return float(raw.get(k, opts.get(k, default)))
        except (TypeError, ValueError):
            return default

    return {
        "ai_task_entity": (raw.get("ai_task_entity") or opts.get("ai_task_entity") or "ai_task.google_ai_task").strip(),
        "temp_entity": (raw.get("temp_entity") or "").strip(),
        "humidity_entity": (raw.get("humidity_entity") or "").strip(),
        "door_entity": (raw.get("door_entity") or "").strip(),
        "temp_min": _flt("temp_min", 10.0),
        "temp_max": _flt("temp_max", 16.0),
        "humidity_min": _flt("humidity_min", 55.0),
        "humidity_max": _flt("humidity_max", 80.0),
    }


def to_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        if isinstance(val, str):
            val = val.replace(",", ".").strip()
        return float(val)
    except (TypeError, ValueError):
        return None


def normalize_color(val: Any) -> str:
    txt = str(val or "").strip().lower()
    if any(k in txt for k in ("rouge", "red")):
        return "Rouge"
    if any(k in txt for k in ("blanc", "white")):
        return "Blanc"
    if any(k in txt for k in ("rosé", "rose")):
        return "Rosé"
    if any(k in txt for k in ("champagne", "effervescent", "crémant", "cremant", "bulle", "prosecco", "cava", "sparkling")):
        return "Effervescent"
    if any(k in txt for k in ("moelleux", "liquoreux", "doux", "sauternes", "sweet")):
        return "Moelleux"
    return "Rouge" if txt == "" else ("Autre" if val not in VALID_COLORS else str(val))


def format_slot_label(zones_map: dict[str, dict[str, Any]], zone_id: str | None, row_idx: int | None, col_idx: int | None) -> str:
    """Formate l'emplacement physique lisible d'une bouteille (ex: C3 · Avant · 4)."""
    if not zone_id:
        return "Non rangée"
    z = zones_map.get(zone_id)
    if not z:
        return f"{zone_id}"
    rows_labels = z["rows"]
    row_name = rows_labels[row_idx] if (row_idx is not None and 0 <= row_idx < len(rows_labels)) else f"Rang {(row_idx or 0) + 1}"
    col_part = f" · #{(col_idx or 0) + 1}" if col_idx is not None else ""
    return f"{zone_id} · {row_name}{col_part}"


def load_zones_list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM zones ORDER BY order_idx ASC, id ASC").fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            rnames = json.loads(r["rows_json"])
            if not isinstance(rnames, list) or not rnames:
                rnames = ["Avant"]
        except Exception:
            rnames = ["Avant"]
        out.append(
            {
                "id": r["id"],
                "name": r["name"],
                "shelf_type": r["shelf_type"],
                "order_idx": r["order_idx"],
                "cols": r["cols"],
                "rows": [str(x) for x in rnames],
                "capacity": int(r["cols"]) * len(rnames),
                "notes": r["notes"] or "",
            }
        )
    return out


def find_free_slots_in_zone(conn: sqlite3.Connection, zone_id: str, needed: int) -> list[tuple[int, int]]:
    """Trouve jusqu'à `needed` emplacements libres dans une zone donnée."""
    z = conn.execute("SELECT cols, rows_json FROM zones WHERE id = ?", (zone_id,)).fetchone()
    if not z:
        return []
    try:
        rows_labels = json.loads(z["rows_json"])
    except Exception:
        rows_labels = ["Avant"]
    cols = int(z["cols"])
    occupied = {
        (r["row_idx"], r["col_idx"])
        for r in conn.execute(
            "SELECT row_idx, col_idx FROM bottles WHERE status = 'in_stock' AND zone_id = ? AND row_idx IS NOT NULL AND col_idx IS NOT NULL",
            (zone_id,),
        ).fetchall()
    }
    free: list[tuple[int, int]] = []
    for r_idx in range(len(rows_labels)):
        for c_idx in range(cols):
            if (r_idx, c_idx) not in occupied:
                free.append((r_idx, c_idx))
                if len(free) >= needed:
                    return free
    return free


def build_wines_payload(
    conn: sqlite3.Connection,
    q: str = "",
    couleur: str = "",
    region: str = "",
    apogee_filter: str = "",
    status_filter: str = "in_stock",
    sort_by: str = "recent",
) -> list[dict[str, Any]]:
    """Construit la liste enrichie des vins avec bouteilles, apogée et notes moyennes."""
    zones_list = load_zones_list(conn)
    zones_map = {z["id"]: z for z in zones_list}
    wines_rows = conn.execute("SELECT * FROM wines").fetchall()
    bottles_rows = conn.execute("SELECT * FROM bottles ORDER BY id ASC").fetchall()

    by_wine: dict[int, list[sqlite3.Row]] = {}
    for b in bottles_rows:
        by_wine.setdefault(int(b["wine_id"]), []).append(b)

    ql = q.strip().lower()
    cl = couleur.strip().lower()
    rl = region.strip().lower()
    af = apogee_filter.strip().lower()
    sf = status_filter.strip().lower() or "in_stock"

    current_year = datetime.now().year
    results: list[dict[str, Any]] = []

    for w in wines_rows:
        wid = int(w["id"])
        all_b = by_wine.get(wid, [])
        in_stock_b = [b for b in all_b if b["status"] == "in_stock"]
        consumed_b = [b for b in all_b if b["status"] in ("consumed", "gifted")]

        if sf == "in_stock" and len(in_stock_b) == 0:
            continue
        if sf == "consumed" and len(consumed_b) == 0:
            continue

        if cl and (w["couleur"] or "").lower() != cl:
            continue
        if rl and rl not in (w["region"] or "").lower():
            continue

        ap_code, ap_label = compute_apogee_status(w["apogee_debut"], w["apogee_fin"], current_year)
        if af:
            if af == "ready" and ap_code not in ("apogee", "a_boire_vite"):
                continue
            elif af != "ready" and ap_code != af:
                continue

        if ql:
            haystack = " ".join(
                str(x or "")
                for x in (
                    w["domaine"],
                    w["cuvee"],
                    w["appellation"],
                    w["region"],
                    w["pays"],
                    w["cepages"],
                    w["millesime"],
                    w["accords_mets"],
                    w["notes_perso"],
                    w["ean"],
                )
            ).lower()
            if ql not in haystack:
                continue

        ratings = [int(b["tasting_rating"]) for b in consumed_b if b["tasting_rating"] is not None]
        avg_rating = round(sum(ratings) / len(ratings), 1) if ratings else None

        active_bottles = []
        slots_labels: list[str] = []
        for b in in_stock_b:
            lbl = format_slot_label(zones_map, b["zone_id"], b["row_idx"], b["col_idx"])
            slots_labels.append(lbl)
            active_bottles.append(
                {
                    "id": b["id"],
                    "zone_id": b["zone_id"],
                    "row_idx": b["row_idx"],
                    "col_idx": b["col_idx"],
                    "slot_label": lbl,
                    "added_at": b["added_at"],
                }
            )

        wine_dict = dict(w)
        wine_dict.update(
            {
                "qty_in_stock": len(in_stock_b),
                "qty_consumed": len(consumed_b),
                "avg_rating": avg_rating,
                "apogee_status": ap_code,
                "apogee_label": ap_label,
                "bottles": active_bottles,
                "slots_labels": slots_labels,
            }
        )
        results.append(wine_dict)

    if sort_by == "millesime_asc":
        results.sort(key=lambda x: (x["millesime"] is None, x["millesime"] or 9999, x["domaine"].lower()))
    elif sort_by == "millesime_desc":
        results.sort(key=lambda x: (x["millesime"] is None, -(x["millesime"] or 0), x["domaine"].lower()))
    elif sort_by == "apogee":
        prio = {"a_boire_vite": 0, "apogee": 1, "passee": 2, "trop_jeune": 3, "inconnu": 4}
        results.sort(key=lambda x: (prio.get(x["apogee_status"], 9), x["apogee_fin"] or 9999, x["domaine"].lower()))
    elif sort_by == "prix_desc":
        results.sort(key=lambda x: -(x["prix_unitaire"] or 0.0))
    elif sort_by == "nom":
        results.sort(key=lambda x: (x["domaine"].lower(), x["millesime"] or 9999))
    else:
        results.sort(key=lambda x: x["updated_at"], reverse=True)

    return results


def read_live_ha_env(settings: dict[str, Any]) -> dict[str, Any]:
    """Interroge HA pour récupérer les états temps réel des sondes T°/HR/porte configurées."""
    temp_eid = settings.get("temp_entity", "")
    hum_eid = settings.get("humidity_entity", "")
    door_eid = settings.get("door_entity", "")

    temp_c: float | None = None
    humidity_pct: float | None = None
    door_open: bool | None = None
    temp_unit = "°C"

    if temp_eid:
        code, st = ha_api_request(f"/states/{urllib.parse.quote(temp_eid)}", timeout=2.5)
        if code == 200 and isinstance(st, dict):
            val = to_float(st.get("state"))
            if val is not None:
                temp_c = round(val, 1)
            attrs = st.get("attributes") or {}
            if attrs.get("unit_of_measurement"):
                temp_unit = str(attrs["unit_of_measurement"])

    if hum_eid:
        code, st = ha_api_request(f"/states/{urllib.parse.quote(hum_eid)}", timeout=2.5)
        if code == 200 and isinstance(st, dict):
            val = to_float(st.get("state"))
            if val is not None:
                humidity_pct = round(val, 1)

    if door_eid:
        code, st = ha_api_request(f"/states/{urllib.parse.quote(door_eid)}", timeout=2.5)
        if code == 200 and isinstance(st, dict):
            s = str(st.get("state", "")).lower()
            if s in ("on", "open", "true"):
                door_open = True
            elif s in ("off", "closed", "false"):
                door_open = False

    dew = compute_dew_point(temp_c, humidity_pct)
    configured = bool(temp_eid or hum_eid or door_eid)
    alerts: list[str] = []
    if temp_c is not None:
        if temp_c < settings["temp_min"]:
            alerts.append(f"Température basse ({temp_c} °C < {settings['temp_min']} °C)")
        elif temp_c > settings["temp_max"]:
            alerts.append(f"Température élevée ({temp_c} °C > {settings['temp_max']} °C)")
    if humidity_pct is not None:
        if humidity_pct < settings["humidity_min"]:
            alerts.append(f"Humidité basse ({humidity_pct} % < {settings['humidity_min']} %)")
        elif humidity_pct > settings["humidity_max"]:
            alerts.append(f"Humidité élevée ({humidity_pct} % > {settings['humidity_max']} %)")
    if door_open is True:
        alerts.append("Porte ouverte")

    return {
        "configured": configured,
        "temp_entity": temp_eid,
        "humidity_entity": hum_eid,
        "door_entity": door_eid,
        "temp_c": temp_c,
        "temp_unit": temp_unit,
        "humidity_pct": humidity_pct,
        "dew_point_c": dew,
        "door_open": door_open,
        "alerts": alerts,
        "alert_active": len(alerts) > 0,
    }


def build_status_payload(include_live_env: bool = True) -> dict[str, Any]:
    """Construit l'état synthétique JSON pour HA (`sensor.cave_a_vin_statut`) et Matrix."""
    with DB_LOCK:
        conn = get_conn()
        try:
            settings = get_settings_dict(conn)
            zones = load_zones_list(conn)
            wines = build_wines_payload(conn, status_filter="in_stock", sort_by="apogee")
            last_row = conn.execute(
                """
                SELECT b.consumed_at, b.tasting_rating, w.domaine, w.cuvee, w.millesime, w.couleur
                FROM bottles b
                JOIN wines w ON w.id = b.wine_id
                WHERE b.status IN ('consumed', 'gifted')
                ORDER BY b.consumed_at DESC, b.id DESC
                LIMIT 1
                """
            ).fetchone()
            env_last = conn.execute(
                "SELECT ts, temp_c, humidity_pct, dew_point_c, door_open FROM env_readings ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()

    by_color: dict[str, int] = {c: 0 for c in VALID_COLORS}
    apogee_counts = {"a_boire_vite": 0, "apogee": 0, "trop_jeune": 0, "passee": 0, "inconnu": 0}
    total_bottles = 0
    total_value = 0.0
    placed_bottles = 0
    top_drink_soon: list[dict[str, Any]] = []

    for w in wines:
        qty = int(w["qty_in_stock"])
        total_bottles += qty
        c = w["couleur"] if w["couleur"] in by_color else "Autre"
        by_color[c] += qty
        if w["prix_unitaire"]:
            total_value += float(w["prix_unitaire"]) * qty
        ap = w["apogee_status"]
        apogee_counts[ap] = apogee_counts.get(ap, 0) + qty
        for b in w["bottles"]:
            if b["zone_id"]:
                placed_bottles += 1
        if ap in ("a_boire_vite", "apogee", "passee") and len(top_drink_soon) < 5:
            top_drink_soon.append(
                {
                    "id": w["id"],
                    "nom": f"{w['domaine']} {w['cuvee']}".strip(),
                    "millesime": w["millesime"],
                    "couleur": w["couleur"],
                    "qty": qty,
                    "apogee_label": w["apogee_label"],
                    "slots": w["slots_labels"][:3],
                }
            )

    capacity_total = sum(z["capacity"] for z in zones)
    if include_live_env and (settings.get("temp_entity") or settings.get("humidity_entity") or settings.get("door_entity")):
        env_info = read_live_ha_env(settings)
    else:
        env_info = {
            "configured": False,
            "temp_entity": settings.get("temp_entity", ""),
            "humidity_entity": settings.get("humidity_entity", ""),
            "door_entity": settings.get("door_entity", ""),
            "temp_c": env_last["temp_c"] if env_last else None,
            "humidity_pct": env_last["humidity_pct"] if env_last else None,
            "dew_point_c": env_last["dew_point_c"] if env_last else None,
            "door_open": bool(env_last["door_open"]) if (env_last and env_last["door_open"] is not None) else None,
            "alerts": [],
            "alert_active": False,
        }

    last_opened = None
    if last_row:
        last_opened = {
            "nom": f"{last_row['domaine']} {last_row['cuvee'] or ''}".strip(),
            "millesime": last_row["millesime"],
            "couleur": last_row["couleur"],
            "consumed_at": last_row["consumed_at"],
            "rating": last_row["tasting_rating"],
        }

    return {
        "status": "online",
        "total_bottles": total_bottles,
        "total_refs": len(wines),
        "total_value_eur": round(total_value, 2),
        "by_color": by_color,
        "apogee_counts": apogee_counts,
        "drink_soon_count": apogee_counts["a_boire_vite"] + apogee_counts["passee"],
        "peak_count": apogee_counts["apogee"],
        "capacity_total": capacity_total,
        "capacity_used": placed_bottles,
        "last_opened": last_opened,
        "top_drink_soon": top_drink_soon,
        "env": env_info,
    }


def extract_ai_task_data(resp_json: Any) -> dict[str, Any]:
    """Extrait le dictionnaire structuré retourné par `ai_task.generate_data?return_response`."""
    if not isinstance(resp_json, dict):
        return {}
    # HA >= 2024.x avec ?return_response renvoie {"changed_states": [...], "service_response": {"data": ...}}
    sr = resp_json.get("service_response")
    if isinstance(sr, dict):
        data = sr.get("data", sr)
        if isinstance(data, dict):
            return data
        if isinstance(data, str):
            try:
                return json.loads(data)
            except Exception:
                return {"raw_text": data}
    data = resp_json.get("data")
    if isinstance(data, dict):
        return data
    if isinstance(data, str):
        try:
            return json.loads(data)
        except Exception:
            return {"raw_text": data}
    return resp_json


def call_ai_task(
    entity_id: str,
    task_name: str,
    instructions: str,
    structure: dict[str, Any],
    attachments: list[dict[str, str]] | None = None,
    timeout: float = 35.0,
) -> tuple[bool, dict[str, Any], str]:
    """Exécute `ai_task.generate_data` côté HA et retourne (succès, dict_données, erreur)."""
    payload: dict[str, Any] = {
        "entity_id": entity_id,
        "task_name": task_name,
        "instructions": instructions,
        "structure": structure,
    }
    if attachments:
        payload["attachments"] = attachments

    status, resp = ha_api_request(
        "/services/ai_task/generate_data?return_response",
        method="POST",
        payload=payload,
        timeout=timeout,
    )
    if status < 200 or status >= 300:
        err_msg = resp.get("message") or resp.get("error") or f"HTTP {status}"
        return False, {}, str(err_msg)
    parsed = extract_ai_task_data(resp)
    if not parsed:
        return False, {}, "Réponse AI Task vide"
    return True, parsed, ""


def sync_settings_to_ha(settings: dict[str, Any]) -> None:
    """Pousse les entités/seuils choisis vers les helpers `input_text.cave_*` / `input_number.cave_*`."""
    text_map = {
        "input_text.cave_capteur_temperature": settings.get("temp_entity", ""),
        "input_text.cave_capteur_humidite": settings.get("humidity_entity", ""),
        "input_text.cave_capteur_porte": settings.get("door_entity", ""),
    }
    for eid, val in text_map.items():
        ha_api_request(
            "/services/input_text/set_value",
            method="POST",
            payload={"entity_id": eid, "value": str(val)[:255]},
            timeout=3.0,
        )
    num_map = {
        "input_number.cave_temp_min": settings.get("temp_min", 10.0),
        "input_number.cave_temp_max": settings.get("temp_max", 16.0),
        "input_number.cave_humidite_min": settings.get("humidity_min", 55.0),
        "input_number.cave_humidite_max": settings.get("humidity_max", 80.0),
    }
    for eid, val in num_map.items():
        ha_api_request(
            "/services/input_number/set_value",
            method="POST",
            payload={"entity_id": eid, "value": float(val)},
            timeout=3.0,
        )


def env_polling_loop() -> None:
    """Thread de fond : échantillonne les capteurs T°/HR/porte toutes les 10 min."""
    # Petite pause initiale pour laisser Supervisor/HA Core finir de démarrer
    if STOP_EVENT.wait(12.0):
        return
    while not STOP_EVENT.is_set():
        try:
            with DB_LOCK:
                conn = get_conn()
                try:
                    settings = get_settings_dict(conn)
                finally:
                    conn.close()

            if settings.get("temp_entity") or settings.get("humidity_entity") or settings.get("door_entity"):
                live = read_live_ha_env(settings)
                if live["temp_c"] is not None or live["humidity_pct"] is not None:
                    door_int = 1 if live["door_open"] is True else (0 if live["door_open"] is False else None)
                    cutoff = (datetime.now().astimezone() - timedelta(days=ENV_RETENTION_DAYS)).isoformat(timespec="seconds")
                    with DB_LOCK:
                        conn = get_conn()
                        try:
                            conn.execute(
                                "INSERT INTO env_readings (ts, temp_c, humidity_pct, dew_point_c, door_open) VALUES (?, ?, ?, ?, ?)",
                                (now_iso(), live["temp_c"], live["humidity_pct"], live["dew_point_c"], door_int),
                            )
                            conn.execute("DELETE FROM env_readings WHERE ts < ?", (cutoff,))
                            conn.commit()
                        finally:
                            conn.close()
        except Exception:
            pass

        STOP_EVENT.wait(ENV_POLL_INTERVAL_S)


class CaveHandler(BaseHTTPRequestHandler):
    """Gestionnaire HTTP de la Cave à Vin (Ingress + API REST locale)."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Réduit le bruit de log aux erreurs réelles ou démarrages
        pass

    def _send_bytes(self, status: int, content_type: str, body: bytes, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, data: Any) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", raw)

    def _read_json_body(self) -> tuple[bool, dict[str, Any], str]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return False, {}, "Content-Length invalide"
        if length <= 0:
            return True, {}, ""
        if length > MAX_POST_BYTES:
            return False, {}, f"Charge trop volumineuse ({length} octets > {MAX_POST_BYTES})"
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                return False, {}, "Objet JSON attendu"
            return True, parsed, ""
        except Exception as exc:
            return False, {}, f"JSON invalide : {exc}"

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            index_path = os.path.join(STATIC_DIR, "index.html")
            try:
                with open(index_path, "rb") as f:
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", f.read())
            except FileNotFoundError:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Interface introuvable"})
            return

        if path == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "version": "1.0.0"})
            return

        if path == "/api/status":
            self._send_json(HTTPStatus.OK, build_status_payload(include_live_env=True))
            return

        if path.startswith("/photos/"):
            fname = path[len("/photos/"):]
            if not SAFE_PHOTO_RE.match(fname):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Nom de photo invalide"})
                return
            fpath = os.path.join(PHOTOS_DIR, fname)
            if not os.path.isfile(fpath):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Photo introuvable"})
                return
            with open(fpath, "rb") as f:
                self._send_bytes(HTTPStatus.OK, "image/jpeg", f.read(), {"Cache-Control": "public, max-age=86400"})
            return

        if path == "/api/wines":
            with DB_LOCK:
                conn = get_conn()
                try:
                    items = build_wines_payload(
                        conn,
                        q=(qs.get("q", [""])[0]),
                        couleur=(qs.get("couleur", [""])[0]),
                        region=(qs.get("region", [""])[0]),
                        apogee_filter=(qs.get("apogee", [""])[0]),
                        status_filter=(qs.get("status", ["in_stock"])[0]),
                        sort_by=(qs.get("sort", ["recent"])[0]),
                    )
                finally:
                    conn.close()
            self._send_json(HTTPStatus.OK, {"wines": items})
            return

        if path == "/api/zones":
            with DB_LOCK:
                conn = get_conn()
                try:
                    zones = load_zones_list(conn)
                finally:
                    conn.close()
            self._send_json(HTTPStatus.OK, {"zones": zones})
            return

        if path == "/api/plan":
            with DB_LOCK:
                conn = get_conn()
                try:
                    zones = load_zones_list(conn)
                    zones_map = {z["id"]: z for z in zones}
                    rows = conn.execute(
                        """
                        SELECT b.*, w.domaine, w.cuvee, w.appellation, w.region, w.couleur,
                               w.millesime, w.apogee_debut, w.apogee_fin, w.prix_unitaire,
                               w.temp_service_c, w.carafage_min, w.accords_mets, w.photo_file
                        FROM bottles b
                        JOIN wines w ON w.id = b.wine_id
                        WHERE b.status = 'in_stock'
                        ORDER BY b.id ASC
                        """
                    ).fetchall()
                finally:
                    conn.close()

            placed: list[dict[str, Any]] = []
            unplaced: list[dict[str, Any]] = []
            current_year = datetime.now().year
            for r in rows:
                ap_code, ap_label = compute_apogee_status(r["apogee_debut"], r["apogee_fin"], current_year)
                item = {
                    "bottle_id": r["id"],
                    "wine_id": r["wine_id"],
                    "zone_id": r["zone_id"],
                    "row_idx": r["row_idx"],
                    "col_idx": r["col_idx"],
                    "slot_label": format_slot_label(zones_map, r["zone_id"], r["row_idx"], r["col_idx"]),
                    "domaine": r["domaine"],
                    "cuvee": r["cuvee"],
                    "appellation": r["appellation"],
                    "region": r["region"],
                    "couleur": r["couleur"],
                    "millesime": r["millesime"],
                    "apogee_status": ap_code,
                    "apogee_label": ap_label,
                    "prix_unitaire": r["prix_unitaire"],
                    "temp_service_c": r["temp_service_c"],
                    "carafage_min": r["carafage_min"],
                    "accords_mets": r["accords_mets"],
                    "photo_file": r["photo_file"],
                }
                if r["zone_id"] and r["row_idx"] is not None and r["col_idx"] is not None:
                    placed.append(item)
                else:
                    unplaced.append(item)

            self._send_json(HTTPStatus.OK, {"zones": zones, "placed": placed, "unplaced": unplaced})
            return

        if path == "/api/history":
            with DB_LOCK:
                conn = get_conn()
                try:
                    rows = conn.execute(
                        """
                        SELECT b.*, w.domaine, w.cuvee, w.appellation, w.region, w.couleur, w.millesime, w.prix_unitaire
                        FROM bottles b
                        JOIN wines w ON w.id = b.wine_id
                        WHERE b.status IN ('consumed', 'gifted')
                        ORDER BY b.consumed_at DESC, b.id DESC
                        LIMIT 200
                        """
                    ).fetchall()
                finally:
                    conn.close()
            self._send_json(HTTPStatus.OK, {"history": [dict(r) for r in rows]})
            return

        if path == "/api/ha/sensors":
            code, states = ha_api_request("/states", timeout=4.0)
            if code != 200 or not isinstance(states, list):
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": "Impossible de lire les entités Home Assistant"})
                return
            temp_list: list[dict[str, str]] = []
            hum_list: list[dict[str, str]] = []
            door_list: list[dict[str, str]] = []
            for st in states:
                if not isinstance(st, dict):
                    continue
                eid = str(st.get("entity_id", ""))
                attrs = st.get("attributes") or {}
                dc = str(attrs.get("device_class", "")).lower()
                fname = str(attrs.get("friendly_name") or eid)
                val = str(st.get("state", ""))
                unit = str(attrs.get("unit_of_measurement", ""))
                entry = {"entity_id": eid, "name": fname, "state": val, "unit": unit}
                if eid.startswith("sensor.") and (dc == "temperature" or unit in ("°C", "°F")):
                    temp_list.append(entry)
                elif eid.startswith("sensor.") and (dc == "humidity" or (unit == "%" and ("humid" in eid or "hr" in eid or "hygro" in eid or dc == "humidity"))):
                    hum_list.append(entry)
                elif eid.startswith("binary_sensor.") and dc in ("door", "opening", "window", "garage_door", ""):
                    if dc in ("door", "opening", "window") or "porte" in eid or "cave" in eid or "cellier" in eid:
                        door_list.append(entry)
            temp_list.sort(key=lambda x: x["name"].lower())
            hum_list.sort(key=lambda x: x["name"].lower())
            door_list.sort(key=lambda x: x["name"].lower())
            self._send_json(HTTPStatus.OK, {"temperature": temp_list, "humidity": hum_list, "door": door_list})
            return

        if path == "/api/env":
            days = to_int(qs.get("days", ["14"])[0]) or 14
            cutoff = (datetime.now().astimezone() - timedelta(days=days)).isoformat(timespec="seconds")
            with DB_LOCK:
                conn = get_conn()
                try:
                    settings = get_settings_dict(conn)
                    readings = conn.execute(
                        "SELECT ts, temp_c, humidity_pct, dew_point_c, door_open FROM env_readings WHERE ts >= ? ORDER BY id ASC",
                        (cutoff,),
                    ).fetchall()
                finally:
                    conn.close()
            live = read_live_ha_env(settings)
            self._send_json(
                HTTPStatus.OK,
                {
                    "settings": settings,
                    "live": live,
                    "readings": [dict(r) for r in readings],
                },
            )
            return

        if path == "/api/export/csv":
            with DB_LOCK:
                conn = get_conn()
                try:
                    wines = build_wines_payload(conn, status_filter="all", sort_by="nom")
                finally:
                    conn.close()
            buf = io.StringIO()
            writer = csv.writer(buf, delimiter=";")
            writer.writerow(
                [
                    "ID",
                    "Domaine",
                    "Cuvée",
                    "Millésime",
                    "Couleur",
                    "Appellation",
                    "Région",
                    "Pays",
                    "Cépages",
                    "Format (cl)",
                    "Degré (%)",
                    "Quantité en stock",
                    "Emplacements",
                    "Prix unitaire (€)",
                    "Lieu achat",
                    "Date achat",
                    "Apogée début",
                    "Apogée fin",
                    "Statut apogée",
                    "T° service",
                    "Carafage (min)",
                    "Accords mets",
                    "EAN",
                    "Notes",
                ]
            )
            for w in wines:
                writer.writerow(
                    [
                        w["id"],
                        w["domaine"],
                        w["cuvee"],
                        w["millesime"] or "",
                        w["couleur"],
                        w["appellation"],
                        w["region"],
                        w["pays"],
                        w["cepages"],
                        w["format_cl"],
                        w["degre_alcool"] or "",
                        w["qty_in_stock"],
                        " | ".join(w["slots_labels"]),
                        w["prix_unitaire"] or "",
                        w["lieu_achat"],
                        w["date_achat"],
                        w["apogee_debut"] or "",
                        w["apogee_fin"] or "",
                        w["apogee_label"],
                        w["temp_service_c"],
                        w["carafage_min"] or 0,
                        w["accords_mets"],
                        w["ean"],
                        w["notes_perso"],
                    ]
                )
            csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK,
                "text/csv; charset=utf-8",
                csv_bytes,
                {"Content-Disposition": 'attachment; filename="cave_a_vin_export.csv"'},
            )
            return

        if path == "/api/export/json":
            with DB_LOCK:
                conn = get_conn()
                try:
                    zones = [dict(r) for r in conn.execute("SELECT * FROM zones ORDER BY order_idx ASC").fetchall()]
                    wines = [dict(r) for r in conn.execute("SELECT * FROM wines ORDER BY id ASC").fetchall()]
                    bottles = [dict(r) for r in conn.execute("SELECT * FROM bottles ORDER BY id ASC").fetchall()]
                    settings = get_settings_dict(conn)
                finally:
                    conn.close()
            payload = {
                "exported_at": now_iso(),
                "version": "1.0.0",
                "zones": zones,
                "wines": wines,
                "bottles": bottles,
                "settings": settings,
            }
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK,
                "application/json; charset=utf-8",
                raw,
                {"Content-Disposition": 'attachment; filename="cave_a_vin_backup.json"'},
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Route inconnue : {path}"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        ok, body, err = self._read_json_body()
        if not ok:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": err})
            return

        # 1. Création d'un vin + N bouteilles
        if path == "/api/wines":
            domaine = str(body.get("domaine") or "").strip()
            if not domaine:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Le champ 'domaine' est obligatoire"})
                return
            qty = max(1, min(60, to_int(body.get("qty")) or 1))
            auto_zone_id = (body.get("auto_zone_id") or "").strip() or None
            explicit_slots = body.get("slots") if isinstance(body.get("slots"), list) else []
            ts = now_iso()

            with DB_LOCK:
                conn = get_conn()
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO wines (
                            domaine, cuvee, appellation, region, pays, couleur, millesime,
                            cepages, format_cl, degre_alcool, prix_unitaire, lieu_achat, date_achat,
                            apogee_debut, apogee_fin, temp_service_c, carafage_min, accords_mets,
                            ean, photo_file, notes_perso, favori, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            domaine,
                            str(body.get("cuvee") or "").strip(),
                            str(body.get("appellation") or "").strip(),
                            str(body.get("region") or "").strip(),
                            str(body.get("pays") or "France").strip(),
                            normalize_color(body.get("couleur")),
                            to_int(body.get("millesime")),
                            str(body.get("cepages") or "").strip(),
                            to_float(body.get("format_cl")) or 75.0,
                            to_float(body.get("degre_alcool")),
                            to_float(body.get("prix_unitaire")),
                            str(body.get("lieu_achat") or "").strip(),
                            str(body.get("date_achat") or "").strip(),
                            to_int(body.get("apogee_debut")),
                            to_int(body.get("apogee_fin")),
                            str(body.get("temp_service_c") or "").strip(),
                            to_int(body.get("carafage_min")) or 0,
                            str(body.get("accords_mets") or "").strip(),
                            str(body.get("ean") or "").strip(),
                            str(body.get("photo_file") or "").strip(),
                            str(body.get("notes_perso") or "").strip(),
                            1 if body.get("favori") else 0,
                            ts,
                            ts,
                        ),
                    )
                    wine_id = int(cur.lastrowid)

                    slots_to_use: list[tuple[str | None, int | None, int | None]] = []
                    for sl in explicit_slots[:qty]:
                        if isinstance(sl, dict) and sl.get("zone_id") and sl.get("row_idx") is not None and sl.get("col_idx") is not None:
                            zid = str(sl["zone_id"])
                            r_idx = int(sl["row_idx"])
                            c_idx = int(sl["col_idx"])
                            occ = conn.execute(
                                "SELECT id FROM bottles WHERE status='in_stock' AND zone_id=? AND row_idx=? AND col_idx=?",
                                (zid, r_idx, c_idx),
                            ).fetchone()
                            if occ is None:
                                slots_to_use.append((zid, r_idx, c_idx))
                    if not slots_to_use and auto_zone_id:
                        free = find_free_slots_in_zone(conn, auto_zone_id, qty)
                        slots_to_use = [(auto_zone_id, r, c) for r, c in free]

                    for idx in range(qty):
                        zid, r_idx, c_idx = slots_to_use[idx] if idx < len(slots_to_use) else (None, None, None)
                        conn.execute(
                            "INSERT INTO bottles (wine_id, status, zone_id, row_idx, col_idx, added_at) VALUES (?, 'in_stock', ?, ?, ?, ?)",
                            (wine_id, zid, r_idx, c_idx, ts),
                        )
                    conn.commit()
                    created = [w for w in build_wines_payload(conn, status_filter="all") if w["id"] == wine_id][0]
                finally:
                    conn.close()
            self._send_json(HTTPStatus.CREATED, {"ok": True, "wine": created})
            return

        # 2. Ajouter N bouteilles à un vin existant
        m_add = re.match(r"^/api/wines/(\d+)/add_bottles$", path)
        if m_add:
            wine_id = int(m_add.group(1))
            qty = max(1, min(60, to_int(body.get("qty")) or 1))
            auto_zone_id = (body.get("auto_zone_id") or "").strip() or None
            ts = now_iso()
            with DB_LOCK:
                conn = get_conn()
                try:
                    w = conn.execute("SELECT id FROM wines WHERE id = ?", (wine_id,)).fetchone()
                    if not w:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Vin introuvable"})
                        return
                    free = find_free_slots_in_zone(conn, auto_zone_id, qty) if auto_zone_id else []
                    for i in range(qty):
                        zid, r_idx, c_idx = (auto_zone_id, free[i][0], free[i][1]) if i < len(free) else (None, None, None)
                        conn.execute(
                            "INSERT INTO bottles (wine_id, status, zone_id, row_idx, col_idx, added_at) VALUES (?, 'in_stock', ?, ?, ?, ?)",
                            (wine_id, zid, r_idx, c_idx, ts),
                        )
                    conn.execute("UPDATE wines SET updated_at = ? WHERE id = ?", (ts, wine_id))
                    conn.commit()
                finally:
                    conn.close()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        # 3. Déplacer / échanger une bouteille sur le plan Climadiff
        m_move = re.match(r"^/api/bottles/(\d+)/move$", path)
        if m_move:
            bottle_id = int(m_move.group(1))
            target_zone = body.get("zone_id")
            target_row = to_int(body.get("row_idx"))
            target_col = to_int(body.get("col_idx"))
            allow_swap = bool(body.get("swap", False))

            with DB_LOCK:
                conn = get_conn()
                try:
                    b = conn.execute("SELECT * FROM bottles WHERE id = ? AND status = 'in_stock'", (bottle_id,)).fetchone()
                    if not b:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Bouteille en stock introuvable"})
                        return

                    if not target_zone:
                        conn.execute(
                            "UPDATE bottles SET zone_id = NULL, row_idx = NULL, col_idx = NULL WHERE id = ?",
                            (bottle_id,),
                        )
                        conn.commit()
                        self._send_json(HTTPStatus.OK, {"ok": True})
                        return

                    z = conn.execute("SELECT * FROM zones WHERE id = ?", (str(target_zone),)).fetchone()
                    if not z or target_row is None or target_col is None:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Emplacement cible invalide"})
                        return
                    rows_labels = json.loads(z["rows_json"])
                    if not (0 <= target_row < len(rows_labels) and 0 <= target_col < int(z["cols"])):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Coordonnées hors limites de la clayette"})
                        return

                    occ = conn.execute(
                        "SELECT * FROM bottles WHERE status='in_stock' AND zone_id=? AND row_idx=? AND col_idx=? AND id != ?",
                        (str(target_zone), target_row, target_col, bottle_id),
                    ).fetchone()
                    if occ:
                        if not allow_swap:
                            self._send_json(HTTPStatus.CONFLICT, {"error": "Emplacement déjà occupé"})
                            return
                        conn.execute(
                            "UPDATE bottles SET zone_id=?, row_idx=?, col_idx=? WHERE id=?",
                            (b["zone_id"], b["row_idx"], b["col_idx"], occ["id"]),
                        )

                    conn.execute(
                        "UPDATE bottles SET zone_id=?, row_idx=?, col_idx=? WHERE id=?",
                        (str(target_zone), target_row, target_col, bottle_id),
                    )
                    conn.execute("UPDATE wines SET updated_at = ? WHERE id = ?", (now_iso(), b["wine_id"]))
                    conn.commit()
                finally:
                    conn.close()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        # 4. Consommer ou offrir une bouteille
        m_consume = re.match(r"^/api/bottles/(\d+)/consume$", path)
        if m_consume:
            bottle_id = int(m_consume.group(1))
            action = str(body.get("action") or "consumed").strip()
            if action not in ("consumed", "gifted"):
                action = "consumed"
            rating = to_int(body.get("tasting_rating"))
            if rating is not None:
                rating = max(1, min(5, rating))
            notes = str(body.get("tasting_notes") or "").strip()
            with_who = str(body.get("tasting_with") or "").strip()
            ts = now_iso()

            with DB_LOCK:
                conn = get_conn()
                try:
                    b = conn.execute("SELECT * FROM bottles WHERE id = ? AND status = 'in_stock'", (bottle_id,)).fetchone()
                    if not b:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Bouteille en stock introuvable"})
                        return
                    conn.execute(
                        """
                        UPDATE bottles
                        SET status = ?, zone_id = NULL, row_idx = NULL, col_idx = NULL,
                            consumed_at = ?, tasting_rating = ?, tasting_notes = ?, tasting_with = ?
                        WHERE id = ?
                        """,
                        (action, ts, rating, notes, with_who, bottle_id),
                    )
                    conn.execute("UPDATE wines SET updated_at = ? WHERE id = ?", (ts, b["wine_id"]))
                    conn.commit()
                finally:
                    conn.close()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        # 5. Gestion des zones / clayettes
        if path == "/api/zones":
            zid = str(body.get("id") or "").strip().upper()
            name = str(body.get("name") or "").strip()
            shelf_type = str(body.get("shelf_type") or "fil").strip()
            cols = max(1, min(20, to_int(body.get("cols")) or 6))
            rows_list = body.get("rows") if isinstance(body.get("rows"), list) else ["Avant", "Arrière"]
            rows_clean = [str(x).strip() for x in rows_list if str(x).strip()] or ["Avant"]
            order_idx = to_int(body.get("order_idx")) or 99
            notes = str(body.get("notes") or "").strip()

            if not zid or not SAFE_ZONE_ID_RE.match(zid) or not name:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "ID (alphanumérique court) et nom requis"})
                return
            with DB_LOCK:
                conn = get_conn()
                try:
                    existing = conn.execute("SELECT id FROM zones WHERE id = ?", (zid,)).fetchone()
                    if existing:
                        self._send_json(HTTPStatus.CONFLICT, {"error": f"La zone {zid} existe déjà"})
                        return
                    conn.execute(
                        "INSERT INTO zones (id, name, shelf_type, order_idx, cols, rows_json, notes) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (zid, name, shelf_type, order_idx, cols, json.dumps(rows_clean, ensure_ascii=False), notes),
                    )
                    conn.commit()
                finally:
                    conn.close()
            self._send_json(HTTPStatus.CREATED, {"ok": True})
            return

        # 6. Scan photo d'étiquette via Google AI Task
        if path == "/api/scan/label":
            img_b64 = str(body.get("image_base64") or "").strip()
            if not img_b64:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Image manquante"})
                return
            if "," in img_b64 and img_b64.startswith("data:"):
                img_b64 = img_b64.split(",", 1)[1]
            try:
                raw_bytes = base64.b64decode(img_b64, validate=True)
            except Exception:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Encodage base64 invalide"})
                return

            uid = uuid.uuid4().hex
            photo_name = f"{uid}.jpg"
            photo_path = os.path.join(PHOTOS_DIR, photo_name)
            tmp_media_path = os.path.join(MEDIA_TMP_DIR, photo_name)

            try:
                with Image.open(io.BytesIO(raw_bytes)) as im:
                    im = ImageOps.exif_transpose(im).convert("RGB")
                    # Image envoyée à l'IA (1280 px max, nette pour lire les millésimes/petits textes)
                    ai_im = im.copy()
                    ai_im.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
                    os.makedirs(MEDIA_TMP_DIR, exist_ok=True)
                    ai_im.save(tmp_media_path, format="JPEG", quality=88, optimize=True)
                    os.chmod(tmp_media_path, 0o644)

                    # Vignette conservée dans la cave (600 px max)
                    thumb_im = im.copy()
                    thumb_im.thumbnail((600, 600), Image.Resampling.LANCZOS)
                    os.makedirs(PHOTOS_DIR, exist_ok=True)
                    thumb_im.save(photo_path, format="JPEG", quality=82, optimize=True)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Image illisible : {exc}"})
                return

            with DB_LOCK:
                conn = get_conn()
                try:
                    ai_entity = get_settings_dict(conn)["ai_task_entity"]
                finally:
                    conn.close()

            structure = {
                "domaine": {"description": "Nom du château, domaine ou producteur", "required": True, "selector": {"text": {}}},
                "cuvee": {"description": "Nom de la cuvée si présente sur l'étiquette", "required": False, "selector": {"text": {}}},
                "appellation": {"description": "Appellation AOC/AOP/IGP (ex: Crozes-Hermitage, Saint-Émilion)", "required": False, "selector": {"text": {}}},
                "region": {"description": "Grande région viticole en français (ex: Vallée du Rhône, Bordeaux, Bourgogne, Loire, Alsace, Champagne, Languedoc)", "required": False, "selector": {"text": {}}},
                "pays": {"description": "Pays d'origine en français (défaut France)", "required": False, "selector": {"text": {}}},
                "couleur": {"description": "Une valeur parmi : Rouge, Blanc, Rosé, Effervescent, Moelleux", "required": True, "selector": {"text": {}}},
                "millesime": {"description": "Année du millésime (entier ex: 2020), ou vide si non millésimé", "required": False, "selector": {"text": {}}},
                "cepages": {"description": "Cépages principaux probables séparés par des virgules", "required": False, "selector": {"text": {}}},
                "degre_alcool": {"description": "Degré d'alcool numérique si visible ou estimé (ex: 13.5)", "required": False, "selector": {"text": {}}},
                "apogee_debut": {"description": "Année estimée de début d'apogée (entier)", "required": False, "selector": {"text": {}}},
                "apogee_fin": {"description": "Année estimée de fin d'apogée (entier)", "required": False, "selector": {"text": {}}},
                "temp_service_c": {"description": "Température de service conseillée (ex: 16-18 °C)", "required": False, "selector": {"text": {}}},
                "carafage_min": {"description": "Durée de carafage recommandée en minutes (entier, 0 si inutile)", "required": False, "selector": {"text": {}}},
                "accords_mets": {"description": "3 ou 4 idées d'accords mets-vins en français séparées par des virgules", "required": False, "selector": {"text": {}}},
                "prix_estime": {"description": "Fourchette basse ou prix moyen estimé en euros (nombre uniquement)", "required": False, "selector": {"text": {}}},
                "commentaire_sommelier": {"description": "Brève note œnologique utile en 1 phrase en français", "required": False, "selector": {"text": {}}},
            }
            instructions = (
                "Tu es un sommelier expert. Analyse attentivement cette photo d'étiquette de bouteille de vin "
                "(lis le domaine, la cuvée, l'appellation, le millésime, le degré d'alcool) et complète de manière "
                "fiable les champs structurés en français (région, cépages probables, fenêtre d'apogée réaliste, "
                "température de service, carafage et accords mets-vins). Si une information est illisible et ne peut "
                "être déduite de l'appellation, laisse une chaîne vide."
            )
            try:
                ok_ai, ai_data, ai_err = call_ai_task(
                    ai_entity,
                    "analyse_etiquette_vin",
                    instructions,
                    structure,
                    attachments=[
                        {
                            "media_content_id": f"media-source://media_source/local/cave_tmp/{photo_name}",
                            "media_content_type": "image/jpeg",
                        }
                    ],
                    timeout=40.0,
                )
            finally:
                try:
                    if os.path.exists(tmp_media_path):
                        os.remove(tmp_media_path)
                except OSError:
                    pass

            if not ok_ai:
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": False,
                        "photo_file": photo_name,
                        "error": f"Photo enregistrée, mais analyse IA indisponible : {ai_err}",
                        "data": {},
                    },
                )
                return

            cleaned = {
                "domaine": str(ai_data.get("domaine") or "").strip(),
                "cuvee": str(ai_data.get("cuvee") or "").strip(),
                "appellation": str(ai_data.get("appellation") or "").strip(),
                "region": str(ai_data.get("region") or "").strip(),
                "pays": str(ai_data.get("pays") or "France").strip(),
                "couleur": normalize_color(ai_data.get("couleur")),
                "millesime": to_int(ai_data.get("millesime")),
                "cepages": str(ai_data.get("cepages") or "").strip(),
                "degre_alcool": to_float(ai_data.get("degre_alcool")),
                "apogee_debut": to_int(ai_data.get("apogee_debut")),
                "apogee_fin": to_int(ai_data.get("apogee_fin")),
                "temp_service_c": str(ai_data.get("temp_service_c") or "").strip(),
                "carafage_min": to_int(ai_data.get("carafage_min")) or 0,
                "accords_mets": str(ai_data.get("accords_mets") or "").strip(),
                "prix_unitaire": to_float(ai_data.get("prix_estime")),
                "notes_perso": str(ai_data.get("commentaire_sommelier") or "").strip(),
            }
            self._send_json(HTTPStatus.OK, {"ok": True, "photo_file": photo_name, "data": cleaned})
            return

        # 7. Recherche code-barres EAN (base locale puis Open Food Facts)
        if path == "/api/scan/ean":
            ean = re.sub(r"\D", "", str(body.get("ean") or ""))
            if len(ean) < 8 or len(ean) > 14:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Code-barres EAN invalide (8 à 14 chiffres)"})
                return

            with DB_LOCK:
                conn = get_conn()
                try:
                    local_match = conn.execute("SELECT * FROM wines WHERE ean = ? ORDER BY id DESC LIMIT 1", (ean,)).fetchone()
                finally:
                    conn.close()
            if local_match:
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "source": "local",
                        "data": {
                            "domaine": local_match["domaine"],
                            "cuvee": local_match["cuvee"],
                            "appellation": local_match["appellation"],
                            "region": local_match["region"],
                            "pays": local_match["pays"],
                            "couleur": local_match["couleur"],
                            "millesime": local_match["millesime"],
                            "cepages": local_match["cepages"],
                            "format_cl": local_match["format_cl"],
                            "degre_alcool": local_match["degre_alcool"],
                            "prix_unitaire": local_match["prix_unitaire"],
                            "apogee_debut": local_match["apogee_debut"],
                            "apogee_fin": local_match["apogee_fin"],
                            "temp_service_c": local_match["temp_service_c"],
                            "carafage_min": local_match["carafage_min"],
                            "accords_mets": local_match["accords_mets"],
                            "ean": ean,
                        },
                    },
                )
                return

            # Requête Open Food Facts
            off_url = f"https://world.openfoodfacts.org/api/v2/product/{ean}.json"
            req = urllib.request.Request(off_url, headers={"User-Agent": "HACaveAVin/1.0 (local)"})
            try:
                with urllib.request.urlopen(req, timeout=6.0) as resp:
                    off = json.loads(resp.read().decode("utf-8", errors="replace"))
            except Exception as exc:
                self._send_json(HTTPStatus.OK, {"ok": False, "source": "none", "error": f"Off-line / OpenFoodFacts inaccessible : {exc}", "data": {"ean": ean}})
                return

            if off.get("status") != 1 or not isinstance(off.get("product"), dict):
                self._send_json(HTTPStatus.OK, {"ok": False, "source": "none", "error": "Code-barres inconnu dans Open Food Facts", "data": {"ean": ean}})
                return

            p = off["product"]
            name = str(p.get("product_name_fr") or p.get("product_name") or "").strip()
            brands = str(p.get("brands") or "").strip()
            cats = str(p.get("categories") or "").strip()
            origins = str(p.get("origins") or p.get("countries") or "France").strip()
            abv = to_float(p.get("alcohol_100g") or p.get("alcohol"))
            qty_str = str(p.get("quantity") or "").lower()
            fmt_cl = 75.0
            m_cl = re.search(r"(\d+(?:[.,]\d+)?)\s*(cl|ml|l)\b", qty_str)
            if m_cl:
                v = float(m_cl.group(1).replace(",", "."))
                u = m_cl.group(2)
                fmt_cl = v if u == "cl" else (v / 10.0 if u == "ml" else v * 100.0)

            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "source": "openfoodfacts",
                    "data": {
                        "domaine": brands or name,
                        "cuvee": name if brands and name != brands else "",
                        "appellation": "",
                        "region": "",
                        "pays": origins.split(",")[0].strip() or "France",
                        "couleur": normalize_color(f"{name} {cats}"),
                        "format_cl": round(fmt_cl, 1),
                        "degre_alcool": abv,
                        "ean": ean,
                    },
                },
            )
            return

        # 8. Sommelier IA (uniquement sur le stock réel)
        if path == "/api/sommelier":
            query = str(body.get("query") or "").strip()
            max_results = max(1, min(5, to_int(body.get("max_results")) or 3))
            if not query:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Décris un plat, une occasion ou un critère"})
                return

            with DB_LOCK:
                conn = get_conn()
                try:
                    ai_entity = get_settings_dict(conn)["ai_task_entity"]
                    stock = build_wines_payload(conn, status_filter="in_stock", sort_by="apogee")
                finally:
                    conn.close()

            if not stock:
                msg = "🍾 Ta cave est actuellement vide (0 bouteille en stock). Ajoute tes premières bouteilles dans **Cave à Vin → Ajouter** !"
                self._send_json(HTTPStatus.OK, {"ok": True, "recommendations": [], "markdown": msg, "mode": "empty"})
                return

            stock_by_id = {w["id"]: w for w in stock}
            compact_catalog = [
                {
                    "wine_id": w["id"],
                    "domaine": w["domaine"],
                    "cuvee": w["cuvee"],
                    "millesime": w["millesime"],
                    "couleur": w["couleur"],
                    "appellation": w["appellation"],
                    "region": w["region"],
                    "cepages": w["cepages"],
                    "qty": w["qty_in_stock"],
                    "apogee": w["apogee_label"],
                    "apogee_code": w["apogee_status"],
                    "accords": w["accords_mets"],
                    "emplacements": w["slots_labels"][:4],
                }
                for w in stock[:80]
            ]

            structure = {
                "recommendations": {
                    "description": f"Liste de {max_results} recommandations max parmi les wine_id fournis",
                    "required": True,
                    "selector": {"object": {}},
                },
                "conseil_general": {
                    "description": "Courte phrase de conseil du sommelier en français",
                    "required": True,
                    "selector": {"text": {}},
                },
            }
            instructions = (
                f"Tu es le sommelier personnel du foyer.\n"
                f"Demande : « {query} ».\n"
                f"Voici UNIQUEMENT les vins actuellement en stock dans leur cave Climadiff :\n"
                f"{json.dumps(compact_catalog, ensure_ascii=False)}\n\n"
                f"RÈGLES STRICTES :\n"
                f"1. Retourne `recommendations` comme une liste d'au maximum {max_results} objets JSON ayant les clés : "
                f"`wine_id` (entier présent dans la liste ci-dessus, JAMAIS un autre vin), `raison` (1-2 phrases en français), "
                f"`temp_service` (ex: '16 °C'), `carafage` (ex: '30 min' ou 'Aucun').\n"
                f"2. Privilégie les vins dont `apogee_code` vaut `a_boire_vite` ou `apogee` s'ils s'accordent bien.\n"
                f"3. Réponds uniquement en français."
            )

            ok_ai, ai_data, _ = call_ai_task(ai_entity, "sommelier_cave_maison", instructions, structure, timeout=30.0)
            recs_out: list[dict[str, Any]] = []
            advice = ""

            if ok_ai and isinstance(ai_data, dict):
                advice = str(ai_data.get("conseil_general") or "").strip()
                raw_recs = ai_data.get("recommendations")
                if isinstance(raw_recs, dict):
                    raw_recs = (
                        raw_recs.get("json")
                        or raw_recs.get("items")
                        or raw_recs.get("recommendations")
                        or []
                    )
                if isinstance(raw_recs, str):
                    try:
                        raw_recs = json.loads(raw_recs)
                    except Exception:
                        raw_recs = []
                if isinstance(raw_recs, list):
                    for r in raw_recs:
                        if not isinstance(r, dict):
                            continue
                        wid = to_int(r.get("wine_id"))
                        if wid and wid in stock_by_id:
                            w = stock_by_id[wid]
                            recs_out.append(
                                {
                                    "wine": w,
                                    "raison": str(r.get("raison") or "").strip(),
                                    "temp_service": str(r.get("temp_service") or w["temp_service_c"] or "—").strip(),
                                    "carafage": str(r.get("carafage") or (f"{w['carafage_min']} min" if w["carafage_min"] else "Aucun")).strip(),
                                }
                            )

            # Fallback mots-clés local si l'IA n'a rien renvoyé de exploitable
            mode = "ai"
            if not recs_out:
                mode = "local_fallback"
                tokens = [t for t in re.split(r"\W+", query.lower()) if len(t) >= 2]
                scored: list[tuple[int, dict[str, Any]]] = []
                for w in stock:
                    hay = " ".join(
                        str(x or "")
                        for x in (w["domaine"], w["cuvee"], w["appellation"], w["region"], w["couleur"], w["cepages"], w["accords_mets"], w["millesime"])
                    ).lower()
                    score = sum(3 for t in tokens if t in hay)
                    if w["apogee_status"] == "a_boire_vite":
                        score += 2
                    elif w["apogee_status"] == "apogee":
                        score += 1
                    scored.append((score, w))
                scored.sort(key=lambda pair: -pair[0])
                for sc, w in scored[:max_results]:
                    if sc > 0 or not tokens:
                        recs_out.append(
                            {
                                "wine": w,
                                "raison": f"En stock ({w['qty_in_stock']} btl) — {w['apogee_label']}"
                                + (f" · Accords : {w['accords_mets']}" if w["accords_mets"] else ""),
                                "temp_service": w["temp_service_c"] or "—",
                                "carafage": f"{w['carafage_min']} min" if w["carafage_min"] else "Aucun",
                            }
                        )

            lines = [f"🍷 **Sommelier Cave · « {query} »**"]
            if advice:
                lines.append(f"_{advice}_")
            if not recs_out:
                lines.append("Aucune correspondance directe trouvée dans le stock actuel.")
            else:
                for idx, rec in enumerate(recs_out, 1):
                    w = rec["wine"]
                    title = f"{w['domaine']} {w['cuvee']}".strip()
                    yr = f" {w['millesime']}" if w["millesime"] else ""
                    slots = ", ".join(w["slots_labels"][:2]) if w["slots_labels"] else "Non rangée"
                    lines.append(
                        f"\n**{idx}. {title}{yr}** ({w['couleur']} · {w['qty_in_stock']} btl)\n"
                        f"   📍 `{slots}` · 🌡️ {rec['temp_service']} · ⏳ Carafage : {rec['carafage']}\n"
                        f"   💬 {rec['raison']}"
                    )

            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "mode": mode,
                    "conseil_general": advice,
                    "recommendations": recs_out,
                    "markdown": "\n".join(lines),
                },
            )
            return

        # 9. Import JSON
        if path == "/api/import/json":
            wines_in = body.get("wines")
            if not isinstance(wines_in, list):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Champ 'wines' (liste) manquant"})
                return
            ts = now_iso()
            imported = 0
            with DB_LOCK:
                conn = get_conn()
                try:
                    for item in wines_in:
                        if not isinstance(item, dict) or not str(item.get("domaine") or "").strip():
                            continue
                        cur = conn.execute(
                            """
                            INSERT INTO wines (
                                domaine, cuvee, appellation, region, pays, couleur, millesime,
                                cepages, format_cl, degre_alcool, prix_unitaire, lieu_achat, date_achat,
                                apogee_debut, apogee_fin, temp_service_c, carafage_min, accords_mets,
                                ean, photo_file, notes_perso, favori, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                str(item.get("domaine")).strip(),
                                str(item.get("cuvee") or "").strip(),
                                str(item.get("appellation") or "").strip(),
                                str(item.get("region") or "").strip(),
                                str(item.get("pays") or "France").strip(),
                                normalize_color(item.get("couleur")),
                                to_int(item.get("millesime")),
                                str(item.get("cepages") or "").strip(),
                                to_float(item.get("format_cl")) or 75.0,
                                to_float(item.get("degre_alcool")),
                                to_float(item.get("prix_unitaire")),
                                str(item.get("lieu_achat") or "").strip(),
                                str(item.get("date_achat") or "").strip(),
                                to_int(item.get("apogee_debut")),
                                to_int(item.get("apogee_fin")),
                                str(item.get("temp_service_c") or "").strip(),
                                to_int(item.get("carafage_min")) or 0,
                                str(item.get("accords_mets") or "").strip(),
                                str(item.get("ean") or "").strip(),
                                "",
                                str(item.get("notes_perso") or "").strip(),
                                1 if item.get("favori") else 0,
                                ts,
                                ts,
                            ),
                        )
                        wid = int(cur.lastrowid)
                        qty = max(0, min(60, to_int(item.get("qty_in_stock") or item.get("qty") or 1) or 0))
                        for _ in range(qty):
                            conn.execute(
                                "INSERT INTO bottles (wine_id, status, added_at) VALUES (?, 'in_stock', ?)",
                                (wid, ts),
                            )
                        imported += 1
                    conn.commit()
                finally:
                    conn.close()
            self._send_json(HTTPStatus.OK, {"ok": True, "imported": imported})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Route POST inconnue : {path}"})

    def do_PUT(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        ok, body, err = self._read_json_body()
        if not ok:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": err})
            return

        m_wine = re.match(r"^/api/wines/(\d+)$", path)
        if m_wine:
            wine_id = int(m_wine.group(1))
            domaine = str(body.get("domaine") or "").strip()
            if not domaine:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Le champ 'domaine' est obligatoire"})
                return
            ts = now_iso()
            with DB_LOCK:
                conn = get_conn()
                try:
                    existing = conn.execute("SELECT id FROM wines WHERE id = ?", (wine_id,)).fetchone()
                    if not existing:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Vin introuvable"})
                        return
                    conn.execute(
                        """
                        UPDATE wines SET
                            domaine=?, cuvee=?, appellation=?, region=?, pays=?, couleur=?, millesime=?,
                            cepages=?, format_cl=?, degre_alcool=?, prix_unitaire=?, lieu_achat=?, date_achat=?,
                            apogee_debut=?, apogee_fin=?, temp_service_c=?, carafage_min=?, accords_mets=?,
                            ean=?, photo_file=?, notes_perso=?, favori=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            domaine,
                            str(body.get("cuvee") or "").strip(),
                            str(body.get("appellation") or "").strip(),
                            str(body.get("region") or "").strip(),
                            str(body.get("pays") or "France").strip(),
                            normalize_color(body.get("couleur")),
                            to_int(body.get("millesime")),
                            str(body.get("cepages") or "").strip(),
                            to_float(body.get("format_cl")) or 75.0,
                            to_float(body.get("degre_alcool")),
                            to_float(body.get("prix_unitaire")),
                            str(body.get("lieu_achat") or "").strip(),
                            str(body.get("date_achat") or "").strip(),
                            to_int(body.get("apogee_debut")),
                            to_int(body.get("apogee_fin")),
                            str(body.get("temp_service_c") or "").strip(),
                            to_int(body.get("carafage_min")) or 0,
                            str(body.get("accords_mets") or "").strip(),
                            str(body.get("ean") or "").strip(),
                            str(body.get("photo_file") or "").strip(),
                            str(body.get("notes_perso") or "").strip(),
                            1 if body.get("favori") else 0,
                            ts,
                            wine_id,
                        ),
                    )
                    conn.commit()
                finally:
                    conn.close()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        m_bottle = re.match(r"^/api/bottles/(\d+)$", path)
        if m_bottle:
            bottle_id = int(m_bottle.group(1))
            with DB_LOCK:
                conn = get_conn()
                try:
                    b = conn.execute("SELECT wine_id FROM bottles WHERE id = ?", (bottle_id,)).fetchone()
                    if not b:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Bouteille introuvable"})
                        return
                    conn.execute("DELETE FROM bottles WHERE id = ?", (bottle_id,))
                    conn.execute("UPDATE wines SET updated_at = ? WHERE id = ?", (now_iso(), b["wine_id"]))
                    conn.commit()
                finally:
                    conn.close()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        m_zone = re.match(r"^/api/zones/([A-Za-z0-9_-]{1,16})$", path)
        if m_zone:
            zid = m_zone.group(1)
            name = str(body.get("name") or "").strip()
            shelf_type = str(body.get("shelf_type") or "fil").strip()
            cols = max(1, min(20, to_int(body.get("cols")) or 6))
            rows_list = body.get("rows") if isinstance(body.get("rows"), list) else ["Avant"]
            rows_clean = [str(x).strip() for x in rows_list if str(x).strip()] or ["Avant"]
            order_idx = to_int(body.get("order_idx")) or 1
            notes = str(body.get("notes") or "").strip()
            if not name:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Nom requis"})
                return
            with DB_LOCK:
                conn = get_conn()
                try:
                    existing = conn.execute("SELECT id FROM zones WHERE id = ?", (zid,)).fetchone()
                    if not existing:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Zone introuvable"})
                        return
                    conn.execute(
                        "UPDATE zones SET name=?, shelf_type=?, order_idx=?, cols=?, rows_json=?, notes=? WHERE id=?",
                        (name, shelf_type, order_idx, cols, json.dumps(rows_clean, ensure_ascii=False), notes, zid),
                    )
                    conn.commit()
                finally:
                    conn.close()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if path == "/api/env/config":
            with DB_LOCK:
                conn = get_conn()
                try:
                    updates = {
                        "temp_entity": str(body.get("temp_entity") or "").strip(),
                        "humidity_entity": str(body.get("humidity_entity") or "").strip(),
                        "door_entity": str(body.get("door_entity") or "").strip(),
                        "temp_min": str(to_float(body.get("temp_min")) or 10.0),
                        "temp_max": str(to_float(body.get("temp_max")) or 16.0),
                        "humidity_min": str(to_float(body.get("humidity_min")) or 55.0),
                        "humidity_max": str(to_float(body.get("humidity_max")) or 80.0),
                    }
                    if body.get("ai_task_entity"):
                        updates["ai_task_entity"] = str(body["ai_task_entity"]).strip()
                    for k, v in updates.items():
                        conn.execute(
                            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (k, v),
                        )
                    conn.commit()
                    new_settings = get_settings_dict(conn)
                finally:
                    conn.close()

            # Synchronisation immédiate dans les helpers HA (sans bloquer si HA redémarre)
            threading.Thread(target=sync_settings_to_ha, args=(new_settings,), daemon=True).start()
            live = read_live_ha_env(new_settings)
            self._send_json(HTTPStatus.OK, {"ok": True, "settings": new_settings, "live": live})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Route PUT inconnue : {path}"})

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        m_wine = re.match(r"^/api/wines/(\d+)$", path)
        if m_wine:
            wine_id = int(m_wine.group(1))
            with DB_LOCK:
                conn = get_conn()
                try:
                    w = conn.execute("SELECT photo_file FROM wines WHERE id = ?", (wine_id,)).fetchone()
                    if not w:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Vin introuvable"})
                        return
                    pfile = w["photo_file"]
                    conn.execute("DELETE FROM wines WHERE id = ?", (wine_id,))
                    conn.commit()
                finally:
                    conn.close()
            if pfile and SAFE_PHOTO_RE.match(pfile):
                try:
                    os.remove(os.path.join(PHOTOS_DIR, pfile))
                except OSError:
                    pass
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        m_bottle = re.match(r"^/api/bottles/(\d+)$", path)
        if m_bottle:
            bottle_id = int(m_bottle.group(1))
            with DB_LOCK:
                conn = get_conn()
                try:
                    b = conn.execute("SELECT wine_id FROM bottles WHERE id = ?", (bottle_id,)).fetchone()
                    if not b:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Bouteille introuvable"})
                        return
                    conn.execute("DELETE FROM bottles WHERE id = ?", (bottle_id,))
                    conn.execute("UPDATE wines SET updated_at = ? WHERE id = ?", (now_iso(), b["wine_id"]))
                    conn.commit()
                finally:
                    conn.close()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        m_zone = re.match(r"^/api/zones/([A-Za-z0-9_-]{1,16})$", path)
        if m_zone:
            zid = m_zone.group(1)
            with DB_LOCK:
                conn = get_conn()
                try:
                    occ = conn.execute(
                        "SELECT COUNT(*) FROM bottles WHERE status='in_stock' AND zone_id = ?",
                        (zid,),
                    ).fetchone()[0]
                    if occ > 0:
                        self._send_json(HTTPStatus.CONFLICT, {"error": f"Impossible : {occ} bouteille(s) en stock sont encore sur cette clayette"})
                        return
                    conn.execute("DELETE FROM zones WHERE id = ?", (zid,))
                    conn.commit()
                finally:
                    conn.close()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Route DELETE inconnue : {path}"})


def main() -> None:
    init_db()
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), CaveHandler)

    def _shutdown_handler(signum: int, frame: Any) -> None:
        STOP_EVENT.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown_handler)
    signal.signal(signal.SIGINT, _shutdown_handler)

    poller = threading.Thread(target=env_polling_loop, daemon=True)
    poller.start()

    print(f"[cave_addon] Démarré sur http://{LISTEN_HOST}:{LISTEN_PORT} (Ingress)", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        STOP_EVENT.set()
        server.server_close()


if __name__ == "__main__":
    main()
