#!/usr/bin/env python3
"""Serveur web HA Ingress pour l'add-on Slicer 3D · FlashForge AD5X.

Expose uniquement sur le réseau interne Supervisor (aucun port LAN publié) :
- Lecture temps réel de l'état de l'AD5X et des 4 bobines IFS via l'API HA.
- Réception multi-fichiers STL/OBJ/3MF, tranchage headless OrcaSlicer CLI.
- Envoi direct vers l'imprimante via l'intégration `flashforge` déjà appairée.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import tempfile
import time
from urllib.parse import unquote
import uuid

import aiohttp
from aiohttp import web

from slicer_engine import (
    ProfileRegistry,
    SlicerError,
    sanitize_filename,
    slice_models,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
LOGGER = logging.getLogger("slicer_ad5x")

OPTIONS_PATH = Path("/data/options.json")
JOBS_DIR = Path("/data/jobs")
STATIC_DIR = Path("/app/static")
UPLOADS_DIR = Path("/tmp/slicer_work/uploads")
SUPERVISOR_CORE_HTTP = "http://supervisor/core/api"
SUPERVISOR_CORE_WS = "ws://supervisor/core/websocket"

ALLOWED_INPUT_EXTS = {".stl", ".obj", ".3mf"}
BUSY_PRINTER_STATES = {"printing", "pausing", "paused", "heating", "calibrating", "busy"}
MAX_UPLOAD_FILE_BYTES = 120 * 1024 * 1024
MAX_CHUNK_BYTES = 8 * 1024 * 1024
UPLOAD_TTL_SECONDS = 1800


def load_options() -> dict:
    """Charge la configuration add-on depuis /data/options.json."""
    defaults = {
        "flashforge_entry_id": "",
        "max_jobs_kept": 10,
        "slice_timeout_seconds": 180,
    }
    if OPTIONS_PATH.exists():
        try:
            raw = json.loads(OPTIONS_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                defaults.update(raw)
        except Exception as err:
            LOGGER.warning("Impossible de lire %s: %s", OPTIONS_PATH, err)
    return defaults


def supervisor_headers() -> dict[str, str]:
    """Construit l'en-tête Bearer Supervisor pour l'API Home Assistant."""
    token = os.environ.get("SUPERVISOR_TOKEN", "").strip()
    if not token:
        raise web.HTTPInternalServerError(text="SUPERVISOR_TOKEN manquant dans le conteneur.")
    return {"Authorization": f"Bearer {token}"}


def prune_old_jobs(max_kept: int) -> None:
    """Conserve uniquement les `max_kept` tranchages les plus récents dans /data/jobs."""
    if not JOBS_DIR.exists():
        return
    job_dirs = [p for p in JOBS_DIR.iterdir() if p.is_dir()]
    job_dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in job_dirs[max(1, int(max_kept)):]:
        shutil.rmtree(stale, ignore_errors=True)


def list_saved_jobs() -> list[dict]:
    """Retourne les métadonnées des tranchages conservés dans /data/jobs."""
    if not JOBS_DIR.exists():
        return []
    items: list[dict] = []
    for d in sorted(JOBS_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not d.is_dir():
            continue
        meta_file = d / "meta.json"
        if not meta_file.exists():
            continue
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            # Ne pas renvoyer la miniature complète dans la liste pour rester léger
            items.append(
                {
                    "job_id": meta.get("job_id", d.name),
                    "file_name": meta.get("file_name"),
                    "created_at": meta.get("created_at"),
                    "duration_text": meta.get("duration_text"),
                    "weight_g": meta.get("weight_g"),
                    "layers": meta.get("layers"),
                    "slot_id": meta.get("slot_id"),
                    "material": meta.get("material"),
                    "color": meta.get("color"),
                    "settings_summary": meta.get("settings_summary"),
                    "has_thumbnail": bool(meta.get("thumbnail_b64")),
                }
            )
        except Exception:
            continue
    return items


async def fetch_printer_state(session: aiohttp.ClientSession) -> dict:
    """Lit l'état de la FlashForge AD5X et ses 4 bobines IFS depuis HA."""
    headers = supervisor_headers()
    async with session.get(
        f"{SUPERVISOR_CORE_HTTP}/states",
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=10),
    ) as resp:
        if resp.status != 200:
            body = await resp.text()
            raise web.HTTPBadGateway(text=f"Erreur API HA ({resp.status}): {body[:300]}")
        all_states = await resp.json()

    by_id = {s["entity_id"]: s for s in all_states if isinstance(s, dict) and "entity_id" in s}

    def st(eid: str, default: str = "unknown") -> str:
        item = by_id.get(eid)
        return str(item.get("state", default)) if item else default

    slots: list[dict] = []
    for idx in (1, 2, 3, 4):
        ent = by_id.get(f"image.ad5x_material_station_slot_{idx}", {})
        attrs = ent.get("attributes", {}) if isinstance(ent, dict) else {}
        has_fil = bool(attrs.get("has_filament", False))
        mat = str(attrs.get("material") or "").strip() if has_fil else ""
        col = str(attrs.get("material_color") or "").strip() if has_fil else ""
        slots.append(
            {
                "slot_id": idx,
                "has_filament": has_fil,
                "material": mat or ("Vide" if not has_fil else "PLA"),
                "color": col or "#64748b",
            }
        )

    active_slot_raw = st("sensor.ad5x_active_material_station_slot", "1")
    try:
        active_slot = int(float(active_slot_raw))
    except ValueError:
        active_slot = 1

    return {
        "online": st("binary_sensor.ad5x_online") == "on",
        "machine_status": st("sensor.ad5x_machine_status"),
        "printing": st("binary_sensor.ad5x_printing") == "on",
        "paused": st("binary_sensor.ad5x_paused") == "on",
        "error": st("binary_sensor.ad5x_error") == "on",
        "nozzle_temp": st("sensor.ad5x_nozzle_temperature", "0"),
        "bed_temp": st("sensor.ad5x_bed_temperature", "0"),
        "nozzle_size": st("sensor.ad5x_nozzle_size", "0.4mm"),
        "free_disk_space": st("sensor.ad5x_free_disk_space", "?"),
        "print_progress": st("sensor.ad5x_print_progress", "0"),
        "current_file": st("sensor.ad5x_current_file", ""),
        "active_slot": active_slot,
        "slots": slots,
    }


