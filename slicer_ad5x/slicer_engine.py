"""Moteur de tranchage headless OrcaSlicer CLI pour FlashForge AD5X.

Gère l'indexation et l'aplatissement des profils système OrcaSlicer (machine,
procédé, filament), l'injection des options plateau (auto-orientation,
auto-organisation), le mapping des 4 bobines Material Station (IFS), les
paramètres de parois irrégulières (Fuzzy Skin) et l'analyse du `.3mf` généré.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import zipfile
from xml.etree import ElementTree

PROFILES_ROOT = Path("/app/profiles")
ORCA_BIN = "/usr/local/bin/orca-slicer"

# Correspondance buse -> profil machine OrcaSlicer AD5X
NOZZLE_TO_MACHINE: dict[str, str] = {
    "0.25": "FlashForge AD5X 0.25 nozzle",
    "0.4": "Flashforge AD5X 0.4 nozzle",
    "0.6": "Flashforge AD5X 0.6 nozzle",
    "0.8": "Flashforge AD5X 0.8 nozzle",
}

# Correspondance qualité -> profil procédé AD5X (par diamètre de buse)
QUALITY_TO_PROCESS: dict[str, dict[str, str]] = {
    "0.4": {
        "0.16mm": "0.16mm Standard @FF AD5X",
        "0.20mm": "0.20mm Standard @FF AD5X",
        "0.24mm": "0.24mm Draft @FF AD5X",
    },
    "0.25": {
        "0.16mm": "0.10mm Standard @FF AD5X 0.25 nozzle",
        "0.20mm": "0.12mm Standard @FF AD5X 0.25 nozzle",
        "0.24mm": "0.14mm Standard @FF AD5X 0.25 nozzle",
    },
    "0.6": {
        "0.16mm": "0.18mm Fine @FF AD5X 0.6 nozzle",
        "0.20mm": "0.30mm Standard @FF AD5X 0.6 nozzle",
        "0.24mm": "0.42mm Draft @FF AD5X 0.6 nozzle",
    },
    "0.8": {
        "0.16mm": "0.24mm Fine @FF AD5X 0.8 nozzle",
        "0.20mm": "0.40mm Standard @FF AD5X 0.8 nozzle",
        "0.24mm": "0.56mm Draft @FF AD5X 0.8 nozzle",
    },
}

# Mapping automatique du type de matériau IFS vers les profils filaments AD5X (0.4 mm)
MATERIAL_TO_FILAMENT: dict[str, str] = {
    "PLA": "Flashforge PLA Basic @FF AD5X",
    "PLA+": "Flashforge PLA Pro @FF AD5X",
    "PLA PRO": "Flashforge PLA Pro @FF AD5X",
    "HS PLA": "Flashforge HS PLA @FF AD5X",
    "PLA MATTE": "Flashforge PLA Matte @FF AD5X",
    "PLA SILK": "Flashforge PLA Silk @FF AD5X",
    "PLA-CF": "Flashforge PLA-CF @FF AD5X",
    "PETG": "Flashforge HS PETG @FF AD5X",
    "HS PETG": "Flashforge HS PETG @FF AD5X",
    "PETG PRO": "Flashforge PETG Pro @FF AD5X",
    "PETG-CF": "Flashforge PETG-CF @FF AD5X",
    "TPU": "Flashforge TPU 95A @FF AD5X",
    "TPU 95A": "Flashforge TPU 95A @FF AD5X",
    "TPU 85A": "Generic TPU 85A @FF AD5X",
    "ABS": "Flashforge ABS Basic @FF AD5X",
    "ASA": "Flashforge ASA Basic @FF AD5X",
}

ALLOWED_FUZZY_MODES = {"none", "external", "all", "allwalls"}
ALLOWED_INFILL_PATTERNS = {"gyroid", "grid", "cubic", "triangles"}
ALLOWED_SUPPORTS = {"none", "tree(auto)", "normal(auto)"}
ALLOWED_BRIMS = {"auto_brim", "no_brim", "outer_only"}


class SlicerError(RuntimeError):
    """Erreur fonctionnelle ou technique lors du tranchage."""


@dataclass
class SliceResult:
    """Métadonnées extraites du `.3mf` généré après tranchage."""

    threemf_path: Path
    file_name: str
    duration_s: int
    duration_text: str
    weight_g: float
    length_m: float
    layers: int
    thumbnail_b64: str | None
    printer_model_id: str | None
    material_name: str
    filament_profile: str


class ProfileRegistry:
    """Indexe et résout par héritage les profils JSON intégrés à OrcaSlicer."""

    def __init__(self, root: Path = PROFILES_ROOT) -> None:
        self.root = root
        self._index: dict[tuple[str, str], dict] = {}
        self._load_all()

    def _load_all(self) -> None:
        if not self.root.exists():
            return
        # Priorité aux profils Flashforge, puis les bibliothèques génériques
        ordered_dirs = [self.root / "Flashforge", self.root / "OrcaFilamentLibrary", self.root / "BBL"]
        extra_dirs = [p for p in sorted(self.root.iterdir()) if p.is_dir() and p not in ordered_dirs]
        for base in ordered_dirs + extra_dirs:
            if not base.exists():
                continue
            for json_path in base.rglob("*.json"):
                try:
                    raw = json.loads(json_path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(raw, dict):
                    continue
                ptype = raw.get("type")
                name = raw.get("name")
                if isinstance(ptype, str) and isinstance(name, str):
                    key = (ptype, name)
                    if key not in self._index:
                        self._index[key] = raw

    def flatten(self, ptype: str, name: str, _seen: set[str] | None = None) -> dict:
        """Fusionne récursivement la chaîne `inherits` d'un profil OrcaSlicer."""
        seen = set() if _seen is None else _seen
        if name in seen:
            return {}
        seen.add(name)

        node = self._index.get((ptype, name))
        if node is None:
            # Recherche de repli sans tenir compte de la casse
            low = name.lower()
            for (kt, kn), val in self._index.items():
                if kt == ptype and kn.lower() == low:
                    node = val
                    break
        if node is None:
            raise SlicerError(f"Profil OrcaSlicer introuvable : ({ptype}) {name}")

        merged: dict = {}
        parent = node.get("inherits")
        if isinstance(parent, str) and parent.strip():
            try:
                merged.update(self.flatten(ptype, parent.strip(), seen))
            except SlicerError:
                # Tolère un parent manquant si le profil enfant porte déjà l'essentiel
                pass

        for k, v in node.items():
            if k == "inherits":
                continue
            merged[k] = v
        merged["type"] = ptype
        merged["name"] = node.get("name", name)
        merged["instantiation"] = "true"
        return merged


