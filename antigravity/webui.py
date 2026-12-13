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
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "127.0.0.1"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 7683

CONFIG_DIR = "/homeassistant" if os.path.isdir("/homeassistant/packages") else "/config"
HOME_DIR = os.environ.get("HOME", "/data/home")
WEBUI_DATA_DIR = "/data/webui"
SESSIONS_FILE = os.path.join(WEBUI_DATA_DIR, "sessions.json")
STATIC_INDEX = (
    "/usr/local/share/antigravity_webui/index.html"
    if os.path.isfile("/usr/local/share/antigravity_webui/index.html")
    else os.path.join(os.path.dirname(__file__), "static", "index.html")
)

DEFAULT_MODEL = os.environ.get("KAIZEN_AGY_MODEL", "").strip()
PRINT_TIMEOUT = int(os.environ.get("KAIZEN_AGY_TIMEOUT", "900") or "900")

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
AUTH_ERR_RE = re.compile(
    r"(authentication required|not authenticated|please sign in|login required|no credentials|unauthenticated)",
    re.IGNORECASE,
)

SESSIONS_LOCK = threading.Lock()
PROCS_LOCK = threading.Lock()
ACTIVE_PROCS: dict[str, subprocess.Popen] = {}

MODELS_CACHE_LOCK = threading.Lock()
MODELS_CACHE: dict = {"ts": 0.0, "models": []}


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
                self.send_header("Cache-Control", "no-store")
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
            self._send_json(200, {"stopped": stopped})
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

            try:
                self._send_sse("session", {"session_id": sid, "title": sess["title"], "model": active_model})
            except BrokenPipeError:
                return

            cmd = [
                "agy",
                "-p",
                prompt,
                "--output-format",
                "stream-json",
                "--print-timeout",
                f"{PRINT_TIMEOUT}s",
            ]
            if conv_id:
                cmd.extend(["--conversation", conv_id])
            if active_model:
                cmd.extend(["--model", active_model])

            proc = subprocess.Popen(
                cmd,
                cwd=CONFIG_DIR,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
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
            client_gone = False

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
                                    self._send_sse("delta", {"text": delta})
                                except BrokenPipeError:
                                    client_gone = True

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
                                    self._send_sse("tool", entry)
                                except BrokenPipeError:
                                    client_gone = True

                    elif ev_type == "result":
                        result_obj = ev.get("result") or {}
                        if result_obj.get("conversation_id"):
                            new_conv_id = str(result_obj["conversation_id"])

                proc.wait(timeout=10)
            except Exception as exc:
                result_obj.setdefault("status", "ERROR")
                result_obj.setdefault("error", str(exc))
                try:
                    proc.kill()
                except Exception:
                    pass
            finally:
                with PROCS_LOCK:
                    if ACTIVE_PROCS.get(sid) is proc:
                        ACTIVE_PROCS.pop(sid, None)
                th_err.join(timeout=3)

            raw_stderr = strip_ansi("".join(stderr_chunks))
            final_text = result_obj.get("response") or "".join(text_chunks)
            final_text = ANSI_RE.sub("", final_text).strip()
            err_msg = strip_ansi(result_obj.get("error") or "")
            if not err_msg and proc.returncode not in (0, None) and not final_text:
                err_msg = raw_stderr[-800:] or f"Code retour agy = {proc.returncode}"
            elif not final_text and raw_stderr and "denied" in raw_stderr.lower():
                err_msg = raw_stderr[-600:]

            status_val = result_obj.get("status") or ("SUCCESS" if proc.returncode == 0 else "ERROR")
            auth_req = bool(AUTH_ERR_RE.search(f"{err_msg}\n{raw_stderr}"))
            ordered_tools = [tools_seen[k] for k in sorted(tools_seen.keys())]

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
                            "duration_seconds": result_obj.get("duration_seconds"),
                            "usage": result_obj.get("usage") or {},
                            "created_at": now_iso(),
                        }
                    )
                    save_sessions(sessions)

            if not client_gone:
                try:
                    self._send_sse(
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
                except BrokenPipeError:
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