async def ha_ws_call(session: aiohttp.ClientSession, payload: dict) -> dict:
    """Exécute une commande WebSocket authentifiée auprès de Home Assistant Core."""
    token = os.environ.get("SUPERVISOR_TOKEN", "").strip()
    if not token:
        raise RuntimeError("SUPERVISOR_TOKEN absent.")

    async with session.ws_connect(
        SUPERVISOR_CORE_WS,
        timeout=aiohttp.ClientTimeout(total=180),
        max_msg_size=16 * 1024 * 1024,
    ) as ws:
        hello = await ws.receive_json()
        if hello.get("type") != "auth_required":
            raise RuntimeError(f"Hand-shake WS inattendu: {hello}")

        await ws.send_json({"type": "auth", "access_token": token})
        auth_resp = await ws.receive_json()
        if auth_resp.get("type") != "auth_ok":
            raise RuntimeError(f"Authentification WS refusée: {auth_resp}")

        msg = dict(payload)
        msg["id"] = 1
        await ws.send_json(msg)

        while True:
            reply = await ws.receive_json()
            if reply.get("id") != 1:
                continue
            if not reply.get("success", False):
                err = reply.get("error", {})
                raise RuntimeError(err.get("message") or str(err) or "Erreur WebSocket HA")
            return reply.get("result") or {}


async def stage_threemf_to_ha(
    session: aiohttp.ClientSession,
    entry_id: str,
    threemf_path: Path,
) -> dict:
    """Téléverse un `.3mf` sur `/api/flashforge/upload` (staging HA avant impression)."""
    headers = supervisor_headers()
    form = aiohttp.FormData()
    # IMPORTANT : `flashforge` impose `entry_id` en premier champ multipart, puis `file`
    form.add_field("entry_id", entry_id)
    with threemf_path.open("rb") as fh:
        form.add_field(
            "file",
            fh,
            filename=threemf_path.name,
            content_type="application/octet-stream",
        )
        async with session.post(
            f"{SUPERVISOR_CORE_HTTP}/flashforge/upload",
            headers=headers,
            data=form,
            timeout=aiohttp.ClientTimeout(total=120),
        ) as resp:
            raw_txt = await resp.text()
            try:
                data = json.loads(raw_txt)
            except Exception:
                data = {"message": raw_txt}
            if resp.status != 200:
                raise RuntimeError(data.get("message") or f"Staging HTTP {resp.status}")
            return data