def normalize_nozzle(nozzle_size: str | None) -> str:
    """Extrait le diamètre de buse normalisé ('0.25', '0.4', '0.6', '0.8')."""
    raw = (nozzle_size or "0.4").lower().replace("mm", "").strip()
    if raw in NOZZLE_TO_MACHINE:
        return raw
    return "0.4"


def resolve_filament_profile(registry: ProfileRegistry, material: str, nozzle: str) -> str:
    """Choisit le profil filament AD5X le plus proche de la matière du slot IFS."""
    mat_norm = re.sub(r"\s+", " ", (material or "PLA").strip().upper())
    candidate = MATERIAL_TO_FILAMENT.get(mat_norm)
    if not candidate:
        # Correspondance partielle (ex. 'PLA Silk+' -> PLA)
        for key, prof in MATERIAL_TO_FILAMENT.items():
            if key in mat_norm:
                candidate = prof
                break
    if not candidate:
        candidate = "Flashforge PLA Basic @FF AD5X"

    # Si une buse non standard (0.25/0.6/0.8) est installée et qu'un profil dédié existe
    if nozzle != "0.4":
        alt = candidate.replace("@FF AD5X", f"@FF AD5X {nozzle} nozzle")
        try:
            registry.flatten("filament", alt)
            return alt
        except SlicerError:
            pass

    try:
        registry.flatten("filament", candidate)
        return candidate
    except SlicerError:
        return "Flashforge PLA Basic @FF AD5X"


