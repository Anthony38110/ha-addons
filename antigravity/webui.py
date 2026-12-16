#!/usr/bin/env python3
"""Backend HTTP/SSE de l'interface Web Frosted Glass Antigravity IA (HA Ingress).

Écoute uniquement sur `127.0.0.1:7683` derrière Nginx (`:7681`, filtré HA Ingress).
Gère l'historique persistant des sessions de chat dans `/data/webui/sessions.json`,
le streaming SSE temps réel depuis `agy -p ... --output-format stream-json`,
la découverte des modèles (`agy models`), l'état non sensible des MCP/plugins et
l'annulation des exécutions en cours.

Sécurité :
- Ne lit ni ne renvoie JAMAIS les jetons, en-têtes `Authorization` ou `secrets.yaml`.
- Applique `strip_ansi` et masquage des URLs/secrets sur toute sortie transmise au UI.
"""

import datetime
import hmac
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "127.0.0.1"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 7683
WEBUI_VERSION = "1.2.1"

CONFIG_DIR = "/homeassistant" if os.path.isdir("/homeassistant/packages") else "/config"
HOME_DIR = os.environ.get("HOME", "/data/home")
WEBUI_DATA_DIR = os.environ.get("ANTIGRAVITY_WEBUI_DATA_DIR", "/data/webui").strip() or "/data/webui"
SESSIONS_FILE = os.path.join(WEBUI_DATA_DIR, "sessions.json")
STATIC_INDEX = (
    "/usr/local/share/antigravity_webui/index.html"
    if os.path.isfile("/usr/local/share/antigravity_webui/index.html")
    else os.path.join(os.path.dirname(__file__), "static", "index.html")
)

DEFAULT_MODEL = os.environ.get("KAIZEN_AGY_MODEL", "").strip()
PRINT_TIMEOUT = int(os.environ.get("KAIZEN_AGY_TIMEOUT", "900") or "900")
PERM_REQUEST_TIMEOUT = int(os.environ.get("ANTIGRAVITY_WEBUI_PERM_TIMEOUT", "180") or "180")
INTERNAL_PERM_TOKEN = secrets.token_hex(32)

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
AUTH_ERR_RE = re.compile(
    r"(authentication required|not authenticated|please sign in|login required|no credentials|unauthenticated)",
    re.IGNORECASE,
)

SESSIONS_LOCK = threading.Lock()
SETTINGS_LOCK = threading.Lock()
PROCS_LOCK = threading.Lock()
STREAMS_LOCK = threading.Lock()
PERMS_LOCK = threading.Lock()

ACTIVE_PROCS: dict[str, subprocess.Popen] = {}
ACTIVE_STREAMS: dict[str, dict] = {}
PENDING_PERMS: dict[str, dict] = {}

MODELS_CACHE_LOCK = threading.Lock()
MODELS_CACHE: dict = {"ts": 0.0, "models": []}

UNSAFE_PERSIST_BINS = {
    "*",
    "rm",
    "rmdir",
    "dd",
    "mkfs",
    "fdisk",
    "parted",
    "shutdown",
    "reboot",
    "poweroff",
    "halt",
    "kill",
    "pkill",
    "killall",
    "chmod",
    "chown",
    "chgrp",
    "sudo",
    "su",
    "sh",
    "bash",
    "zsh",
    "dash",
    "eval",
    "exec",
    "docker",
    "ha",
}
SENSITIVE_PERSIST_MARKERS = (
    "secrets.yaml",
    "settings.json",
    "hooks.json",
    ".env",
    ".key",
    ".pem",
    ".p12",
    "oauth",
    "token",
    "/auth",
    "auth.json",
    "credentials",
)
SAFE_RULE_RE = re.compile(r"^(command|read_file|edit_file|write_file|mcp)\((.+)\)$")


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds")


def strip_ansi(text: str) -> str:
    cleaned = ANSI_RE.sub("", text or "")
    cleaned = re.sub(r"https?://[^\s@]+@", "https://***@", cleaned)
    return cleaned.strip()


def sanitize_short(text: str, max_len: int = 72) -> str:
    s = strip_ansi(text).replace("\n", " ").strip()
    low = s.lower()
    if any(k in low for k in ("secrets.yaml", "supervisor_token", "github_pat_", "password", "api_key", "bearer ")):
        if "secrets.yaml" in low:
            return "secrets.yaml"
        return "[masqué par sécurité]"
    return s[:max_len] + ("…" if len(s) > max_len else "")


def detect_agy_version() -> str:
    try:
        res = subprocess.run(["agy", "--version"], capture_output=True, text=True, timeout=5)
        if res.returncode == 0:
            lines = (res.stdout or res.stderr or "").strip().splitlines()
            return lines[0][:60] if lines else "ok"
    except Exception:
        pass
    return "inconnue"


AGY_VERSION = detect_agy_version()