async def handle_index(_request: web.Request) -> web.Response:
    """Sert l'interface web Ingress sans mise en cache (évite le cache WKWebView macOS/iOS)."""
    index_path = STATIC_DIR / "index.html"
    return web.Response(
        text=index_path.read_text(encoding="utf-8"),
        content_type="text/html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


async def handle_health(request: web.Request) -> web.Response:
    """Sonde de santé pour Docker HEALTHCHECK."""
    reg: ProfileRegistry = request.app["registry"]
    return web.json_response(
        {
            "status": "ok",
            "orcaslicer": "2.5.3",
            "profiles_loaded": len(reg._index),
        }
    )


async def handle_printer(request: web.Request) -> web.Response:
    """Retourne l'état live de l'AD5X et de ses 4 bobines IFS."""
    session: aiohttp.ClientSession = request.app["http"]
    info = await fetch_printer_state(session)
    return web.json_response(info)


async def handle_jobs(_request: web.Request) -> web.Response:
    """Liste les tranchages récents disponibles dans /data/jobs."""
    return web.json_response({"jobs": list_saved_jobs()})


async def handle_job_detail(request: web.Request) -> web.Response:
    """Retourne un job complet (avec miniature) pour recharger un aperçu."""
    job_id = request.match_info["job_id"]
    if not job_id.isalnum():
        raise web.HTTPBadRequest(text="job_id invalide")
    meta_file = JOBS_DIR / job_id / "meta.json"
    if not meta_file.exists():
        raise web.HTTPNotFound(text="Job introuvable")
    return web.json_response(json.loads(meta_file.read_text(encoding="utf-8")))


async def handle_job_download(request: web.Request) -> web.Response:
    """Télécharge le `.gcode.3mf` généré pour un job donné."""
    job_id = request.match_info["job_id"]
    if not job_id.isalnum():
        raise web.HTTPBadRequest(text="job_id invalide")
    meta_file = JOBS_DIR / job_id / "meta.json"
    if not meta_file.exists():
        raise web.HTTPNotFound(text="Job introuvable")
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    threemf_path = JOBS_DIR / job_id / meta["file_name"]
    if not threemf_path.exists():
        raise web.HTTPNotFound(text="Fichier .3mf introuvable")
    return web.FileResponse(
        threemf_path,
        headers={"Content-Disposition": f'attachment; filename="{threemf_path.name}"'},
    )


async def handle_job_delete(request: web.Request) -> web.Response:
    """Supprime un job tranché de /data/jobs."""
    job_id = request.match_info["job_id"]
    if not job_id.isalnum():
        raise web.HTTPBadRequest(text="job_id invalide")
    target = JOBS_DIR / job_id
    if not target.exists():
        raise web.HTTPNotFound(text="Job introuvable")
    shutil.rmtree(target, ignore_errors=True)
    return web.json_response({"deleted": True, "job_id": job_id})


def prune_stale_uploads() -> None:
    """Supprime les dossiers d'upload temporaires expirés (> 30 min)."""
    if not UPLOADS_DIR.exists():
        return
    cutoff = time.time() - UPLOAD_TTL_SECONDS
    for d in UPLOADS_DIR.iterdir():
        if not d.is_dir():
            continue
        try:
            if d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        except Exception:
            continue


async def handle_upload_init(_request: web.Request) -> web.Response:
    """Initialise une session d'upload binaire par tranches (contourne le bug WebKit FormData + Ingress)."""
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    prune_stale_uploads()
    upload_id = uuid.uuid4().hex[:16]
    session_dir = UPLOADS_DIR / upload_id
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "manifest.json").write_text(
        json.dumps({"files": {}}), encoding="utf-8"
    )
    return web.json_response({"upload_id": upload_id, "chunk_size": 4 * 1024 * 1024})


