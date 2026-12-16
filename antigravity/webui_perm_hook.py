#!/usr/bin/env python3
"""Hook PreToolUse officiel d'Antigravity CLI pour la validation interactive WebUI.

Rôle :
- S'exécute uniquement dans les sessions lancées par `webui.py` (détection via
  `ANTIGRAVITY_WEBUI_PERM_URL`, `ANTIGRAVITY_WEBUI_SESSION_ID` et
  `ANTIGRAVITY_WEBUI_PERM_TOKEN`). Hors WebUI (`ttyd`, pont Kaizen, Assist),
  renvoie `{}` immédiatement et quitte avec le code `0`.
- Évalue chaque appel d'outil selon `~/.gemini/antigravity-cli/settings.json`
  avec la priorité stricte `Deny > Ask > Allow`.
- Pour tout outil hors liste blanche (ex. `rm`, `agy`, lecture hors workspace,
  outil MCP non autorisé), met le tour en pause et demande une validation
  humaine en direct dans le chat Web via HTTP local (`POST /internal/permission-request`).

Sécurité (Fail-Closed obligatoire) :
- Les hooks utilisateur `PreToolUse` d'`agy` sont fail-open sur code retour != 0,
  timeout hook ou JSON invalide. Ce script intercepte donc toute exception,
  quitte systématiquement avec le code `0`, et renvoie uniquement les champs
  protojson autorisés (`decision`, `reason`, `permissionOverrides`).
- Le timeout HTTP client (190 s) est volontairement inférieur au timeout
  configuré dans `hooks.json` (210 s) afin de renvoyer explicitement `deny`
  avant tout dépassement côté `agy`.
"""

import fnmatch
import json
import os
import re
import shlex
import sys
import urllib.error
import urllib.request

# Outils internes purement déclaratifs ou orchestrateurs sans accès système direct
INTERNAL_SAFE_TOOLS = {
    "search_web",
    "update_steps",
    "exit_plan_mode",
    "enter_plan_mode",
    "ask_question",
    "invoke_subagent",
    "define_subagent",
    "manage_subagents",
    "manage_task",
    "send_message",
    "schedule",
    "list_resources",
    "read_resource",
    "run_workflow",
}

READ_FILE_TOOLS = {
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "list_dir",
    "grep_search",
    "find_by_name",
}

WRITE_FILE_TOOLS = {
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}

# Mots-clés et marqueurs de syntaxe shell ignorés lors de l'extraction des binaires
SHELL_KEYWORDS = {
    "if",
    "then",
    "else",
    "elif",
    "fi",
    "for",
    "in",
    "do",
    "done",
    "while",
    "until",
    "case",
    "esac",
    "{",
    "}",
    "(",
    ")",
    "!",
    "true",
    "false",
    "[",
    "[[",
    "]",
    "]]",
    "test",
    "export",
    "local",
    "readonly",
    "declare",
    "typeset",
    "set",
    "unset",
    "return",
    "exit",
    "break",
    "continue",
    "shift",
    ":",
}