def load_sessions() -> dict:
    os.makedirs(WEBUI_DATA_DIR, exist_ok=True)
    if os.path.isfile(SESSIONS_FILE):
        try:
            with open(SESSIONS_FILE, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_sessions(data: dict):
    os.makedirs(WEBUI_DATA_DIR, exist_ok=True)
    tmp = SESSIONS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SESSIONS_FILE)


def get_settings_file() -> str:
    override = os.environ.get("ANTIGRAVITY_SETTINGS_PATH", "").strip()
    if override:
        return override
    return os.path.join(os.environ.get("HOME", HOME_DIR), ".gemini", "antigravity-cli", "settings.json")


def get_hooks_file() -> str:
    """Retourne le chemin de `hooks.json` utilisé par `agy` (surchargeable en test)."""
    override = os.environ.get("ANTIGRAVITY_HOOKS_PATH", "").strip()
    if override:
        return override
    return os.path.join(os.environ.get("HOME", HOME_DIR), ".gemini", "config", "hooks.json")


def is_interactive_perm_hook_ready(proc_env: dict, hooks_path: str | None = None) -> tuple[bool, str]:
    """Vérifie strictement que le hook PreToolUse WebUI est actif, exécutable et configuré.

    Précondition obligatoire avant de passer `--dangerously-skip-permissions` à `agy -p` :
      1. Les variables `ANTIGRAVITY_WEBUI_PERM_URL`, `ANTIGRAVITY_WEBUI_PERM_TOKEN` et
         `ANTIGRAVITY_WEBUI_SESSION_ID` doivent être injectées dans l'environnement enfant.
      2. `hooks.json` doit exister, être un JSON valide et déclarer un hook `PreToolUse`
         non désactivé (`enabled` != False) avec un matcher global (`*`, `.*` ou vide)
         pointant vers un script `webui_perm_hook.py` existant et exécutable.

    Si cette vérification échoue, `webui.py` ne doit JAMAIS activer
    `--dangerously-skip-permissions`.
    """
    perm_url = str((proc_env or {}).get("ANTIGRAVITY_WEBUI_PERM_URL") or "").strip()
    perm_tok = str((proc_env or {}).get("ANTIGRAVITY_WEBUI_PERM_TOKEN") or "").strip()
    sess_id = str((proc_env or {}).get("ANTIGRAVITY_WEBUI_SESSION_ID") or "").strip()
    if not (perm_url and perm_tok and sess_id):
        return False, "variables ANTIGRAVITY_WEBUI_PERM_* incomplètes"

    cfg_path = hooks_path or get_hooks_file()
    if not os.path.isfile(cfg_path):
        return False, f"fichier hooks.json introuvable ({cfg_path})"

    try:
        with open(cfg_path, "r", encoding="utf-8") as fp:
            hooks_cfg = json.load(fp)
    except Exception as exc:
        return False, f"hooks.json illisible ({exc})"

    if not isinstance(hooks_cfg, dict):
        return False, "hooks.json invalide (objet JSON attendu)"

    hooks_dir = os.path.dirname(os.path.abspath(cfg_path))
    found_disabled = False
    found_non_executable = ""

    for hook_name, hook_spec in hooks_cfg.items():
        if not isinstance(hook_spec, dict):
            continue
        pre_groups = hook_spec.get("PreToolUse")
        if not isinstance(pre_groups, list):
            continue
        is_enabled = hook_spec.get("enabled", True) is not False

        for group in pre_groups:
            if not isinstance(group, dict):
                continue
            matcher = str(group.get("matcher", "")).strip()
            if matcher not in ("", "*", ".*"):
                continue
            handlers = group.get("hooks")
            if not isinstance(handlers, list):
                continue
            for handler in handlers:
                if not isinstance(handler, dict):
                    continue
                htype = str(handler.get("type") or "command").strip().lower()
                if htype != "command":
                    continue
                cmd_str = str(handler.get("command") or "").strip()
                if "webui_perm_hook.py" not in cmd_str:
                    continue
                if not is_enabled:
                    found_disabled = True
                    continue
                try:
                    tokens = shlex.split(cmd_str, posix=True)
                except ValueError:
                    continue
                script_tok = next((t for t in tokens if os.path.basename(t) == "webui_perm_hook.py"), "")
                if not script_tok:
                    continue
                script_path = os.path.expanduser(script_tok)
                if not os.path.isabs(script_path):
                    script_path = os.path.normpath(os.path.join(hooks_dir, script_path))
                if os.path.isfile(script_path) and os.access(script_path, os.X_OK):
                    return True, f"{hook_name}:{script_path}"
                found_non_executable = script_path

    if found_non_executable:
        return False, f"script hook absent ou non exécutable ({found_non_executable})"
    if found_disabled:
        return False, "hook PreToolUse webui_perm_hook.py désactivé (enabled: false)"
    return False, "aucun hook PreToolUse actif référençant webui_perm_hook.py"