async def handle_upload_chunk(request: web.Request) -> web.Response:
    """Reçoit une tranche binaire (application/octet-stream) pour un upload initialisé."""
    upload_id = request.match_info["upload_id"]
    if not upload_id.isalnum():
        raise web.HTTPBadRequest(text="upload_id invalide")
    session_dir = UPLOADS_DIR / upload_id
    manifest_file = session_dir / "manifest.json"
    if not session_dir.is_dir() or not manifest_file.exists():
        raise web.HTTPNotFound(text="Session d'upload expirée ou introuvable.")

    try:
        file_idx = int(request.headers.get("X-File-Index", "-1"))
        chunk_idx = int(request.headers.get("X-Chunk-Index", "-1"))
    except ValueError:
        raise web.HTTPBadRequest(text="En-têtes X-File-Index / X-Chunk-Index invalides.")

    if not (0 <= file_idx < 12) or chunk_idx < 0:
        raise web.HTTPBadRequest(text="Index de fichier ou de tranche hors limites.")

    raw_name = unquote(request.headers.get("X-File-Name", "")).strip()
    orig_name = Path(raw_name).name if raw_name else "modele.stl"
    ext = Path(orig_name).suffix.lower()
    if ext not in ALLOWED_INPUT_EXTS:
        raise web.HTTPBadRequest(
            text=f"Format non supporté ({orig_name}). Formats acceptés : STL, OBJ, 3MF."
        )

    chunk = await request.read()
    if not chunk:
        raise web.HTTPBadRequest(text=f"Tranche vide reçue pour '{orig_name}'.")
    if len(chunk) > MAX_CHUNK_BYTES:
        raise web.HTTPRequestEntityTooLarge(text="Tranche trop volumineuse (>8 Mo).")

    safe = sanitize_filename(orig_name)
    dest = session_dir / f"{file_idx + 1}_{safe}"
    mode = "wb" if chunk_idx == 0 else "ab"
    existing_size = dest.stat().st_size if (mode == "ab" and dest.exists()) else 0
    total_size = existing_size + len(chunk)
    if total_size > MAX_UPLOAD_FILE_BYTES:
        raise web.HTTPRequestEntityTooLarge(text="Fichier trop volumineux (>120 Mo).")

    with dest.open(mode) as out:
        out.write(chunk)

    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    files_map = manifest.setdefault("files", {})
    files_map[str(file_idx)] = {
        "orig_name": orig_name,
        "stored_name": dest.name,
        "size": total_size,
    }
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")

    return web.json_response(
        {
            "ok": True,
            "file_index": file_idx,
            "chunk_index": chunk_idx,
            "received": len(chunk),
            "total_size": total_size,
        }
    )


