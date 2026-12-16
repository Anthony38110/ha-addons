#!/usr/bin/env python3
"""Suite de tests unitaires — Autorisations interactives WebUI Antigravity (v1.2.1).

Couvre :
  1. Fail-closed strict (`exit 0` + `decision == "deny"`) du hook `webui_perm_hook.py`
     sur exception interne, JSON invalide, contexte env incomplet, timeout HTTP et
     endpoint injoignable.
  2. Auto-refus immédiat (sans aucun appel HTTP vers `/internal/permission-request`)
     sur les chemins protégés en dur (`settings.json`, `secrets.yaml`, `*.key`)
     et sur les règles `permissions.deny`.
  3. Relecture dynamique de `settings.json` à chaque invocation du hook (effet
     immédiat de "Toujours autoriser" dès l'outil suivant) et filtrage protojson strict.
  4. Précondition `--dangerously-skip-permissions` dans `webui.py` : activée
     uniquement si le hook `PreToolUse` est présent, actif et exécutable dans
     `hooks.json` ET que l'environnement `ANTIGRAVITY_WEBUI_PERM_*` est complet.
  5. En-têtes anti-cache stricts sur `/` et `/index.html`, gestion simultanée de
     plusieurs permissions parallèles dans `/api/permissions/pending` et événement
     SSE `error` explicite si `agy -p` se termine en erreur ou sans réponse finale.
"""

import importlib.util
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
HOOK_PATH = os.path.join(HERE, "webui_perm_hook.py")
WEBUI_PATH = os.path.join(HERE, "webui.py")


