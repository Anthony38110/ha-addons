"""Middleware WSGI d'adaptation de Gramps Web pour Home Assistant Ingress.

Expose `app` en enveloppant `gramps_webapi.wsgi:app`.
Fonctionnement :
  - L'en-tête `X-Ingress-Path` n'est accepté que si la connexion TCP provient
    d'un pair Supervisor approuvé (`172.30.32.2`, `127.0.0.1`, `::1`), ce qui
    empêche toute usurpation d'en-tête depuis un tunnel ou reverse proxy externe.
  - Sans préfixe valide : transmission directe sans modification ni surcoût
    (accès direct sur `/` strictement inchangé).
  - Avec préfixe valide (`/api/hassio_ingress/<token>`) :
      * réécriture des redirections HTTP `Location: /...` ;
      * décompression gzip éventuelle des réponses `text/html` ;
      * mise à jour de `<base href="{prefix}/">` ;
      * désactivation de l'enregistrement du Service Worker sous Ingress ;
      * injection d'un shim JavaScript préfixant `fetch`, `XMLHttpRequest`,
        `history.pushState`/`replaceState`, `window.open`, `setAttribute` et
        les setters DOM courants (`src`, `data`, `href`).
"""

from __future__ import annotations

import gzip
import json
import re
from typing import Callable, Iterable

# IP TCP du proxy HA Supervisor Ingress + loopback pour tests locaux internes.
# Évalué avant ProxyFix : représente toujours la véritable IP source TCP.
TRUSTED_INGRESS_PEERS = frozenset({"172.30.32.2", "127.0.0.1", "::1"})

# Caractères autorisés pour un chemin Ingress valide (protection contre XSS / traversal).
VALID_PREFIX_RE = re.compile(r"^/[A-Za-z0-9_./-]+$")

# Repère exact du script Service Worker dans index.html de Gramps Web.
SW_SCRIPT_RE = re.compile(
    r'<script>[^<]*"serviceWorker"in navigator[\s\S]*?</script>',
    re.IGNORECASE,
)


def _extract_valid_prefix(environ: dict) -> str | None:
    """Retourne le préfixe Ingress normalisé si la source est approuvée, sinon None."""
    remote_addr = str(environ.get("REMOTE_ADDR", "")).strip()
    if remote_addr not in TRUSTED_INGRESS_PEERS:
        return None

    raw = str(environ.get("HTTP_X_INGRESS_PATH", "")).strip().rstrip("/")
    if not raw or raw == "/":
        return None
    if ".." in raw or "//" in raw or not VALID_PREFIX_RE.fullmatch(raw):
        return None
    return raw


def _rewrite_location(value: str, prefix: str) -> str:
    """Préfixe les en-têtes Location relatifs à la racine sans double préfixage."""
    if not value.startswith("/") or value.startswith("//"):
        return value
    if value == prefix or value.startswith(f"{prefix}/"):
        return value
    return f"{prefix}{value}"