async def handle_slice(request: web.Request) -> web.Response:
    """Reçoit les STL (upload JSON par tranches ou multipart) + options, exécute OrcaSlicer CLI."""
    options = load_options()
    session: aiohttp.ClientSession = request.app["http"]
    registry: ProfileRegistry = request.app["registry"]
    slice_lock: asyncio.Lock = request.app["slice_lock"]

    if slice_lock.locked():
        raise web.HTTPConflict(text="Un tranchage est déjà en cours, patiente quelques secondes.")

    upload_session_dir: Path | None = None
    try:
        with tempfile.TemporaryDirectory(dir="/tmp/slicer_work", prefix="req_") as req_tmp_str:
            req_tmp = Path(req_tmp_str)
            uploaded_files: list[tuple[str, Path]] = []
            raw_opts: dict = {}
            ctype = (request.content_type or "").lower()

            if ctype == "application/json":
                # Nouveau flux robuste : fichiers déjà déposés par tranches binaires via /api/upload/*
                try:
                    payload = await request.json()
                except Exception as err:
                    raise web.HTTPBadRequest(text=f"Payload JSON invalide: {err}")
                if not isinstance(payload, dict):
                    raise web.HTTPBadRequest(text="Payload JSON attendu.")
                upload_id = str(payload.get("upload_id") or "").strip()
                if not upload_id or not upload_id.isalnum():
                    raise web.HTTPBadRequest(text="upload_id invalide ou manquant.")
                upload_session_dir = UPLOADS_DIR / upload_id
                manifest_file = upload_session_dir / "manifest.json"
                if not upload_session_dir.is_dir() or not manifest_file.exists():
                    raise web.HTTPNotFound(text="Session d'upload expirée ou introuvable.")
                raw_opts = payload.get("options") or {}
                if not isinstance(raw_opts, dict):
                    raise web.HTTPBadRequest(text="Champ 'options' invalide.")
                manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
                files_map = manifest.get("files") or {}
                for key in sorted(files_map.keys(), key=lambda k: int(k)):
                    entry = files_map[key]
                    fpath = upload_session_dir / str(entry.get("stored_name", ""))
                    orig_name = str(entry.get("orig_name") or "modele.stl")
                    if fpath.is_file() and fpath.stat().st_size > 0:
                        uploaded_files.append((orig_name, fpath))

            elif ctype.startswith("multipart/"):
                # Rétrocompatibilité multipart avec gestion propre des corps vides/tronqués WebKit
                try:
                    reader = await request.multipart()
                    while True:
                        part = await reader.next()
                        if part is None:
                            break
                        if part.name == "options":
                            txt = await part.text()
                            try:
                                parsed = json.loads(txt)
                                if isinstance(parsed, dict):
                                    raw_opts = parsed
                            except Exception as err:
                                raise web.HTTPBadRequest(text=f"JSON options invalide: {err}")
                        elif part.name in ("file", "files"):
                            orig_name = part.filename or "modele.stl"
                            ext = Path(orig_name).suffix.lower()
                            if ext not in ALLOWED_INPUT_EXTS:
                                raise web.HTTPBadRequest(
                                    text=f"Format non supporté ({orig_name}). Formats acceptés : STL, OBJ, 3MF."
                                )
                            if len(uploaded_files) >= 12:
                                raise web.HTTPBadRequest(text="Maximum 12 fichiers par tranchage.")
                            safe = sanitize_filename(orig_name)
                            dest = req_tmp / f"{len(uploaded_files)+1}_{safe}"
                            size = 0
                            with dest.open("wb") as out:
                                while True:
                                    chunk = await part.read_chunk(1024 * 1024)
                                    if not chunk:
                                        break
                                    size += len(chunk)
                                    if size > MAX_UPLOAD_FILE_BYTES:
                                        raise web.HTTPRequestEntityTooLarge(text="Fichier trop volumineux (>120 Mo).")
                                    out.write(chunk)
                            if size == 0:
                                raise web.HTTPBadRequest(text=f"Le fichier '{orig_name}' est vide.")
                            uploaded_files.append((orig_name, dest))
                except ValueError as err:
                    LOGGER.warning(
                        "Flux multipart invalide/vide (%s) — Content-Type=%s Content-Length=%s UA=%s",
                        err,
                        request.headers.get("Content-Type"),
                        request.headers.get("Content-Length"),
                        request.headers.get("User-Agent"),
                    )
                    raise web.HTTPBadRequest(
                        text=(
                            "Ancienne page en cache détectée (envoi multipart vide). "
                            "Dans l'app Home Assistant, vide le cache frontend "
                            "(Paramètres → Application compagnon → Débogage → Réinitialiser le cache frontend) "
                            "puis vérifie que « v1.0.2 » s'affiche dans le titre."
                        )
                    )
            else:
                raise web.HTTPBadRequest(
                    text=f"Type de contenu non supporté ({request.content_type})."
                )

            if not uploaded_files:
                raise web.HTTPBadRequest(text="Aucun fichier 3D reçu.")

            # Lecture de l'état live AD5X pour résoudre la bobine IFS & la buse installée
            printer_info = await fetch_printer_state(session)
            slot_id = int(raw_opts.get("slot_id") or printer_info.get("active_slot") or 1)
            slot_id = max(1, min(4, slot_id))
            slot_obj = next((s for s in printer_info["slots"] if s["slot_id"] == slot_id), None)
            if not slot_obj or not slot_obj["has_filament"]:
                raise web.HTTPBadRequest(
                    text=f"Le slot IFS #{slot_id} est vide. Sélectionne une bobine chargée."
                )

            copies_map = raw_opts.get("copies_map") or {}
            input_items: list[tuple[Path, int]] = []
            total_copies = 0
            for orig_name, fpath in uploaded_files:
                c = int(copies_map.get(orig_name, 1)) if isinstance(copies_map, dict) else 1
                c = max(1, min(20, c))
                total_copies += c
                input_items.append((fpath, c))
            if total_copies > 24:
                raise web.HTTPBadRequest(text="Maximum 24 exemplaires au total par plateau.")

            default_name = Path(uploaded_files[0][0]).stem
            if len(uploaded_files) > 1:
                default_name = f"{default_name}_x{total_copies}"
            elif total_copies > 1:
                default_name = f"{default_name}_x{total_copies}"
            job_name = str(raw_opts.get("job_name") or default_name)

            job_id = uuid.uuid4().hex[:12]
            job_dir = JOBS_DIR / job_id

            quality = str(raw_opts.get("quality") or "0.20mm")
            infill_pct = int(raw_opts.get("infill_pct") if raw_opts.get("infill_pct") is not None else 15)
            infill_pattern = str(raw_opts.get("infill_pattern") or "gyroid")
            supports = str(raw_opts.get("supports") or "none")
            brim = str(raw_opts.get("brim") or "auto_brim")
            auto_orient = bool(raw_opts.get("auto_orient", True))
            auto_arrange = bool(raw_opts.get("auto_arrange", True))
            fuzzy_skin = str(raw_opts.get("fuzzy_skin") or "none")
            fuzzy_thickness = float(raw_opts.get("fuzzy_skin_thickness") or 0.3)
            fuzzy_distance = float(raw_opts.get("fuzzy_skin_point_distance") or 0.8)
            fuzzy_first_layer = bool(raw_opts.get("fuzzy_skin_first_layer", False))

            async with slice_lock:
                try:
                    res = await slice_models(
                        registry=registry,
                        input_items=input_items,
                        output_dir=job_dir,
                        job_name=job_name,
                        material_name=slot_obj["material"],
                        material_color=slot_obj["color"],
                        nozzle_size=printer_info.get("nozzle_size", "0.4mm"),
                        quality=quality,
                        infill_pct=infill_pct,
                        infill_pattern=infill_pattern,
                        supports=supports,
                        brim=brim,
                        auto_orient=auto_orient,
                        auto_arrange=auto_arrange,
                        fuzzy_skin=fuzzy_skin,
                        fuzzy_skin_thickness=fuzzy_thickness,
                        fuzzy_skin_point_distance=fuzzy_distance,
                        fuzzy_skin_first_layer=fuzzy_first_layer,
                        timeout_seconds=int(options["slice_timeout_seconds"]),
                    )
                except SlicerError as err:
                    shutil.rmtree(job_dir, ignore_errors=True)
                    raise web.HTTPBadRequest(text=str(err))
                except Exception as err:
                    shutil.rmtree(job_dir, ignore_errors=True)
                    LOGGER.exception("Erreur inattendue de tranchage")
                    raise web.HTTPInternalServerError(text=f"Erreur interne tranchage: {err}")

            fuzzy_desc = (
                f"Parois irrégulières ({fuzzy_skin}, {fuzzy_thickness:.2f} mm / {fuzzy_distance:.2f} mm)"
                if fuzzy_skin != "none"
                else "Parois lisses"
            )
            summary = (
                f"{quality} · Remplissage {infill_pct}% ({infill_pattern}) · "
                f"{fuzzy_desc} · Orient:{'Oui' if auto_orient else 'Non'} · "
                f"Orga:{'Oui' if auto_arrange else 'Non'}"
            )

            payload = {
                "job_id": job_id,
                "file_name": res.file_name,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "duration_s": res.duration_s,
                "duration_text": res.duration_text,
                "weight_g": res.weight_g,
                "length_m": res.length_m,
                "layers": res.layers,
                "thumbnail_b64": res.thumbnail_b64,
                "printer_model_id": res.printer_model_id,
                "slot_id": slot_id,
                "material": slot_obj["material"],
                "color": slot_obj["color"],
                "filament_profile": res.filament_profile,
                "settings_summary": summary,
            }
            (job_dir / "meta.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            prune_old_jobs(int(options["max_jobs_kept"]))
            return web.json_response(payload)
    finally:
        if upload_session_dir is not None and upload_session_dir.exists():
            shutil.rmtree(upload_session_dir, ignore_errors=True)


async def handle_print_or_validate(request: web.Request, *, start_print: bool) -> web.Response:
    """Envoie un job slicé vers HA (`/api/flashforge/upload`) et lance ou annule."""
    options = load_options()
    entry_id = str(options.get("flashforge_entry_id") or "").strip()
    if not entry_id:
        raise web.HTTPInternalServerError(text="flashforge_entry_id non configuré dans l'add-on.")

    body = await request.json()
    job_id = str(body.get("job_id") or "").strip()
    if not job_id.isalnum():
        raise web.HTTPBadRequest(text="job_id invalide")

    meta_file = JOBS_DIR / job_id / "meta.json"
    if not meta_file.exists():
        raise web.HTTPNotFound(text="Job tranché introuvable")
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    threemf_path = JOBS_DIR / job_id / meta["file_name"]
    if not threemf_path.exists():
        raise web.HTTPNotFound(text="Fichier .3mf introuvable")

    session: aiohttp.ClientSession = request.app["http"]
    printer_info = await fetch_printer_state(session)
    if start_print:
        if not printer_info["online"]:
            raise web.HTTPBadRequest(text="L'AD5X est hors ligne.")
        if printer_info["machine_status"] in BUSY_PRINTER_STATES:
            raise web.HTTPConflict(
                text=f"L'AD5X est occupée ({printer_info['machine_status']}). Attends la fin de l'opération."
            )

    slot_id = int(body.get("slot_id") or meta.get("slot_id") or 1)
    slot_id = max(1, min(4, slot_id))
    leveling = bool(body.get("leveling", False))

    try:
        staged = await stage_threemf_to_ha(session, entry_id, threemf_path)
    except Exception as err:
        raise web.HTTPBadGateway(text=f"Échec upload vers Home Assistant : {err}")

    upload_id = staged.get("upload_id")
    if not upload_id:
        raise web.HTTPBadGateway(text="Réponse de staging HA sans upload_id.")

    if not start_print:
        # Mode test non destructif : valide le parsing AD5X puis libère immédiatement le staging
        try:
            await ha_ws_call(
                session,
                {
                    "type": "flashforge/upload/discard",
                    "entry_id": entry_id,
                    "upload_id": upload_id,
                },
            )
        except Exception as err:
            LOGGER.warning("Erreur discard upload %s: %s", upload_id, err)
        return web.json_response(
            {
                "validated": True,
                "discarded": True,
                "file": staged.get("file"),
                "requires_matching": staged.get("requires_matching"),
                "suggested_mappings": staged.get("suggested_mappings"),
                "suggestion_complete": staged.get("suggestion_complete"),
                "model_mismatch": staged.get("model_mismatch"),
                "slicer_warnings": staged.get("slicer_warnings"),
            }
        )

    try:
        res = await ha_ws_call(
            session,
            {
                "type": "flashforge/upload/start",
                "entry_id": entry_id,
                "upload_id": upload_id,
                "leveling": leveling,
                "material_mappings": [{"tool_id": 0, "slot_id": slot_id}],
            },
        )
    except Exception as err:
        try:
            await ha_ws_call(
                session,
                {
                    "type": "flashforge/upload/discard",
                    "entry_id": entry_id,
                    "upload_id": upload_id,
                },
            )
        except Exception:
            pass
        raise web.HTTPBadGateway(text=f"L'AD5X a refusé le démarrage : {err}")

    return web.json_response(
        {
            "started": True,
            "file_name": res.get("file_name", meta["file_name"]),
            "warnings": res.get("warnings", []),
            "slot_id": slot_id,
        }
    )


async def handle_print(request: web.Request) -> web.Response:
    return await handle_print_or_validate(request, start_print=True)


async def handle_validate_upload(request: web.Request) -> web.Response:
    return await handle_print_or_validate(request, start_print=False)


async def on_startup(app: web.Application) -> None:
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    prune_stale_uploads()
    app["http"] = aiohttp.ClientSession()
    app["slice_lock"] = asyncio.Lock()
    reg = ProfileRegistry()
    app["registry"] = reg
    LOGGER.info("Slicer AD5X démarré — %d profils OrcaSlicer indexés.", len(reg._index))


async def on_cleanup(app: web.Application) -> None:
    http: aiohttp.ClientSession | None = app.get("http")
    if http and not http.closed:
        await http.close()


def create_app() -> web.Application:
    app = web.Application(client_max_size=150 * 1024 * 1024)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/health", handle_health)
    app.router.add_get("/api/printer", handle_printer)
    app.router.add_get("/api/jobs", handle_jobs)
    app.router.add_get("/api/jobs/{job_id}", handle_job_detail)
    app.router.add_get("/api/jobs/{job_id}/download", handle_job_download)
    app.router.add_delete("/api/jobs/{job_id}", handle_job_delete)
    app.router.add_post("/api/upload/init", handle_upload_init)
    app.router.add_post("/api/upload/{upload_id}/chunk", handle_upload_chunk)
    app.router.add_post("/api/slice", handle_slice)
    app.router.add_post("/api/print", handle_print)
    app.router.add_post("/api/validate_upload", handle_validate_upload)
    if STATIC_DIR.exists():
        app.router.add_static("/static", STATIC_DIR)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=8098, access_log=None)