def sanitize_filename(name: str) -> str:
    """Assainit un nom de fichier STL/3MF en gardant alphanumériques, tirets et points."""
    base = Path(name or "modele.stl").name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    return cleaned or "modele.stl"


def format_duration(seconds: int) -> str:
    """Formate une durée en secondes vers 'Xh YYm' ou 'X min'."""
    if seconds <= 0:
        return "0 min"
    h = seconds // 3600
    m = (seconds % 3600 + 59) // 60 if seconds < 3600 else (seconds % 3600) // 60
    if h > 0:
        return f"{h}h {m:02d}m"
    return f"{max(m, 1)} min"


def _parse_duration_str(text: str) -> int:
    """Convertit une chaîne OrcaSlicer type '1h 23m 45s' en secondes."""
    total = 0
    for val, unit in re.findall(r"(\d+)\s*([dhms])", text.lower()):
        n = int(val)
        if unit == "d":
            total += n * 86400
        elif unit == "h":
            total += n * 3600
        elif unit == "m":
            total += n * 60
        elif unit == "s":
            total += n
    return total


def inspect_sliced_3mf(
    threemf_path: Path,
    material_name: str,
    filament_profile: str,
) -> SliceResult:
    """Valide le `.3mf` exporté par OrcaSlicer et extrait ses métadonnées."""
    if not threemf_path.exists() or threemf_path.stat().st_size == 0:
        raise SlicerError("OrcaSlicer n'a produit aucun fichier .3mf.")

    duration_s = 0
    weight_g = 0.0
    length_m = 0.0
    layers = 0
    printer_model_id: str | None = None
    thumbnail_b64: str | None = None

    with zipfile.ZipFile(threemf_path, "r") as zf:
        names = set(zf.namelist())
        if "Metadata/plate_1.gcode" not in names:
            raise SlicerError(
                "Le fichier .3mf exporté ne contient pas Metadata/plate_1.gcode."
            )
        if "Metadata/plate_2.gcode" in names:
            raise SlicerError(
                "Les pièces dépassent un seul plateau AD5X (220×220 mm) : "
                "réduis le nombre d'exemplaires ou la taille."
            )

        # Miniature PNG du plateau
        for thumb_name in ("Metadata/plate_1.png", "Metadata/plate_1_small.png"):
            if thumb_name in names:
                thumbnail_b64 = base64.b64encode(zf.read(thumb_name)).decode("ascii")
                break

        # Métadonnées structurées XML (lues aussi par flashforge.threemf.parse_3mf)
        if "Metadata/slice_info.config" in names:
            root = ElementTree.fromstring(zf.read("Metadata/slice_info.config"))
            plate = root.find("plate")
            if plate is not None:
                for meta in plate.findall("metadata"):
                    key = meta.attrib.get("key")
                    val = meta.attrib.get("value", "")
                    if key == "prediction" and val:
                        try:
                            duration_s = int(float(val))
                        except ValueError:
                            pass
                    elif key == "weight" and val:
                        try:
                            weight_g = float(val)
                        except ValueError:
                            pass
                    elif key == "printer_model_id" and val:
                        printer_model_id = val

                for fil in plate.findall("filament"):
                    if not weight_g:
                        try:
                            weight_g = float(fil.attrib.get("used_g", "0") or 0)
                        except ValueError:
                            pass
                    try:
                        length_m = float(fil.attrib.get("used_m", "0") or 0)
                    except ValueError:
                        pass

        # Complément depuis l'en-tête/pied du G-code (couches, durée, poids)
        with zf.open("Metadata/plate_1.gcode", "r") as gf:
            head_bytes = gf.read(256 * 1024).decode("utf-8", errors="ignore")
        for line in head_bytes.splitlines():
            s = line.strip()
            if not s.startswith(";"):
                continue
            if "total layer number:" in s and layers == 0:
                m = re.search(r"total layer number:\s*(\d+)", s)
                if m:
                    layers = int(m.group(1))
            elif "estimated printing time" in s and duration_s == 0:
                part = s.split("=", 1)[-1]
                duration_s = _parse_duration_str(part)
            elif "total filament weight [g]" in s and weight_g == 0.0:
                m = re.search(r"=\s*([0-9.]+)", s)
                if m:
                    weight_g = float(m.group(1))
            elif "total filament length [mm]" in s and length_m == 0.0:
                m = re.search(r"=\s*([0-9.]+)", s)
                if m:
                    length_m = round(float(m.group(1)) / 1000.0, 2)

    return SliceResult(
        threemf_path=threemf_path,
        file_name=threemf_path.name,
        duration_s=duration_s,
        duration_text=format_duration(duration_s),
        weight_g=round(weight_g, 1),
        length_m=round(length_m, 2),
        layers=layers,
        thumbnail_b64=thumbnail_b64,
        printer_model_id=printer_model_id,
        material_name=material_name,
        filament_profile=filament_profile,
    )