def _build_shim_script(prefix: str) -> str:
    """Construit le script inline injecté dans `<head>` après `<base href=...>`."""
    prefix_js = json.dumps(prefix)
    # Le JS est autonome, sans dépendance externe, et idempotent.
    return (
        "<script>"
        "(function(){"
        f"var P={prefix_js};"
        "window.__HA_INGRESS_PREFIX__=P;"
        "function strip(p){"
        "if(typeof p!=='string')return p;"
        "if(p===P)return'/';"
        "if(p.indexOf(P+'/')===0)return p.slice(P.length)||'/';"
        "return p;"
        "}"
        "function pref(u){"
        "if(typeof u!=='string'||!u)return u;"
        "if(u.charAt(0)==='/'&&u.charAt(1)!=='/'){"
        "return(u===P||u.indexOf(P+'/')===0)?u:P+u;"
        "}"
        "var o=window.location.origin;"
        "if(o&&u.indexOf(o+'/')===0){"
        "var rest=u.slice(o.length);"
        "return(rest===P||rest.indexOf(P+'/')===0)?u:o+P+rest;"
        "}"
        "return u;"
        "}"
        "function prefHistory(u){"
        "if(u===null||u===undefined||u==='')return P+'/';"
        "var s=String(u);"
        "if(s.charAt(0)==='#'||s.charAt(0)==='?')return s;"
        "if(s.charAt(0)==='/'&&s.charAt(1)!=='/')return pref(s);"
        "var o=window.location.origin;"
        "if(o&&s.indexOf(o+'/')===0)return pref(s);"
        "if(/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(s))return s;"
        "return P+'/'+s.replace(/^\\.\\//,'');"
        "}"
        "function prefAnchorHref(u){"
        "if(typeof u!=='string'||!u)return u;"
        "if(u.charAt(0)==='/'&&u.charAt(1)!=='/')return pref(u);"
        "var o=window.location.origin;"
        "if(o&&(u.indexOf(o+'/api/')===0||u.indexOf(o+'/lang/')===0))return pref(u);"
        "return u;"
        "}"
        "window.__haStrip=strip;"
        "window.__haPrefix=pref;"
        "var origFetch=window.fetch;"
        "if(origFetch){"
        "window.fetch=function(input,init){"
        "if(typeof input==='string'){input=pref(input);}"
        "else if(input instanceof URL){input=new URL(pref(input.toString()));}"
        "else if(typeof Request!=='undefined'&&input instanceof Request){"
        "var nu=pref(input.url);"
        "if(nu!==input.url){input=new Request(nu,input);}"
        "}"
        "return origFetch.call(this,input,init);"
        "};"
        "}"
        "var origOpen=XMLHttpRequest.prototype.open;"
        "XMLHttpRequest.prototype.open=function(method,url){"
        "var args=Array.prototype.slice.call(arguments);"
        "if(typeof url==='string'){args[1]=pref(url);}"
        "else if(url instanceof URL){args[1]=pref(url.toString());}"
        "return origOpen.apply(this,args);"
        "};"
        "if(window.history){"
        "var origPush=window.history.pushState;"
        "if(origPush){window.history.pushState=function(state,title,url){"
        "return origPush.call(this,state,title,arguments.length>2?prefHistory(url):url);"
        "};}"
        "var origReplace=window.history.replaceState;"
        "if(origReplace){window.history.replaceState=function(state,title,url){"
        "return origReplace.call(this,state,title,arguments.length>2?prefHistory(url):url);"
        "};}"
        "}"
        "var origWinOpen=window.open;"
        "if(origWinOpen){window.open=function(url,target,features){"
        "if(typeof url==='string'){url=pref(url);}"
        "else if(url instanceof URL){url=pref(url.toString());}"
        "return origWinOpen.call(this,url,target,features);"
        "};}"
        "var ATTRS={src:1,href:1,data:1,poster:1};"
        "var origSetAttr=Element.prototype.setAttribute;"
        "Element.prototype.setAttribute=function(name,val){"
        "if(typeof name==='string'&&ATTRS[name.toLowerCase()]&&typeof val==='string'"
        "&&val.charAt(0)==='/'&&val.charAt(1)!=='/'){"
        "val=pref(val);"
        "}"
        "return origSetAttr.call(this,name,val);"
        "};"
        "function wrapProp(ctor,prop,fn){"
        "if(!ctor||!ctor.prototype)return;"
        "var d=Object.getOwnPropertyDescriptor(ctor.prototype,prop);"
        "if(!d||!d.set||!d.configurable)return;"
        "Object.defineProperty(ctor.prototype,prop,{"
        "configurable:true,"
        "enumerable:d.enumerable,"
        "get:d.get,"
        "set:function(v){return d.set.call(this,fn(v));}"
        "});"
        "}"
        "wrapProp(window.HTMLImageElement,'src',pref);"
        "wrapProp(window.HTMLMediaElement,'src',pref);"
        "wrapProp(window.HTMLSourceElement,'src',pref);"
        "wrapProp(window.HTMLIFrameElement,'src',pref);"
        "wrapProp(window.HTMLObjectElement,'data',pref);"
        "wrapProp(window.HTMLAnchorElement,'href',prefAnchorHref);"
        "})();"
        "</script>"
    )