# Commandes sensibles ou destructrices : ne jamais proposer "Toujours autoriser"
DESTRUCTIVE_OR_SENSITIVE_BINS = {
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

# Segments de chemins sensibles : autorisation ponctuelle uniquement
SENSITIVE_PATH_MARKERS = (
    "secrets.yaml",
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

RULE_RE = re.compile(r"^([a-zA-Z0-9_]+)\((.*)\)$", re.DOTALL)
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
HTTP_TIMEOUT_SECONDS = 190
# Clés protojson strictement autorisées par `agy` en sortie de hook PreToolUse
ALLOWED_PROTOJSON_KEYS = {"decision", "reason", "permissionOverrides", "overwrite"}
HARD_PROTECTED_REASON = "Chemin protégé par le système"


def get_http_timeout() -> float:
    """Retourne le délai HTTP client du hook (surchargeable par env en test)."""
    raw = os.environ.get("ANTIGRAVITY_WEBUI_HOOK_HTTP_TIMEOUT", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return float(HTTP_TIMEOUT_SECONDS)


def emit(payload: dict) -> None:
    """Écrit la décision JSON protojson stricte sur stdout (uniquement clés autorisées)."""
    clean: dict = {}
    if isinstance(payload, dict):
        for k, v in payload.items():
            if k in ALLOWED_PROTOJSON_KEYS and v is not None:
                clean[k] = v
    sys.stdout.write(json.dumps(clean, ensure_ascii=False))
    sys.stdout.flush()


def get_settings_path() -> str:
    override = os.environ.get("ANTIGRAVITY_SETTINGS_PATH", "").strip()
    if override:
        return override
    home = os.environ.get("HOME", "/data/home")
    return os.path.join(home, ".gemini", "antigravity-cli", "settings.json")


def load_permissions() -> tuple[list[str], list[str], list[str]]:
    """Charge (allow, ask, deny) depuis settings.json."""
    path = get_settings_path()
    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        if not isinstance(data, dict):
            return [], [], []
        perms = data.get("permissions") or {}
        if not isinstance(perms, dict):
            return [], [], []
        allow = [str(x).strip() for x in (perms.get("allow") or []) if str(x).strip()]
        ask = [str(x).strip() for x in (perms.get("ask") or []) if str(x).strip()]
        deny = [str(x).strip() for x in (perms.get("deny") or []) if str(x).strip()]
        return allow, ask, deny
    except Exception:
        return [], [], []


def parse_rules(rules: list[str]) -> dict[str, list[str]]:
    """Regroupe les règles `action(target)` par action."""
    grouped: dict[str, list[str]] = {}
    for rule in rules:
        m = RULE_RE.match(rule.strip())
        if not m:
            continue
        action = m.group(1).strip().lower()
        target = m.group(2).strip()
        grouped.setdefault(action, []).append(target)
    return grouped


def normalize_ws(text: str) -> str:
    return " ".join((text or "").split())


def extract_subshells(cmd: str) -> tuple[list[str], bool]:
    """Extrait les segments issus de `$(...)` et des backticks hors apostrophes."""
    nested: list[str] = []
    uncertain = False
    i = 0
    n = len(cmd)
    in_single = False
    in_double = False

    while i < n:
        ch = cmd[i]
        if ch == "\\" and not in_single:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single:
            if ch == "$" and i + 1 < n and cmd[i + 1] == "(":
                depth = 1
                j = i + 2
                s_in_sq = False
                s_in_dq = False
                while j < n and depth > 0:
                    c2 = cmd[j]
                    if c2 == "\\" and not s_in_sq:
                        j += 2
                        continue
                    if c2 == "'" and not s_in_dq:
                        s_in_sq = not s_in_sq
                    elif c2 == '"' and not s_in_sq:
                        s_in_dq = not s_in_dq
                    elif not s_in_sq and not s_in_dq:
                        if c2 == "$" and j + 1 < n and cmd[j + 1] == "(":
                            depth += 1
                            j += 2
                            continue
                        if c2 == ")":
                            depth -= 1
                            if depth == 0:
                                break
                    j += 1
                if depth != 0:
                    uncertain = True
                    break
                inner = cmd[i + 2 : j]
                nested.append(inner)
                sub_nested, sub_unc = extract_subshells(inner)
                nested.extend(sub_nested)
                uncertain = uncertain or sub_unc
                i = j + 1
                continue
            if ch == "`":
                j = i + 1
                found = False
                while j < n:
                    if cmd[j] == "\\":
                        j += 2
                        continue
                    if cmd[j] == "`":
                        found = True
                        break
                    j += 1
                if not found:
                    uncertain = True
                    break
                inner = cmd[i + 1 : j]
                nested.append(inner)
                sub_nested, sub_unc = extract_subshells(inner)
                nested.extend(sub_nested)
                uncertain = uncertain or sub_unc
                i = j + 1
                continue
        i += 1

    if in_single or in_double:
        uncertain = True
    return nested, uncertain


def split_top_level_commands(cmd: str) -> tuple[list[str], bool]:
    """Découpe une commande shell sur `&&`, `||`, `;`, `|`, `&` et sauts de ligne."""
    segments: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(cmd)
    in_single = False
    in_double = False
    paren_depth = 0
    uncertain = False

    while i < n:
        ch = cmd[i]
        if ch == "\\" and not in_single:
            if i + 1 < n:
                buf.append(ch)
                buf.append(cmd[i + 1])
                i += 2
                continue
            uncertain = True
            break
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue

        if not in_single and not in_double:
            if ch == "#" and (not buf or buf[-1].isspace()):
                while i < n and cmd[i] != "\n":
                    i += 1
                continue
            if ch == ">":
                # Redirection de sortie hors fd (&1/&2) et hors /dev/null => validation humaine requise
                rest = cmd[i + 1 :].lstrip()
                if rest.startswith(">"):
                    rest = rest[1:].lstrip()
                if not (rest.startswith("&") or rest.startswith("/dev/null")):
                    uncertain = True
            if ch == "(":
                paren_depth += 1
                buf.append(ch)
                i += 1
                continue
            if ch == ")":
                paren_depth = max(0, paren_depth - 1)
                buf.append(ch)
                i += 1
                continue

            if paren_depth == 0:
                if cmd.startswith("&&", i) or cmd.startswith("||", i):
                    seg = "".join(buf).strip()
                    if seg:
                        segments.append(seg)
                    buf = []
                    i += 2
                    continue
                if ch in (";", "|", "\n"):
                    seg = "".join(buf).strip()
                    if seg:
                        segments.append(seg)
                    buf = []
                    i += 1
                    continue
                # `&` simple (séparateur arrière-plan), hors redirections `2>&1`, `&>`
                if ch == "&":
                    prev_c = cmd[i - 1] if i > 0 else ""
                    next_c = cmd[i + 1] if i + 1 < n else ""
                    if prev_c not in (">", "<") and next_c != ">":
                        seg = "".join(buf).strip()
                        if seg:
                            segments.append(seg)
                        buf = []
                        i += 1
                        continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    if in_single or in_double or paren_depth != 0:
        uncertain = True
    return segments, uncertain


def parse_command_units(full_cmd: str) -> tuple[list[tuple[str, str]], bool]:
    """Retourne `[(bin_name, normalized_subcmd), ...]` et un indicateur d'incertitude."""
    nested, unc1 = extract_subshells(full_cmd)
    all_chunks = [full_cmd] + nested
    units: list[tuple[str, str]] = []
    uncertain = unc1

    for chunk in all_chunks:
        segs, unc2 = split_top_level_commands(chunk)
        uncertain = uncertain or unc2
        for seg in segs:
            try:
                tokens = shlex.split(seg, posix=True)
            except ValueError:
                uncertain = True
                continue
            if not tokens:
                continue

            idx = 0
            while idx < len(tokens):
                tok = tokens[idx]
                if tok in SHELL_KEYWORDS or ENV_ASSIGN_RE.match(tok):
                    idx += 1
                    continue
                # Ignorer les tokens purement redirectionnels (ex. `2>/dev/null`)
                if re.match(r"^\d*[<>]+", tok):
                    if tok in ("<", ">", ">>", "2>", "2>>", "&>", "&>>") and idx + 1 < len(tokens):
                        idx += 2
                    else:
                        idx += 1
                    continue
                break

            if idx >= len(tokens):
                continue

            cmd_word = tokens[idx]
            bin_name = os.path.basename(cmd_word)
            norm_sub = normalize_ws(" ".join(tokens[idx:]))
            units.append((bin_name, norm_sub))

    return units, uncertain


def command_matches_rule(target: str, full_cmd_norm: str, units: list[tuple[str, str]]) -> bool:
    """Vérifie si une règle `command(<target>)` s'applique à la commande ou ses sous-commandes."""
    t = normalize_ws(target)
    if not t:
        return False
    if t == "*":
        return True

    if " " not in t:
        for bin_name, norm_sub in units:
            first_word = norm_sub.split(" ", 1)[0]
            if bin_name == t or first_word == t or fnmatch.fnmatchcase(bin_name, t):
                return True
        return False

    if full_cmd_norm == t or full_cmd_norm.startswith(t + " "):
        return True
    for _, norm_sub in units:
        if norm_sub == t or norm_sub.startswith(t + " "):
            return True
    return False


def unit_matches_allow_rule(target: str, bin_name: str, norm_sub: str) -> bool:
    """Vérifie si une sous-commande précise est couverte par une règle `allow`."""
    t = normalize_ws(target)
    if not t:
        return False
    if t == "*":
        return True
    first_word = norm_sub.split(" ", 1)[0]
    if " " not in t:
        return bin_name == t or first_word == t or fnmatch.fnmatchcase(bin_name, t)
    return norm_sub == t or norm_sub.startswith(t + " ")


def resolve_path(raw_path: str, cwd: str) -> str:
    p = os.path.expanduser(raw_path.strip())
    if not os.path.isabs(p):
        base = cwd if cwd and os.path.isabs(cwd) else os.getcwd()
        p = os.path.join(base, p)
    return os.path.realpath(p)


def path_matches_rule(target: str, abs_path: str) -> bool:
    """Compare un chemin réel contre un préfixe ou motif wildcard de règle."""
    t = target.strip()
    if not t:
        return False
    if t == "*":
        return True
    if any(ch in t for ch in ("*", "?", "[")):
        norm_t = os.path.realpath(os.path.expanduser(t)) if t.startswith("/") else t
        return fnmatch.fnmatchcase(abs_path, t) or fnmatch.fnmatchcase(abs_path, norm_t)
    t_real = os.path.realpath(os.path.expanduser(t))
    return abs_path == t_real or abs_path.startswith(t_real.rstrip("/") + "/")


def is_sensitive_path(abs_path: str) -> bool:
    low = abs_path.lower()
    return any(marker in low for marker in SENSITIVE_PATH_MARKERS)


def is_hard_protected_path(abs_path: str, is_write: bool = False) -> bool:
    """Identifie les chemins protégés en dur (refus immédiat sans carte UI).

    Bloque sans jamais contacter `/internal/permission-request` :
      - `/data/home/.gemini/antigravity-cli/settings.json` (et le `settings.json` actif)
      - tout fichier `secrets.yaml` (sans bloquer `secrets.example.yaml`)
      - toute clé privée `*.key`
      - en écriture : `hooks.json` afin d'empêcher la désactivation du hook PreToolUse.
    """
    if not abs_path:
        return False
    real = os.path.realpath(abs_path)
    low = real.lower()
    base = os.path.basename(low)

    protected_settings = {
        os.path.realpath("/data/home/.gemini/antigravity-cli/settings.json"),
        os.path.realpath(get_settings_path()),
    }
    if real in protected_settings or low.endswith("/.gemini/antigravity-cli/settings.json"):
        return True
    if base == "secrets.yaml":
        return True
    if base.endswith(".key") and len(base) > 4:
        return True
    if is_write and low.endswith("/.gemini/config/hooks.json"):
        return True
    return False


def command_targets_protected_path(raw_cmd: str, cwd: str) -> bool:
    """Détecte si une commande shell cible un chemin protégé en dur (`settings.json`, `secrets.yaml`, `*.key`)."""
    nested, _ = extract_subshells(raw_cmd)
    for chunk in [raw_cmd] + nested:
        segs, _ = split_top_level_commands(chunk)
        for seg in segs:
            try:
                tokens = shlex.split(seg, posix=True)
            except ValueError:
                tokens = seg.split()
            for tok in tokens:
                cleaned = re.sub(r"^\d*[<>]+", "", tok).strip()
                if not cleaned:
                    continue
                candidates = [cleaned]
                if "=" in cleaned and cleaned.startswith("-"):
                    candidates.append(cleaned.split("=", 1)[1].strip())
                for cand in candidates:
                    if not cand or cand.startswith("-"):
                        continue
                    low = cand.lower()
                    base = os.path.basename(low)
                    if (
                        base == "secrets.yaml"
                        or (base.endswith(".key") and len(base) > 4)
                        or low.endswith("/.gemini/antigravity-cli/settings.json")
                        or low.endswith(".gemini/antigravity-cli/settings.json")
                    ):
                        return True
                    # Vérifier également si un chemin relatif/absolu pointe vers le settings.json actif
                    if "settings.json" in low:
                        try:
                            if is_hard_protected_path(resolve_path(cand, cwd)):
                                return True
                        except Exception:
                            pass
    return False


def mcp_matches_rule(target: str, server: str, tool: str) -> bool:
    t = target.strip().lower()
    srv = server.lower()
    tl = tool.lower()
    if not t:
        return False
    if t == "*":
        return True
    if "/" in t:
        pat_srv, pat_tool = t.split("/", 1)
        return fnmatch.fnmatchcase(srv, pat_srv) and fnmatch.fnmatchcase(tl, pat_tool)
    return fnmatch.fnmatchcase(srv, t)


def request_webui_approval(req_payload: dict) -> tuple[str, str]:
    """Envoie la demande d'autorisation bloquante à `webui.py` et retourne `(decision, reason)`."""
    url = os.environ.get("ANTIGRAVITY_WEBUI_PERM_URL", "").strip()
    token = os.environ.get("ANTIGRAVITY_WEBUI_PERM_TOKEN", "").strip()
    session_id = os.environ.get("ANTIGRAVITY_WEBUI_SESSION_ID", "").strip()
    if not url or not token or not session_id:
        return "deny", "Contexte d'autorisation WebUI incomplet."

    body = dict(req_payload)
    body["session_id"] = session_id
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-WebUI-Perm-Token": token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=get_http_timeout()) as resp:
            status_code = getattr(resp, "status", 200)
            if status_code != 200:
                return "deny", f"Statut HTTP WebUI inattendu ({status_code}) lors de la demande d'autorisation."
            raw = resp.read().decode("utf-8", errors="ignore")
        parsed = json.loads(raw) if raw.strip() else {}
        if not isinstance(parsed, dict):
            return "deny", "Réponse d'autorisation WebUI invalide."
        dec = str(parsed.get("decision") or "deny").strip().lower()
        reason = str(parsed.get("reason") or "").strip()
        if dec in ("allow_once", "allow_always"):
            return dec, reason
        return "deny", reason or "Autorisation refusée par l'utilisateur."
    except urllib.error.HTTPError as err:
        return "deny", f"Erreur HTTP WebUI ({err.code}) lors de la demande d'autorisation."
    except BaseException:
        return "deny", "Délai d'attente expiré ou interface Web indisponible (refus par sécurité)."


def evaluate_command(args: dict, cwd: str, allow_map: dict, ask_map: dict, deny_map: dict) -> dict:
    raw_cmd = str(args.get("CommandLine") or args.get("command") or "").strip()
    if not raw_cmd:
        return {}

    # 0. Auto-refus immédiat (sans carte UI) si la commande vise un fichier protégé en dur
    if command_targets_protected_path(raw_cmd, cwd):
        return {"decision": "deny", "reason": HARD_PROTECTED_REASON}

    full_norm = normalize_ws(raw_cmd)
    units, uncertain = parse_command_units(raw_cmd)

    # 1. Priorité absolue : `deny`
    for rule_t in deny_map.get("command", []):
        if command_matches_rule(rule_t, full_norm, units):
            return {"decision": "deny", "reason": f"Commande bloquée par settings.json (deny: {rule_t})."}

    # 2. Règles `ask` explicites
    forced_ask = any(command_matches_rule(rule_t, full_norm, units) for rule_t in ask_map.get("command", []))

    # 3. Vérification de couverture par `allow`
    allow_rules = allow_map.get("command", [])
    missing_bins: list[str] = []
    for bin_name, norm_sub in units:
        if not any(unit_matches_allow_rule(rt, bin_name, norm_sub) for rt in allow_rules):
            if bin_name and bin_name not in missing_bins:
                missing_bins.append(bin_name)

    if not forced_ask and not uncertain and units and not missing_bins:
        return {}

    # 4. Demande interactive à l'utilisateur dans le chat Web
    has_sensitive_bin = any(b in DESTRUCTIVE_OR_SENSITIVE_BINS for b in missing_bins) or any(
        b in DESTRUCTIVE_OR_SENSITIVE_BINS for b, _ in units
    )
    allow_always_ok = (
        not uncertain
        and not forced_ask
        and not has_sensitive_bin
        and len(missing_bins) > 0
        and all(re.match(r"^[A-Za-z0-9._+-]+$", b) for b in missing_bins)
    )
    suggested_rules = [f"command({b})" for b in missing_bins] if allow_always_ok else []

    if missing_bins:
        summary = f"Exécuter la commande ({', '.join(missing_bins[:3])}{'…' if len(missing_bins) > 3 else ''})"
    else:
        summary = "Exécuter une commande shell nécessitant validation"

    decision, reason = request_webui_approval(
        {
            "tool_name": "run_command",
            "summary": summary,
            "detail": raw_cmd[:1500],
            "allow_always_supported": allow_always_ok,
            "suggested_rules": suggested_rules,
        }
    )
    if decision in ("allow_once", "allow_always"):
        return {
            "decision": "allow",
            "permissionOverrides": ["command(*)"],
        }
    return {"decision": "deny", "reason": reason}


def extract_file_path(args: dict) -> str:
    for key in ("Path", "path", "AbsolutePath", "TargetFile", "DirectoryPath", "SearchPath", "SearchDirectory", "File"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def evaluate_file_tool(
    tool_name: str,
    args: dict,
    payload: dict,
    allow_map: dict,
    ask_map: dict,
    deny_map: dict,
) -> dict:
    raw_path = extract_file_path(args)
    if not raw_path:
        return {}

    cwd = str(payload.get("cwd") or "").strip()
    abs_path = resolve_path(raw_path, cwd)
    is_write = tool_name in WRITE_FILE_TOOLS
    rule_actions = ("edit_file", "write_file") if is_write else ("read_file",)

    # 0. Auto-refus immédiat sans carte UI sur les chemins protégés en dur
    if is_hard_protected_path(abs_path, is_write=is_write):
        return {"decision": "deny", "reason": HARD_PROTECTED_REASON}

    # 1. `deny` (settings.json) — refus immédiat sans carte UI
    for act in rule_actions:
        for rt in deny_map.get(act, []):
            if path_matches_rule(rt, abs_path):
                return {"decision": "deny", "reason": f"Accès bloqué par settings.json (deny: {act}({rt}))."}

    # 2. `ask`
    forced_ask = False
    for act in rule_actions:
        if any(path_matches_rule(rt, abs_path) for rt in ask_map.get(act, [])):
            forced_ask = True
            break

    # 3. `allow` et périmètres sûrs du workspace / état interne agy
    workspace_roots = [resolve_path(str(w), cwd) for w in (payload.get("workspacePaths") or []) if str(w).strip()]
    artifact_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    home_agi_root = os.path.realpath(os.path.join(os.environ.get("HOME", "/data/home"), ".gemini", "antigravity-cli"))

    in_workspace = any(abs_path == r or abs_path.startswith(r.rstrip("/") + "/") for r in workspace_roots)
    in_agi_safe = False
    if not is_write:
        safe_read_roots = [
            os.path.join(home_agi_root, "builtin"),
            os.path.join(home_agi_root, "brain"),
            os.path.join(home_agi_root, "mcp"),
        ]
        if artifact_dir:
            safe_read_roots.append(resolve_path(artifact_dir, cwd))
        in_agi_safe = any(abs_path == r or abs_path.startswith(r.rstrip("/") + "/") for r in safe_read_roots)
    elif artifact_dir:
        art_real = resolve_path(artifact_dir, cwd)
        in_agi_safe = abs_path == art_real or abs_path.startswith(art_real.rstrip("/") + "/")

    explicitly_allowed = any(
        path_matches_rule(rt, abs_path)
        for act in rule_actions
        for rt in allow_map.get(act, [])
    )

    if not forced_ask:
        if not is_write and (explicitly_allowed or in_workspace or in_agi_safe):
            return {}
        if is_write and (explicitly_allowed or in_agi_safe):
            return {}

    # 4. Demande interactive à l'utilisateur
    sensitive = is_sensitive_path(abs_path)
    allow_always_ok = (not forced_ask) and (not sensitive)
    overrides = [f"edit_file({abs_path})", f"write_file({abs_path})"] if is_write else [f"read_file({abs_path})"]
    suggested = list(overrides) if allow_always_ok else []
    verb = "Modifier / écrire" if is_write else "Lire"

    decision, reason = request_webui_approval(
        {
            "tool_name": tool_name,
            "summary": f"{verb} : {os.path.basename(abs_path) or abs_path}",
            "detail": abs_path,
            "allow_always_supported": allow_always_ok,
            "suggested_rules": suggested,
        }
    )
    if decision in ("allow_once", "allow_always"):
        return {
            "decision": "allow",
            "permissionOverrides": overrides,
        }
    return {"decision": "deny", "reason": reason}


def evaluate_mcp_tool(tool_name: str, args: dict, allow_map: dict, ask_map: dict, deny_map: dict) -> dict:
    if tool_name in ("call_mcp_tool", "mcptool"):
        server = str(args.get("ServerName") or "").strip()
        mcp_tool = str(args.get("ToolName") or "").strip()
    elif "__" in tool_name:
        server, mcp_tool = tool_name.split("__", 1)
    else:
        return {}

    if not server:
        return {}
    mcp_tool = mcp_tool or "*"

    for rt in deny_map.get("mcp", []):
        if mcp_matches_rule(rt, server, mcp_tool):
            return {"decision": "deny", "reason": f"Outil MCP bloqué par settings.json (deny: mcp({rt}))."}

    forced_ask = any(mcp_matches_rule(rt, server, mcp_tool) for rt in ask_map.get("mcp", []))
    allowed = any(mcp_matches_rule(rt, server, mcp_tool) for rt in allow_map.get("mcp", []))

    if not forced_ask and allowed:
        return {}

    rule_str = f"mcp({server}/{mcp_tool})"
    decision, reason = request_webui_approval(
        {
            "tool_name": tool_name,
            "summary": f"Outil MCP : {server}/{mcp_tool}",
            "detail": json.dumps({"server": server, "tool": mcp_tool}, ensure_ascii=False),
            "allow_always_supported": not forced_ask,
            "suggested_rules": [rule_str] if not forced_ask else [],
        }
    )
    if decision in ("allow_once", "allow_always"):
        return {
            "decision": "allow",
            "permissionOverrides": [rule_str],
        }
    return {"decision": "deny", "reason": reason}


def evaluate(payload: dict) -> dict:
    tc = payload.get("toolCall")
    if not isinstance(tc, dict):
        tc = payload.get("tool_call") if isinstance(payload.get("tool_call"), dict) else {}

    raw_tool = str(tc.get("name") or payload.get("toolName") or "").strip()
    tool_name = raw_tool.lower()
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}

    if not tool_name or tool_name in INTERNAL_SAFE_TOOLS:
        return {}

    # Relecture systématique de settings.json à chaque invocation afin qu'un clic
    # sur "Toujours autoriser" s'applique dès l'outil suivant du même tour.
    allow_list, ask_list, deny_list = load_permissions()
    allow_map = parse_rules(allow_list)
    ask_map = parse_rules(ask_list)
    deny_map = parse_rules(deny_list)

    if tool_name in ("run_command", "command"):
        cwd = str(payload.get("cwd") or "").strip()
        return evaluate_command(args, cwd, allow_map, ask_map, deny_map)
    if tool_name in READ_FILE_TOOLS or tool_name in WRITE_FILE_TOOLS:
        return evaluate_file_tool(tool_name, args, payload, allow_map, ask_map, deny_map)
    if tool_name in ("call_mcp_tool", "mcptool") or "__" in tool_name:
        return evaluate_mcp_tool(tool_name, args, allow_map, ask_map, deny_map)

    return {}


def main() -> int:
    """Point d'entrée fail-closed absolu (`exit 0` + `deny` sur toute erreur)."""
    try:
        perm_url = os.environ.get("ANTIGRAVITY_WEBUI_PERM_URL", "").strip()
        sess_id = os.environ.get("ANTIGRAVITY_WEBUI_SESSION_ID", "").strip()
        perm_tok = os.environ.get("ANTIGRAVITY_WEBUI_PERM_TOKEN", "").strip()

        # Hors session WebUI (aucune variable posée : ttyd / Kaizen / Assist), laisser passer
        if not (perm_url or sess_id or perm_tok):
            emit({})
            return 0

        # Contexte WebUI partiel/incomplet => fail-closed obligatoire
        if not (perm_url and sess_id and perm_tok):
            emit({"decision": "deny", "reason": "Contexte d'autorisation WebUI incomplet (fail-closed)."})
            return 0

        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            emit({"decision": "deny", "reason": "Charge utile PreToolUse invalide."})
            return 0

        result = evaluate(payload)
        if not isinstance(result, dict):
            emit({"decision": "deny", "reason": "Décision PreToolUse invalide (fail-closed)."})
            return 0

        emit(result)
        return 0
    except BaseException:
        # Contrat `agy` : un hook utilisateur qui crashe (exit != 0) fail OPEN.
        # On intercepte donc toute BaseException pour répondre `deny` en code retour 0.
        try:
            emit({"decision": "deny", "reason": "Erreur interne du hook de validation WebUI (fail-closed)."})
        except BaseException:
            pass
        return 0


if __name__ == "__main__":
    try:
        code = main()
    except BaseException:
        try:
            emit({"decision": "deny", "reason": "Erreur fatale du hook de validation WebUI (fail-closed)."})
        except BaseException:
            pass
        code = 0
    sys.exit(code)