async def slice_models(
    *,
    registry: ProfileRegistry,
    input_items: list[tuple[Path, int]],
    output_dir: Path,
    job_name: str,
    material_name: str,
    material_color: str,
    nozzle_size: str,
    quality: str,
    infill_pct: int,
    infill_pattern: str,
    supports: str,
    brim: str,
    auto_orient: bool,
    auto_arrange: bool,
    fuzzy_skin: str,
    fuzzy_skin_thickness: float,
    fuzzy_skin_point_distance: float,
    fuzzy_skin_first_layer: bool,
    timeout_seconds: int = 180,
) -> SliceResult:
    """Prépare les profils AD5X et exécute OrcaSlicer CLI en headless."""
    if not input_items:
        raise SlicerError("Aucun fichier 3D fourni pour le tranchage.")

    nozzle = normalize_nozzle(nozzle_size)
    machine_name = NOZZLE_TO_MACHINE[nozzle]
    process_map = QUALITY_TO_PROCESS[nozzle]
    process_name = process_map.get(quality) or process_map["0.20mm"]
    filament_name = resolve_filament_profile(registry, material_name, nozzle)

    # Validation stricte des bornes des paramètres utilisateur
    infill_pct = max(0, min(100, int(infill_pct)))
    infill_pattern = infill_pattern if infill_pattern in ALLOWED_INFILL_PATTERNS else "gyroid"
    supports = supports if supports in ALLOWED_SUPPORTS else "none"
    brim = brim if brim in ALLOWED_BRIMS else "auto_brim"
    fuzzy_skin = fuzzy_skin if fuzzy_skin in ALLOWED_FUZZY_MODES else "none"
    fuzzy_thickness = max(0.05, min(1.0, float(fuzzy_skin_thickness)))
    fuzzy_distance = max(0.1, min(3.0, float(fuzzy_skin_point_distance)))

    color_hex = material_color if re.match(r"^#[0-9A-Fa-f]{6}$", material_color or "") else "#FFFFFF"
    mat_clean = (material_name or "PLA").strip().upper()

    machine_cfg = registry.flatten("machine", machine_name)
    machine_cfg["extruder_colour"] = [color_hex]
    machine_cfg["printer_settings_id"] = machine_name
    # Le profil AD5X n'a pas de default_bed_type défini : sans cela OrcaSlicer CLI
    # sélectionne Cool Plate (0 °C), qui rejette le PETG/ABS/ASA avec le code 195.
    machine_cfg["default_bed_type"] = "Textured PEI Plate"

    process_cfg = registry.flatten("process", process_name)
    process_cfg["print_settings_id"] = process_name
    process_cfg["curr_bed_type"] = "Textured PEI Plate"
    process_cfg["sparse_infill_density"] = f"{infill_pct}%"
    process_cfg["sparse_infill_pattern"] = infill_pattern
    process_cfg["enable_support"] = "0" if supports == "none" else "1"
    if supports != "none":
        process_cfg["support_type"] = supports
    process_cfg["brim_type"] = brim

    # Parois irrégulières (Fuzzy Skin)
    process_cfg["fuzzy_skin"] = fuzzy_skin
    process_cfg["fuzzy_skin_thickness"] = f"{fuzzy_thickness:.2f}"
    process_cfg["fuzzy_skin_point_distance"] = f"{fuzzy_distance:.2f}"
    process_cfg["fuzzy_skin_first_layer"] = "1" if fuzzy_skin_first_layer else "0"

    filament_cfg = registry.flatten("filament", filament_name)
    filament_cfg["filament_settings_id"] = [filament_name]
    filament_cfg["filament_colour"] = [color_hex]
    # Conserver le type de matériau détecté sur le slot IFS pour la correspondance AD5X
    if mat_clean and mat_clean not in ("?", "UNKNOWN"):
        # Normaliser les variantes courantes vers le nom reconnu par flashforge/AD5X
        base_mat = mat_clean.split()[0] if mat_clean.startswith(("PLA ", "PETG ", "TPU ", "ABS ", "ASA ")) else mat_clean
        filament_cfg["filament_type"] = [base_mat]

    safe_job = re.sub(r"[^A-Za-z0-9._-]+", "_", job_name or "piece_ad5x").strip("._") or "piece_ad5x"
    if safe_job.lower().endswith(".stl"):
        safe_job = safe_job[:-4]
    if not safe_job.lower().endswith(".3mf"):
        safe_job = f"{safe_job}.gcode.3mf"

    output_dir.mkdir(parents=True, exist_ok=True)
    out_3mf = output_dir / safe_job

    with tempfile.TemporaryDirectory(dir="/tmp/slicer_work", prefix="slice_") as tmp_str:
        tmp_dir = Path(tmp_str)
        datadir = tmp_dir / "datadir"
        datadir.mkdir(parents=True, exist_ok=True)

        machine_json = tmp_dir / "machine.json"
        process_json = tmp_dir / "process.json"
        filament_json = tmp_dir / "filament.json"
        machine_json.write_text(json.dumps(machine_cfg, indent=2), encoding="utf-8")
        process_json.write_text(json.dumps(process_cfg, indent=2), encoding="utf-8")
        filament_json.write_text(json.dumps(filament_cfg, indent=2), encoding="utf-8")

        # Préparation des exemplaires (×N) sur le plateau
        cli_files: list[str] = []
        for idx, (src_path, copies) in enumerate(input_items, start=1):
            copies = max(1, min(20, int(copies)))
            ext = src_path.suffix.lower() or ".stl"
            stem = sanitize_filename(src_path.stem)
            for c_idx in range(1, copies + 1):
                dst = tmp_dir / f"p{idx}_{c_idx}_{stem}{ext}"
                shutil.copy2(src_path, dst)
                cli_files.append(str(dst))

        cmd = [
            "xvfb-run",
            "-a",
            ORCA_BIN,
            "--datadir",
            str(datadir),
            "--load-settings",
            f"{machine_json};{process_json}",
            "--load-filaments",
            str(filament_json),
        ]
        if auto_orient:
            cmd.extend(["--orient", "1"])
        if auto_arrange:
            cmd.extend(["--arrange", "1"])
        cmd.extend(["--slice", "0", "--export-3mf", str(out_3mf), *cli_files])

        env = os.environ.copy()
        env.setdefault("HOME", str(tmp_dir))
        env.setdefault("LC_ALL", "C.UTF-8")

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=float(timeout_seconds)
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise SlicerError(
                f"Tranchage interrompu après {timeout_seconds} s (modèle trop complexe)."
            )

        stdout_txt = stdout_b.decode("utf-8", errors="ignore")
        stderr_txt = stderr_b.decode("utf-8", errors="ignore")
        if proc.returncode != 0 or not out_3mf.exists():
            tail = (stderr_txt or stdout_txt)[-1200:].strip()
            raise SlicerError(
                f"Échec OrcaSlicer CLI (code {proc.returncode}) : {tail or 'aucun détail'}"
            )

    return inspect_sliced_3mf(out_3mf, mat_clean, filament_name)