def build_agy_command(
    prompt: str,
    conv_id: str,
    active_model: str,
    proc_env: dict,
    hooks_path: str | None = None,
) -> tuple[list[str], bool, str]:
    """Construit la ligne de commande `agy -p` avec arbitrage unique via PreToolUse.

    Passe `--dangerously-skip-permissions` UNIQUEMENT si `is_interactive_perm_hook_ready`
    confirme que `webui_perm_hook.py` est actif, exécutable et connecté à `webui.py`.
    Ainsi `webui_perm_hook.py` reste le décideur unique (plus de double rejet
    `user denied permission` après approbation dans le chat Web).
    """
    cmd = [
        "agy",
        "-p",
        prompt,
        "--output-format",
        "stream-json",
        "--print-timeout",
        f"{PRINT_TIMEOUT}s",
    ]
    hook_ready, hook_detail = is_interactive_perm_hook_ready(proc_env, hooks_path=hooks_path)
    if hook_ready:
        cmd.append("--dangerously-skip-permissions")
    else:
        print(
            f"[antigravity-webui] AVERTISSEMENT : hook PreToolUse inactif ({hook_detail}) — "
            "--dangerously-skip-permissions volontairement désactivé.",
            flush=True,
        )
    if conv_id:
        cmd.extend(["--conversation", conv_id])
    if active_model:
        cmd.extend(["--model", active_model])
    return cmd, hook_ready, hook_detail


def is_safe_persist_rule(rule: str) -> bool:
    """Vérifie qu'une règle candidate à `permissions.allow` reste bornée et sûre."""
    m = SAFE_RULE_RE.match((rule or "").strip())
    if not m:
        return False
    action = m.group(1)
    target = m.group(2).strip()
    if not target or target == "*":
        return False
    if action == "command":
        return bool(re.match(r"^[A-Za-z0-9._+-]+$", target)) and target not in UNSAFE_PERSIST_BINS
    if action in ("read_file", "edit_file", "write_file"):
        low = target.lower()
        return target.startswith("/") and not any(mk in low for mk in SENSITIVE_PERSIST_MARKERS)
    if action == "mcp":
        return "/" in target and not target.startswith("*/")
    return False


def persist_allow_rules(rules: list[str]) -> list[str]:
    """Ajoute de façon atomique les règles validées dans `settings.json` (`permissions.allow`)."""
    valid_rules = [str(r).strip() for r in (rules or []) if is_safe_persist_rule(str(r))]
    if not valid_rules:
        return []
    settings_path = get_settings_file()
    added: list[str] = []
    with SETTINGS_LOCK:
        try:
            with open(settings_path, "r", encoding="utf-8") as fp:
                settings = json.load(fp)
            if not isinstance(settings, dict):
                settings = {}
        except Exception:
            settings = {}

        perms = settings.setdefault("permissions", {})
        if not isinstance(perms, dict):
            perms = {}
            settings["permissions"] = perms
        allow = perms.setdefault("allow", [])
        if not isinstance(allow, list):
            allow = []
            perms["allow"] = allow

        changed = False
        for rule in valid_rules:
            if rule not in allow:
                allow.append(rule)
                changed = True
            added.append(rule)

        if changed:
            os.makedirs(os.path.dirname(settings_path), exist_ok=True)
            tmp = settings_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fp:
                json.dump(settings, fp, ensure_ascii=False, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, settings_path)
    return added


def deny_pending_for_session(sid: str, reason: str):
    """Débloque et nettoie immédiatement toutes les demandes en attente d'une session terminée/annulée."""
    to_notify: list[tuple[dict, dict | None]] = []
    with PERMS_LOCK:
        for req_id, entry in list(PENDING_PERMS.items()):
            if entry.get("session_id") == sid:
                PENDING_PERMS.pop(req_id, None)
                if not entry.get("resolved"):
                    entry["resolved"] = True
                    entry["decision"] = "deny"
                    entry["reason"] = reason
                    if entry.get("record") is not None:
                        entry["record"]["status"] = "deny"
                        entry["record"]["decision"] = "deny"
                        entry["record"]["reason"] = reason
                    entry["event"].set()
                    with STREAMS_LOCK:
                        stream = ACTIVE_STREAMS.get(sid)
                    to_notify.append((entry, stream))

    for entry, stream in to_notify:
        if stream:
            try:
                stream["send"](
                    "permission_resolved",
                    {
                        "request_id": entry["request_id"],
                        "session_id": sid,
                        "decision": "deny",
                        "status": "deny",
                        "reason": reason,
                        "persisted_rules": [],
                    },
                )
            except Exception:
                pass