def _rewrite_html(raw_body: bytes, prefix: str) -> bytes:
    """Réécrit `index.html` pour l'exécution sous HA Ingress."""
    html = raw_body.decode("utf-8", errors="replace")
    base_tag = f'<base href="{prefix}/">'
    shim = _build_shim_script(prefix)

    if '<base href="/">' in html:
        html = html.replace('<base href="/">', base_tag + shim, 1)
    elif "<head>" in html:
        html = html.replace("<head>", "<head>" + base_tag + shim, 1)
    else:
        html = base_tag + shim + html

    # Désactive le Service Worker sous Ingress pour éviter les conflits de scope racine.
    html = SW_SCRIPT_RE.sub(
        "<!-- ServiceWorker désactivé sous HA Ingress -->",
        html,
    )
    return html.encode("utf-8")


class IngressMiddleware:
    """Enveloppe WSGI légère compatible accès direct `/` et HA Ingress."""

    def __init__(self, wsgi_app: Callable):
        self._app = wsgi_app

    def __call__(self, environ: dict, start_response: Callable) -> Iterable[bytes]:
        prefix = _extract_valid_prefix(environ)
        if not prefix:
            return self._app(environ, start_response)

        captured_status: str = "200 OK"
        captured_headers: list[tuple[str, str]] = []
        captured_exc_info = None
        is_html = False
        is_gzip = False
        direct_writer: Callable | None = None

        def _intercept_start_response(status, response_headers, exc_info=None):
            nonlocal captured_status, captured_headers, captured_exc_info
            nonlocal is_html, is_gzip, direct_writer

            captured_status = status
            captured_exc_info = exc_info
            rewritten: list[tuple[str, str]] = []
            content_type = ""
            content_encoding = ""

            for k, v in response_headers:
                kl = k.lower()
                if kl == "location":
                    v = _rewrite_location(v, prefix)
                elif kl == "content-type":
                    content_type = v.lower()
                elif kl == "content-encoding":
                    content_encoding = v.lower()
                rewritten.append((k, v))

            captured_headers = rewritten
            is_html = content_type.startswith("text/html")
            is_gzip = "gzip" in content_encoding

            if not is_html:
                # Pas de buffering pour les assets, JSON, médias ou exports volumineux.
                direct_writer = start_response(status, rewritten, exc_info)
                return direct_writer

            # Pour text/html : on tamponne la réponse afin de la réécrire proprement.
            chunks: list[bytes] = []
            return chunks.append

        result = self._app(environ, _intercept_start_response)
        if not is_html:
            return result

        try:
            raw_body = b"".join(result)
        finally:
            close = getattr(result, "close", None)
            if callable(close):
                close()

        if is_gzip and raw_body:
            try:
                raw_body = gzip.decompress(raw_body)
            except OSError:
                pass

        body = _rewrite_html(raw_body, prefix)

        final_headers: list[tuple[str, str]] = []
        for k, v in captured_headers:
            kl = k.lower()
            if kl in ("content-length", "content-encoding", "etag", "cache-control"):
                continue
            final_headers.append((k, v))
        final_headers.append(("Cache-Control", "no-cache, no-store"))
        final_headers.append(("Content-Length", str(len(body))))

        start_response(captured_status, final_headers, captured_exc_info)
        return [body]


def create_ingress_app():
    """Charge paresseusement l'application Gramps Web uniquement au démarrage Gunicorn."""
    from gramps_webapi.wsgi import app as upstream_app

    return IngressMiddleware(upstream_app)


if __name__ != "__main__":
    import os

    # Permet d'importer `IngressMiddleware` dans des tests unitaires sans initialiser Gramps Web.
    if os.environ.get("GRAMPSWEB_SKIP_WSGI_INIT") != "1":
        app = create_ingress_app()