def load_module(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestHookFailClosedAndHardGuards(unittest.TestCase):
    """Tests unitaires et sous-processus sur `webui_perm_hook.py`."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.settings_path = os.path.join(self.tmpdir.name, "settings.json")
        self._write_settings(
            {
                "permissions": {
                    "allow": ["command(git)", "read_file(/homeassistant)"],
                    "ask": ["command(systemctl)"],
                    "deny": ["command(rm -rf /)", "read_file(/etc/shadow)"],
                }
            }
        )
        self.hook = load_module("webui_perm_hook_test", HOOK_PATH)

    def tearDown(self):
        self.tmpdir.cleanup()

    def _write_settings(self, data: dict):
        with open(self.settings_path, "w", encoding="utf-8") as fp:
            json.dump(data, fp)

    def _run_hook_subproc(self, stdin_text: str, extra_env: dict) -> tuple[int, dict]:
        env = os.environ.copy()
        for k in (
            "ANTIGRAVITY_WEBUI_PERM_URL",
            "ANTIGRAVITY_WEBUI_SESSION_ID",
            "ANTIGRAVITY_WEBUI_PERM_TOKEN",
            "ANTIGRAVITY_SETTINGS_PATH",
            "ANTIGRAVITY_WEBUI_HOOK_HTTP_TIMEOUT",
        ):
            env.pop(k, None)
        env["ANTIGRAVITY_SETTINGS_PATH"] = self.settings_path
        env.update(extra_env)
        proc = subprocess.run(
            [sys.executable, HOOK_PATH],
            input=stdin_text,
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"Hook doit toujours quitter avec exit 0 (stderr={proc.stderr})")
        parsed = json.loads(proc.stdout.strip())
        # Contrat protojson strict : aucune clé hors liste blanche
        self.assertTrue(
            set(parsed.keys()).issubset({"decision", "reason", "permissionOverrides", "overwrite"}),
            f"Clé protojson inconnue détectée: {parsed}",
        )
        return proc.returncode, parsed

    def test_outside_webui_passthrough(self):
        payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "uname -a"}}}
        rc, out = self._run_hook_subproc(json.dumps(payload), {})
        self.assertEqual(rc, 0)
        self.assertEqual(out, {})

    def test_partial_env_is_fail_closed(self):
        payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "uname -a"}}}
        rc, out = self._run_hook_subproc(
            json.dumps(payload),
            {"ANTIGRAVITY_WEBUI_PERM_URL": "http://127.0.0.1:1/internal/permission-request"},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.get("decision"), "deny")

    def test_invalid_stdin_json_is_fail_closed(self):
        rc, out = self._run_hook_subproc(
            "{not-valid-json",
            {
                "ANTIGRAVITY_WEBUI_PERM_URL": "http://127.0.0.1:1/internal/permission-request",
                "ANTIGRAVITY_WEBUI_SESSION_ID": "sess-1",
                "ANTIGRAVITY_WEBUI_PERM_TOKEN": "tok-1",
            },
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.get("decision"), "deny")

    def test_unreachable_endpoint_is_fail_closed(self):
        dead_port = find_free_port()
        payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "uname -a"}}}
        rc, out = self._run_hook_subproc(
            json.dumps(payload),
            {
                "ANTIGRAVITY_WEBUI_PERM_URL": f"http://127.0.0.1:{dead_port}/internal/permission-request",
                "ANTIGRAVITY_WEBUI_SESSION_ID": "sess-1",
                "ANTIGRAVITY_WEBUI_PERM_TOKEN": "tok-1",
                "ANTIGRAVITY_WEBUI_HOOK_HTTP_TIMEOUT": "1",
            },
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.get("decision"), "deny")

    def test_http_timeout_is_fail_closed(self):
        release = threading.Event()

        class SlowHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                release.wait(timeout=3)
                self.send_response(200)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "uname -a"}}}
            rc, out = self._run_hook_subproc(
                json.dumps(payload),
                {
                    "ANTIGRAVITY_WEBUI_PERM_URL": f"http://127.0.0.1:{srv.server_port}/internal/permission-request",
                    "ANTIGRAVITY_WEBUI_SESSION_ID": "sess-timeout",
                    "ANTIGRAVITY_WEBUI_PERM_TOKEN": "tok-timeout",
                    "ANTIGRAVITY_WEBUI_HOOK_HTTP_TIMEOUT": "0.4",
                },
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out.get("decision"), "deny")
        finally:
            release.set()
            srv.shutdown()
            srv.server_close()

    def test_internal_base_exception_in_main_is_fail_closed(self):
        buf = io.StringIO()
        env = {
            "ANTIGRAVITY_WEBUI_PERM_URL": "http://127.0.0.1:9999/internal/permission-request",
            "ANTIGRAVITY_WEBUI_SESSION_ID": "sess-exc",
            "ANTIGRAVITY_WEBUI_PERM_TOKEN": "tok-exc",
            "ANTIGRAVITY_SETTINGS_PATH": self.settings_path,
        }
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch.object(sys, "stdin", io.StringIO('{"toolCall":{"name":"run_command","args":{"CommandLine":"uname"}}}')),
            mock.patch.object(sys, "stdout", buf),
            mock.patch.object(self.hook, "evaluate", side_effect=KeyboardInterrupt("boom")),
        ):
            rc = self.hook.main()
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed.get("decision"), "deny")

    def test_hard_protected_paths_denied_without_http_call(self):
        cases = [
            {"toolCall": {"name": "read_file", "args": {"Path": "/data/home/.gemini/antigravity-cli/settings.json"}}},
            {"toolCall": {"name": "edit_file", "args": {"Path": self.settings_path}}},
            {"toolCall": {"name": "read_file", "args": {"Path": "/homeassistant/secrets.yaml"}}},
            {"toolCall": {"name": "read_file", "args": {"Path": "/homeassistant/ssl/priv.key"}}},
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "cat /homeassistant/secrets.yaml"}}},
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "cat /data/home/.gemini/antigravity-cli/settings.json"}}},
            {"toolCall": {"name": "read_file", "args": {"Path": "/etc/shadow"}}},
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /"}}},
        ]
        with (
            mock.patch.dict(os.environ, {"ANTIGRAVITY_SETTINGS_PATH": self.settings_path}, clear=False),
            mock.patch.object(self.hook, "request_webui_approval", side_effect=AssertionError("Aucun appel HTTP attendu")) as m_http,
        ):
            for payload in cases:
                res = self.hook.evaluate(payload)
                self.assertEqual(res.get("decision"), "deny", f"Devait refuser immédiatement: {payload}")
            self.assertEqual(m_http.call_count, 0)

    def test_secrets_example_not_hard_blocked(self):
        payload = {
            "cwd": "/homeassistant",
            "workspacePaths": ["/homeassistant"],
            "toolCall": {"name": "read_file", "args": {"Path": "/homeassistant/secrets.example.yaml"}},
        }
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_SETTINGS_PATH": self.settings_path}, clear=False):
            res = self.hook.evaluate(payload)
        self.assertEqual(res, {})

    def test_settings_reread_on_each_invocation_for_allow_always(self):
        payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "uname -a"}}}
        with (
            mock.patch.dict(os.environ, {"ANTIGRAVITY_SETTINGS_PATH": self.settings_path}, clear=False),
            mock.patch.object(self.hook, "request_webui_approval", return_value=("allow_always", "")) as m_http,
        ):
            res1 = self.hook.evaluate(payload)
            self.assertEqual(res1.get("decision"), "allow")
            self.assertEqual(m_http.call_count, 1)

            # Simuler la persistance de `command(uname)` par webui.py dans settings.json
            self._write_settings({"permissions": {"allow": ["command(git)", "command(uname)"], "deny": []}})

            # Dès l'appel suivant, plus besoin de solliciter l'UI
            res2 = self.hook.evaluate(payload)
            self.assertEqual(res2, {})
            self.assertEqual(m_http.call_count, 1)

    def test_emit_strips_unknown_protojson_keys(self):
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            self.hook.emit({"decision": "allow", "permissionOverrides": ["command(*)"], "unexpectedKey": True})
        out = json.loads(buf.getvalue())
        self.assertEqual(out, {"decision": "allow", "permissionOverrides": ["command(*)"]})


class TestWebUIPreconditionsAndParallelPerms(unittest.TestCase):
    """Tests unitaires sur `webui.py` (précondition hook, anti-cache, multi-cartes, SSE erreur)."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.hooks_path = os.path.join(self.tmpdir.name, "hooks.json")
        self.fake_hook = os.path.join(self.tmpdir.name, "webui_perm_hook.py")
        with open(self.fake_hook, "w", encoding="utf-8") as fp:
            fp.write("#!/usr/bin/env python3\nprint('{}')\n")
        os.chmod(self.fake_hook, 0o755)

        os.environ["ANTIGRAVITY_WEBUI_DATA_DIR"] = os.path.join(self.tmpdir.name, "webui_data")
        self.webui = load_module("webui_test_mod", WEBUI_PATH)
        self.webui.WEBUI_DATA_DIR = os.path.join(self.tmpdir.name, "webui_data")
        self.webui.SESSIONS_FILE = os.path.join(self.webui.WEBUI_DATA_DIR, "sessions.json")
        self.webui.STATIC_INDEX = os.path.join(HERE, "static", "index.html")
        self.webui.PERM_REQUEST_TIMEOUT = 15

    def tearDown(self):
        self.tmpdir.cleanup()

    def _write_hooks(self, obj: dict):
        with open(self.hooks_path, "w", encoding="utf-8") as fp:
            json.dump(obj, fp)

    def _valid_env(self) -> dict:
        return {
            "ANTIGRAVITY_WEBUI_PERM_URL": "http://127.0.0.1:7683/internal/permission-request",
            "ANTIGRAVITY_WEBUI_PERM_TOKEN": "tok-secret",
            "ANTIGRAVITY_WEBUI_SESSION_ID": "sess-abc",
        }

    def test_skip_permissions_enabled_only_when_hook_active_and_executable(self):
        self._write_hooks(
            {
                "webui-interactive-permissions": {
                    "enabled": True,
                    "PreToolUse": [
                        {
                            "matcher": "*",
                            "hooks": [{"type": "command", "command": f"python3 {self.fake_hook}", "timeout": 210}],
                        }
                    ],
                }
            }
        )
        cmd, ready, _ = self.webui.build_agy_command("bonjour", "", "", self._valid_env(), hooks_path=self.hooks_path)
        self.assertTrue(ready)
        self.assertIn("--dangerously-skip-permissions", cmd)

    def test_skip_permissions_disabled_when_hook_disabled(self):
        self._write_hooks(
            {
                "webui-interactive-permissions": {
                    "enabled": False,
                    "PreToolUse": [
                        {
                            "matcher": "*",
                            "hooks": [{"type": "command", "command": f"python3 {self.fake_hook}"}],
                        }
                    ],
                }
            }
        )
        cmd, ready, _ = self.webui.build_agy_command("bonjour", "", "", self._valid_env(), hooks_path=self.hooks_path)
        self.assertFalse(ready)
        self.assertNotIn("--dangerously-skip-permissions", cmd)

    def test_skip_permissions_disabled_when_hook_missing_or_not_executable_or_env_missing(self):
        # 1. hooks.json absent
        cmd, ready, _ = self.webui.build_agy_command(
            "bonjour", "", "", self._valid_env(), hooks_path=os.path.join(self.tmpdir.name, "missing.json")
        )
        self.assertFalse(ready)
        self.assertNotIn("--dangerously-skip-permissions", cmd)

        # 2. script non exécutable
        os.chmod(self.fake_hook, 0o644)
        self._write_hooks(
            {
                "webui-interactive-permissions": {
                    "enabled": True,
                    "PreToolUse": [
                        {"matcher": "*", "hooks": [{"type": "command", "command": f"python3 {self.fake_hook}"}]}
                    ],
                }
            }
        )
        cmd2, ready2, _ = self.webui.build_agy_command("bonjour", "", "", self._valid_env(), hooks_path=self.hooks_path)
        self.assertFalse(ready2)
        self.assertNotIn("--dangerously-skip-permissions", cmd2)

        # 3. env incomplet
        os.chmod(self.fake_hook, 0o755)
        bad_env = {"ANTIGRAVITY_WEBUI_PERM_URL": "http://127.0.0.1:7683/internal/permission-request"}
        cmd3, ready3, _ = self.webui.build_agy_command("bonjour", "", "", bad_env, hooks_path=self.hooks_path)
        self.assertFalse(ready3)
        self.assertNotIn("--dangerously-skip-permissions", cmd3)

    def test_index_cache_headers_and_parallel_pending_permissions(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), self.webui.WebUIHandler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        sid = "sess-parallel"

        try:
            # Vérifier les en-têtes anti-cache stricts sur index.html
            with urllib.request.urlopen(f"{base}/index.html", timeout=5) as resp:
                cc = resp.headers.get("Cache-Control", "")
                self.assertIn("no-store", cc)
                self.assertIn("no-cache", cc)
                self.assertIn("must-revalidate", cc)
                self.assertIn("max-age=0", cc)
                html = resp.read().decode("utf-8")
                self.assertIn("v1.2.1", html)

            # Enregistrer un flux actif factice pour la session
            sse_events = []
            stream_entry = {
                "send": lambda ev, data: sse_events.append((ev, data)),
                "keepalive": lambda: None,
                "perms": [],
            }
            with self.webui.STREAMS_LOCK:
                self.webui.ACTIVE_STREAMS[sid] = stream_entry

            results = {}

            def call_internal_perm(idx: int, cmd_detail: str):
                req = urllib.request.Request(
                    f"{base}/internal/permission-request",
                    data=json.dumps(
                        {
                            "session_id": sid,
                            "tool_name": "run_command",
                            "summary": f"Outil parallèle #{idx}",
                            "detail": cmd_detail,
                            "allow_always_supported": False,
                            "suggested_rules": [],
                        }
                    ).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-WebUI-Perm-Token": self.webui.INTERNAL_PERM_TOKEN,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    results[idx] = json.loads(r.read().decode("utf-8"))

            t1 = threading.Thread(target=call_internal_perm, args=(1, "uname -a"))
            t2 = threading.Thread(target=call_internal_perm, args=(2, "id"))
            t1.start()
            t2.start()

            # Attendre que les 2 demandes simultanées apparaissent dans /api/permissions/pending
            pending = []
            for _ in range(40):
                with urllib.request.urlopen(f"{base}/api/permissions/pending?session_id={sid}", timeout=5) as r:
                    pending = json.loads(r.read().decode("utf-8")).get("pending", [])
                if len(pending) == 2:
                    break
                time.sleep(0.05)

            self.assertEqual(len(pending), 2, f"2 demandes parallèles attendues, reçu: {pending}")
            by_detail = {p["detail"]: p["request_id"] for p in pending}
            self.assertIn("uname -a", by_detail)
            self.assertIn("id", by_detail)

            # Approuver la première et refuser la seconde
            for req_id, dec in ((by_detail["uname -a"], "allow_once"), (by_detail["id"], "deny")):
                req = urllib.request.Request(
                    f"{base}/api/permission-response",
                    data=json.dumps({"request_id": req_id, "decision": dec}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    ans = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(ans.get("ok"))

            t1.join(timeout=5)
            t2.join(timeout=5)
            self.assertEqual(results[1].get("decision"), "allow_once")
            self.assertEqual(results[2].get("decision"), "deny")

            # Plus aucune demande en attente après résolution
            with urllib.request.urlopen(f"{base}/api/permissions/pending?session_id={sid}", timeout=5) as r:
                remaining = json.loads(r.read().decode("utf-8")).get("pending", [])
            self.assertEqual(remaining, [])
        finally:
            with self.webui.STREAMS_LOCK:
                self.webui.ACTIVE_STREAMS.pop(sid, None)
            self.webui.deny_pending_for_session(sid, "Fin test")
            srv.shutdown()
            srv.server_close()

    def test_sse_emits_explicit_error_event_on_nonzero_exit(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), self.webui.WebUIHandler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_port}"

        class FakeFailProc:
            def __init__(self):
                self.stdout = io.StringIO("")
                self.stderr = io.StringIO("Erreur fatale simulee agy")
                self.returncode = 2

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                return

        try:
            with (
                mock.patch.object(
                    self.webui,
                    "build_agy_command",
                    return_value=(["agy", "-p", "test"], False, "mock"),
                ),
                mock.patch.object(self.webui.subprocess, "Popen", return_value=FakeFailProc()),
            ):
                req = urllib.request.Request(
                    f"{base}/api/chat",
                    data=json.dumps({"prompt": "test erreur"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    raw_sse = resp.read().decode("utf-8")

            self.assertIn("event: error\n", raw_sse)
            self.assertIn("Erreur fatale simulee agy", raw_sse)
            self.assertIn("event: done\n", raw_sse)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