def get_models_cached() -> list[dict]:
    with MODELS_CACHE_LOCK:
        if MODELS_CACHE["models"] and (time.monotonic() - MODELS_CACHE["ts"] < 300):
            return list(MODELS_CACHE["models"])

    models = []
    try:
        res = subprocess.run(
            ["agy", "models"],
            cwd=CONFIG_DIR,
            capture_output=True,
            text=True,
            timeout=15,
        )
        for raw_line in (res.stdout or "").splitlines():
            line = strip_ansi(raw_line)
            if not line or line.lower().startswith("fetching"):
                continue
            if "\t" in line:
                slug, label = line.split("\t", 1)
                slug = slug.strip()
                label = label.strip()
                if slug:
                    models.append({"id": slug, "name": label or slug})
    except Exception:
        pass

    if models:
        with MODELS_CACHE_LOCK:
            MODELS_CACHE["ts"] = time.monotonic()
            MODELS_CACHE["models"] = models
    return models


def get_runtime_info() -> dict:
    """Retourne uniquement des métadonnées non sensibles (noms de serveurs MCP et plugins)."""
    mcp_servers: list[str] = []
    mcp_file = os.path.join(HOME_DIR, ".gemini", "config", "mcp_config.json")
    if os.path.isfile(mcp_file):
        try:
            with open(mcp_file, "r", encoding="utf-8") as fp:
                cfg = json.load(fp)
            servers = cfg.get("mcpServers") or {}
            if isinstance(servers, dict):
                mcp_servers = sorted(str(k) for k in servers.keys())
        except Exception:
            pass

    plugins: list[dict] = []
    try:
        res = subprocess.run(
            ["agy", "plugin", "list", "--json"],
            cwd=CONFIG_DIR,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode == 0 and (res.stdout or "").strip().startswith("["):
            raw_plugins = json.loads(res.stdout)
            for p in raw_plugins:
                if isinstance(p, dict) and p.get("name"):
                    plugins.append(
                        {
                            "name": str(p.get("name")),
                            "enabled": bool(p.get("enabled", True)),
                            "version": str(p.get("version", "")),
                        }
                    )
    except Exception:
        pass

    if not plugins:
        pdir = os.path.join(HOME_DIR, ".gemini", "config", "plugins")
        if os.path.isdir(pdir):
            for entry in sorted(os.listdir(pdir)):
                if os.path.isdir(os.path.join(pdir, entry)):
                    plugins.append({"name": entry, "enabled": True, "version": ""})

    return {
        "agy_version": AGY_VERSION,
        "webui_version": WEBUI_VERSION,
        "mcp_servers": mcp_servers,
        "plugins": plugins,
        "default_model": DEFAULT_MODEL,
        "workspace": CONFIG_DIR,
    }


def format_tool_label(step_update: dict) -> str:
    """Traduit un événement outil NDJSON d'`agy` en libellé lisible et sans secret."""
    tool_name = (step_update.get("tool_name") or "").strip()
    tool_info = step_update.get("tool_info") or {}
    params = tool_info.get("parameters") if isinstance(tool_info, dict) else {}
    if not isinstance(params, dict):
        params = {}

    path_arg = params.get("Path") or params.get("path") or params.get("TargetFile") or params.get("DirectoryPath") or ""
    short_path = os.path.basename(str(path_arg).rstrip("/")) if path_arg else ""

    if tool_name in ("read_file", "view_file"):
        return f"📖 Lecture : {sanitize_short(short_path or str(path_arg))}" if (short_path or path_arg) else "📖 Lecture de fichier"
    if tool_name in ("edit_file", "write_file", "write_to_file", "replace_file_content", "multi_replace_file_content"):
        return f"✏️ Édition : {sanitize_short(short_path or str(path_arg))}" if (short_path or path_arg) else "✏️ Édition de fichier"
    if tool_name in ("run_command", "command"):
        cmd_str = str(params.get("CommandLine") or params.get("command") or "")
        return f"🛠️ Commande : {sanitize_short(cmd_str, 56)}" if cmd_str else "🛠️ Exécution commande"
    if tool_name in ("grep_search", "find_by_name", "list_dir"):
        q = params.get("Query") or params.get("Pattern") or short_path or ""
        return f"🔍 Recherche : {sanitize_short(str(q), 52)}" if q else "🔍 Recherche dans l'espace"
    if tool_name in ("call_mcp_tool", "McpTool") or "__" in tool_name:
        srv = params.get("ServerName", "")
        t = params.get("ToolName", "")
        target = f"{srv}.{t}".strip(".") if (srv or t) else tool_name
        return f"🔌 MCP : {sanitize_short(target, 52)}"
    return f"🧰 {sanitize_short(tool_name or 'Outil', 44)}"


class WebUIHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 262144)).decode("utf-8", errors="ignore")
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def _send_json(self, code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_sse(self, event: str, payload: dict):
        chunk = f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
        self.wfile.write(chunk)
        self.wfile.flush()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            try:
                with open(STATIC_INDEX, "rb") as fp:
                    body = fp.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                # Anti-cache strict pour Safari / iOS HA Companion WKWebView
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError as err:
                self._send_json(500, {"error": f"index.html introuvable: {err}"})
            return

        if path == "/api/info":
            self._send_json(200, get_runtime_info())
            return

        if path == "/api/models":
            self._send_json(200, {"models": get_models_cached()})
            return

        if path == "/api/sessions":
            with SESSIONS_LOCK:
                sessions = load_sessions()
                items = []
                for sid, s in sessions.items():
                    items.append(
                        {
                            "id": sid,
                            "title": s.get("title", "Nouvelle conversation"),
                            "conversation_id": s.get("conversation_id", ""),
                            "model": s.get("model", ""),
                            "updated_at": s.get("updated_at", ""),
                            "message_count": len(s.get("messages") or []),
                        }
                    )
            items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
            self._send_json(200, {"sessions": items})
            return

        if path.startswith("/api/sessions/"):
            sid = urllib.parse.unquote(path[len("/api/sessions/") :]).strip("/")
            with SESSIONS_LOCK:
                sessions = load_sessions()
                sess = sessions.get(sid)
            if not sess:
                self._send_json(404, {"error": "session_not_found"})
                return
            self._send_json(200, sess)
            return

        if path == "/api/permissions/pending":
            q = urllib.parse.parse_qs(parsed.query)
            filter_sid = (q.get("session_id") or [""])[0].strip()
            now_mono = time.monotonic()
            items = []
            with PERMS_LOCK:
                for entry in PENDING_PERMS.values():
                    if entry.get("resolved"):
                        continue
                    if filter_sid and entry.get("session_id") != filter_sid:
                        continue
                    deadline_mono = float(entry.get("deadline_monotonic") or (now_mono + entry["timeout_seconds"]))
                    remaining_sec = max(0, int(round(deadline_mono - now_mono)))
                    items.append(
                        {
                            "request_id": entry["request_id"],
                            "session_id": entry["session_id"],
                            "tool_name": entry["tool_name"],
                            "summary": entry["summary"],
                            "detail": entry["detail"],
                            "allow_always_supported": entry["allow_always_supported"],
                            "suggested_rules": list(entry["suggested_rules"]),
                            "created_at": entry["created_at"],
                            "timeout_seconds": entry["timeout_seconds"],
                            "remaining_seconds": remaining_sec,
                        }
                    )
            items.sort(key=lambda x: x.get("created_at", ""))
            self._send_json(200, {"pending": items})
            return

        self._send_json(404, {"error": "not_found"})

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/sessions/"):
            sid = urllib.parse.unquote(path[len("/api/sessions/") :]).strip("/")
            with SESSIONS_LOCK:
                sessions = load_sessions()
                removed = sessions.pop(sid, None) is not None
                if removed:
                    save_sessions(sessions)
            self._send_json(200 if removed else 404, {"deleted": removed})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/cancel":
            body = self._read_json()
            sid = (body.get("session_id") or "").strip()
            stopped = False
            with PROCS_LOCK:
                proc = ACTIVE_PROCS.get(sid)
                if proc and proc.poll() is None:
                    try:
                        proc.terminate()
                        stopped = True
                    except Exception:
                        pass
            if sid:
                deny_pending_for_session(sid, "Exécution annulée par l'utilisateur.")
            self._send_json(200, {"stopped": stopped})
            return

        if path == "/internal/permission-request":
            provided_tok = (self.headers.get("X-WebUI-Perm-Token") or "").strip()
            if not provided_tok or not hmac.compare_digest(provided_tok, INTERNAL_PERM_TOKEN):
                self._send_json(403, {"error": "forbidden"})
                return

            body = self._read_json()
            sid = (body.get("session_id") or "").strip()
            tool_name = sanitize_short(str(body.get("tool_name") or "outil"), 48)
            summary = sanitize_short(str(body.get("summary") or "Autorisation requise"), 120)
            detail = strip_ansi(str(body.get("detail") or ""))[:1500]
            allow_always_supported = bool(body.get("allow_always_supported", False))
            suggested_rules = [
                str(r).strip()
                for r in (body.get("suggested_rules") or [])
                if is_safe_persist_rule(str(r))
            ]
            if not suggested_rules:
                allow_always_supported = False

            with STREAMS_LOCK:
                stream = ACTIVE_STREAMS.get(sid)
            if not stream:
                self._send_json(
                    200,
                    {"decision": "deny", "reason": "Aucun flux Web actif pour valider la demande."},
                )
                return

            req_id = str(uuid.uuid4())
            ev = threading.Event()
            deadline = time.monotonic() + PERM_REQUEST_TIMEOUT
            record = {
                "request_id": req_id,
                "tool_name": tool_name,
                "summary": summary,
                "detail": detail,
                "allow_always_supported": allow_always_supported,
                "suggested_rules": suggested_rules,
                "status": "pending",
                "decision": "",
                "reason": "",
                "created_at": now_iso(),
                "timeout_seconds": PERM_REQUEST_TIMEOUT,
            }
            entry = {
                "request_id": req_id,
                "session_id": sid,
                "tool_name": tool_name,
                "summary": summary,
                "detail": detail,
                "allow_always_supported": allow_always_supported,
                "suggested_rules": suggested_rules,
                "created_at": record["created_at"],
                "timeout_seconds": PERM_REQUEST_TIMEOUT,
                "deadline_monotonic": deadline,
                "event": ev,
                "resolved": False,
                "decision": "deny",
                "reason": "",
                "record": record,
            }
            with PERMS_LOCK:
                PENDING_PERMS[req_id] = entry
                stream["perms"].append(record)

            # Envoi SSE immédiat : si la socket SSE a été suspendue par iOS (WKWebView),
            # on conserve tout de même la demande dans PENDING_PERMS jusqu'à résolution
            # via `/api/permissions/pending` + `/api/permission-response` ou expiration.
            try:
                stream["send"](
                    "permission_request",
                    {
                        "request_id": req_id,
                        "session_id": sid,
                        "tool_name": tool_name,
                        "summary": summary,
                        "detail": detail,
                        "allow_always_supported": allow_always_supported,
                        "suggested_rules": suggested_rules,
                        "timeout_seconds": PERM_REQUEST_TIMEOUT,
                        "remaining_seconds": PERM_REQUEST_TIMEOUT,
                    },
                )
            except Exception:
                pass

            while not ev.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if ev.wait(timeout=min(15.0, remaining)):
                    break
                try:
                    stream["keepalive"]()
                except Exception:
                    # Flux SSE coupé (ex. iOS en arrière-plan) : on continue d'attendre
                    # la réponse utilisateur jusqu'à `deadline` ou fin/annulation du process.
                    pass

            timed_out = False
            with PERMS_LOCK:
                PENDING_PERMS.pop(req_id, None)
                if not entry["resolved"]:
                    entry["resolved"] = True
                    entry["decision"] = "deny"
                    entry["reason"] = f"Délai d'autorisation expiré ({PERM_REQUEST_TIMEOUT} s)."
                    timed_out = True
                final_decision = entry["decision"]
                final_reason = entry["reason"]

            if timed_out:
                record["status"] = "timeout"
                record["decision"] = "deny"
                record["reason"] = final_reason
                try:
                    stream["send"](
                        "permission_resolved",
                        {
                            "request_id": req_id,
                            "session_id": sid,
                            "decision": "deny",
                            "status": "timeout",
                            "reason": final_reason,
                            "persisted_rules": [],
                        },
                    )
                except Exception:
                    pass

            self._send_json(200, {"decision": final_decision, "reason": final_reason})
            return

        if path == "/api/permission-response":
            body = self._read_json()
            req_id = (body.get("request_id") or "").strip()
            decision = (body.get("decision") or "").strip().lower()
            if not req_id or decision not in ("allow_once", "allow_always", "deny"):
                self._send_json(400, {"error": "invalid_permission_response"})
                return

            persisted_rules: list[str] = []
            with PERMS_LOCK:
                entry = PENDING_PERMS.get(req_id)
                if not entry or entry.get("resolved"):
                    self._send_json(404, {"error": "permission_not_found_or_expired"})
                    return
                sid = entry["session_id"]
                if decision == "allow_always" and not entry.get("allow_always_supported"):
                    decision = "allow_once"
                if decision == "allow_always":
                    persisted_rules = persist_allow_rules(entry.get("suggested_rules") or [])
                reason = "" if decision != "deny" else "Autorisation refusée par l'utilisateur."
                entry["resolved"] = True
                entry["decision"] = decision
                entry["reason"] = reason
                rec = entry.get("record")
                if rec is not None:
                    rec["status"] = decision
                    rec["decision"] = decision
                    rec["reason"] = reason
                    rec["persisted_rules"] = persisted_rules
                entry["event"].set()

            with STREAMS_LOCK:
                stream = ACTIVE_STREAMS.get(sid)
            if stream:
                try:
                    stream["send"](
                        "permission_resolved",
                        {
                            "request_id": req_id,
                            "session_id": sid,
                            "decision": decision,
                            "status": decision,
                            "reason": reason,
                            "persisted_rules": persisted_rules,
                        },
                    )
                except Exception:
                    pass

            self._send_json(
                200,
                {
                    "ok": True,
                    "request_id": req_id,
                    "decision": decision,
                    "persisted_rules": persisted_rules,
                },
            )
            return

        if path == "/api/chat":
            body = self._read_json()
            prompt = (body.get("prompt") or "").strip()
            if not prompt:
                self._send_json(400, {"error": "empty_prompt"})
                return

            sid = (body.get("session_id") or "").strip() or str(uuid.uuid4())
            req_model = (body.get("model") or "").strip()

            with SESSIONS_LOCK:
                sessions = load_sessions()
                sess = sessions.get(sid)
                if not sess:
                    clean_title = " ".join(prompt.split())[:60] or "Nouvelle conversation"
                    sess = {
                        "id": sid,
                        "title": clean_title,
                        "conversation_id": "",
                        "model": req_model or DEFAULT_MODEL,
                        "created_at": now_iso(),
                        "updated_at": now_iso(),
                        "messages": [],
                    }
                    sessions[sid] = sess
                elif req_model:
                    sess["model"] = req_model

                conv_id = (sess.get("conversation_id") or "").strip()
                active_model = req_model or (sess.get("model") or "").strip() or DEFAULT_MODEL
                sess["messages"].append(
                    {
                        "role": "user",
                        "text": prompt,
                        "created_at": now_iso(),
                    }
                )
                sess["updated_at"] = now_iso()
                save_sessions(sessions)

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()

            sse_lock = threading.Lock()
            client_gone = False
            perms_seen: list[dict] = []

            def send_sse_threadsafe(ev_name: str, payload: dict):
                nonlocal client_gone
                if client_gone:
                    return
                with sse_lock:
                    if client_gone:
                        return
                    try:
                        self._send_sse(ev_name, payload)
                    except (BrokenPipeError, OSError):
                        client_gone = True
                        raise

            def send_keepalive_threadsafe():
                nonlocal client_gone
                if client_gone:
                    raise BrokenPipeError("client gone")
                with sse_lock:
                    if client_gone:
                        raise BrokenPipeError("client gone")
                    try:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, OSError):
                        client_gone = True
                        raise

            stream_entry = {
                "send": send_sse_threadsafe,
                "keepalive": send_keepalive_threadsafe,
                "perms": perms_seen,
            }
            with STREAMS_LOCK:
                ACTIVE_STREAMS[sid] = stream_entry

            try:
                send_sse_threadsafe("session", {"session_id": sid, "title": sess["title"], "model": active_model})
            except (BrokenPipeError, OSError):
                with STREAMS_LOCK:
                    if ACTIVE_STREAMS.get(sid) is stream_entry:
                        ACTIVE_STREAMS.pop(sid, None)
                return

            listen_port = getattr(self.server, "server_port", PORT)
            proc_env = os.environ.copy()
            proc_env["ANTIGRAVITY_WEBUI_SESSION_ID"] = sid
            proc_env["ANTIGRAVITY_WEBUI_PERM_URL"] = f"http://{HOST}:{listen_port}/internal/permission-request"
            proc_env["ANTIGRAVITY_WEBUI_PERM_TOKEN"] = INTERNAL_PERM_TOKEN

            cmd, _, _ = build_agy_command(
                prompt=prompt,
                conv_id=conv_id,
                active_model=active_model,
                proc_env=proc_env,
            )

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=CONFIG_DIR,
                    env=proc_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
            except Exception as spawn_exc:
                err_spawn = f"Impossible de lancer agy : {spawn_exc}"
                with STREAMS_LOCK:
                    if ACTIVE_STREAMS.get(sid) is stream_entry:
                        ACTIVE_STREAMS.pop(sid, None)
                if not client_gone:
                    try:
                        send_sse_threadsafe(
                            "error",
                            {
                                "session_id": sid,
                                "error": err_spawn,
                                "status": "ERROR",
                                "returncode": -1,
                                "auth_required": False,
                            },
                        )
                        send_sse_threadsafe(
                            "done",
                            {
                                "session_id": sid,
                                "conversation_id": conv_id,
                                "response": "",
                                "status": "ERROR",
                                "error": err_spawn,
                                "auth_required": False,
                                "duration_seconds": None,
                                "usage": {},
                            },
                        )
                    except (BrokenPipeError, OSError):
                        pass
                return
            with PROCS_LOCK:
                ACTIVE_PROCS[sid] = proc

            stderr_chunks: list[str] = []

            def _read_err():
                try:
                    stderr_chunks.append(proc.stderr.read() or "")
                except Exception:
                    pass

            th_err = threading.Thread(target=_read_err, daemon=True)
            th_err.start()

            tools_seen: dict[int, dict] = {}
            text_chunks: list[str] = []
            result_obj: dict = {}
            new_conv_id = conv_id

            try:
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue

                    ev_type = ev.get("event", "")
                    if ev.get("conversation_id"):
                        new_conv_id = str(ev["conversation_id"])

                    if ev_type == "step_update":
                        su = ev.get("step_update") or {}
                        if su.get("conversation_id"):
                            new_conv_id = str(su["conversation_id"])

                        delta = su.get("text_delta")
                        if isinstance(delta, str) and delta:
                            text_chunks.append(delta)
                            if not client_gone:
                                try:
                                    send_sse_threadsafe("delta", {"text": delta})
                                except (BrokenPipeError, OSError):
                                    pass

                        if su.get("step_type") == "tool":
                            idx = int(su.get("step_index") or 0)
                            st = su.get("state") or "ACTIVE"
                            tname = su.get("tool_name") or ""
                            dur = su.get("duration_seconds")
                            label = format_tool_label(su)
                            entry = {
                                "step_index": idx,
                                "state": st,
                                "tool_name": tname,
                                "label": label,
                                "duration_seconds": dur,
                            }
                            tools_seen[idx] = entry
                            if not client_gone:
                                try:
                                    send_sse_threadsafe("tool", entry)
                                except (BrokenPipeError, OSError):
                                    pass

                    elif ev_type == "result":
                        result_obj = ev.get("result") or {}
                        if result_obj.get("conversation_id"):
                            new_conv_id = str(result_obj["conversation_id"])

                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            except Exception as exc:
                result_obj.setdefault("status", "ERROR")
                result_obj.setdefault("error", str(exc))
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
            finally:
                with PROCS_LOCK:
                    if ACTIVE_PROCS.get(sid) is proc:
                        ACTIVE_PROCS.pop(sid, None)
                deny_pending_for_session(sid, "Exécution terminée.")
                with STREAMS_LOCK:
                    if ACTIVE_STREAMS.get(sid) is stream_entry:
                        ACTIVE_STREAMS.pop(sid, None)
                th_err.join(timeout=3)

            raw_stderr = strip_ansi("".join(stderr_chunks))
            final_text = result_obj.get("response") or "".join(text_chunks)
            final_text = ANSI_RE.sub("", final_text).strip()
            err_msg = strip_ansi(result_obj.get("error") or "")
            nonzero_exit = proc.returncode not in (0, None)
            if nonzero_exit and not err_msg:
                err_msg = raw_stderr[-800:] or f"Processus agy interrompu (code retour {proc.returncode})."
            elif not final_text and not err_msg:
                err_msg = raw_stderr[-800:] or "Antigravity s'est terminé sans réponse texte finale."
            elif not final_text and raw_stderr and "denied" in raw_stderr.lower():
                err_msg = raw_stderr[-600:]

            status_val = result_obj.get("status") or ("ERROR" if (nonzero_exit or (not final_text and err_msg)) else "SUCCESS")
            if nonzero_exit and status_val == "SUCCESS":
                status_val = "ERROR"
            auth_req = bool(AUTH_ERR_RE.search(f"{err_msg}\n{raw_stderr}"))
            ordered_tools = [tools_seen[k] for k in sorted(tools_seen.keys())]
            with PERMS_LOCK:
                perms_snapshot = list(perms_seen)

            with SESSIONS_LOCK:
                sessions = load_sessions()
                sess = sessions.get(sid)
                if sess:
                    if new_conv_id:
                        sess["conversation_id"] = new_conv_id
                    sess["updated_at"] = now_iso()
                    sess["messages"].append(
                        {
                            "role": "assistant",
                            "text": final_text,
                            "error": err_msg,
                            "status": status_val,
                            "tools": ordered_tools,
                            "permissions": perms_snapshot,
                            "duration_seconds": result_obj.get("duration_seconds"),
                            "usage": result_obj.get("usage") or {},
                            "created_at": now_iso(),
                        }
                    )
                    save_sessions(sessions)

            if not client_gone:
                try:
                    # Émettre un événement SSE `error` explicite en cas de sortie en erreur
                    # ou d'absence de réponse finale, avant de clôturer avec `done`.
                    if err_msg or nonzero_exit or not final_text:
                        send_sse_threadsafe(
                            "error",
                            {
                                "session_id": sid,
                                "error": err_msg or "Flux interrompu sans réponse finale.",
                                "status": status_val,
                                "returncode": proc.returncode,
                                "auth_required": auth_req,
                            },
                        )
                    send_sse_threadsafe(
                        "done",
                        {
                            "session_id": sid,
                            "conversation_id": new_conv_id,
                            "response": final_text,
                            "status": status_val,
                            "error": err_msg,
                            "auth_required": auth_req,
                            "duration_seconds": result_obj.get("duration_seconds"),
                            "usage": result_obj.get("usage") or {},
                        },
                    )
                except (BrokenPipeError, OSError):
                    pass
            return

        self._send_json(404, {"error": "not_found"})


def main():
    os.makedirs(WEBUI_DATA_DIR, exist_ok=True)
    os.chmod(WEBUI_DATA_DIR, 0o700)
    print(f"[antigravity-webui] Ready on http://{HOST}:{PORT} (agy={AGY_VERSION})", flush=True)
    server = ThreadingHTTPServer((HOST, PORT), WebUIHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
