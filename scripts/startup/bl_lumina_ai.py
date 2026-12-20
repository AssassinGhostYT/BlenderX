# SPDX-FileCopyrightText: 2026 BlenderX / AssassinGhostYT
# SPDX-License-Identifier: GPL-2.0-or-later
"""Lumina AI: chat panel inside Blender with full control of the app.

The panel lives in the 3D Viewport sidebar (Item tab, "Lumina AI" panel). It talks
directly to an LLM (OpenCode Zen or Google Gemini) using the API key the user
pastes once, and executes the model's tool calls on Blender's main thread.

Tools exposed to the model:
  * run_python(code)   -- arbitrary Python with bpy (scene, files, render, ...)
  * screenshot()       -- renders the active scene and returns a PNG to the model

The heavy lifting (dispatch, stdout capture, render) is reused from
``bl_android_ai.py`` so the in-app chat and the remote Lumina/Nebulon bridge
behave the same.
"""

import json
import os
import queue
import re
import ssl
import sys
import threading
import time
import traceback

import bpy
from bpy.props import BoolProperty, EnumProperty, StringProperty

_CFG_NAME = "lumina_ai.json"
_HISTORY = []
_MAX_HISTORY = 80
_BUSY = False
_CANCEL = threading.Event()
_JOBS = queue.Queue()
_UI = queue.Queue()
_CFG = {}
_TIMER_OK = False
_SYNCING = False

_DEFAULT_MODELS = {
    "pollinations": "openai-fast",
    "opencode": "deepseek-v4.1-flash-free",
    "gemini": "gemini-2.5-flash",
    "openrouter": "z-ai/glm-5.3:free",
    "custom": "",
}

_PROVIDERS = [
    ("pollinations", "Pollinations (gratis, sin key)", "Gratis y sin API key"),
    ("opencode", "OpenCode Zen", "API key de OpenCode Zen"),
    ("gemini", "Google Gemini", "API key de Google AI Studio"),
    ("openrouter", "OpenRouter", "API key de OpenRouter"),
    ("custom", "Personalizado (OpenAI compatible)", "URL base /v1 + key opcional"),
]

_VALID_PROVIDERS = tuple(p[0] for p in _PROVIDERS)

_NEEDS_KEY = {
    "pollinations": False,
    "opencode": True,
    "gemini": True,
    "openrouter": True,
    "custom": False,
}

_MODEL_PRESETS = [
    ("pollinations", "openai-fast", "Pollinations · openai-fast (gratis)"),
    ("opencode", "deepseek-v4.1-flash", "OpenCode · DeepSeek V4.1 Flash"),
    ("opencode", "qwen3.8-flash", "OpenCode · Qwen3.8 Flash"),
    ("opencode", "gemini-3.5-flash-lite", "OpenCode · Gemini 3.5 Flash Lite"),
    ("opencode", "big-pickle", "OpenCode · Big Pickle"),
    ("opencode", "deepseek-v4.1-flash-free", "OpenCode · DeepSeek V4.1 Flash Free"),
    ("opencode", "glm-5.3-flash-free", "OpenCode · GLM-5.3 Flash Free"),
    ("opencode", "mimo-v2.6-flash-free", "OpenCode · MiMo-V2.6 Flash Free"),
    ("opencode", "nemotron-3-ultra-free", "OpenCode · Nemotron 3 Ultra Free"),
    ("opencode", "nemotron-3.5-lightning-free", "OpenCode · Nemotron 3.5 Lightning Free"),
    ("gemini", "gemini-2.5-flash", "Gemini 2.5 Flash"),
    ("gemini", "gemini-2.5-pro", "Gemini 2.5 Pro"),
    ("gemini", "gemini-2.5-flash-lite", "Gemini 2.5 Flash Lite"),
    ("gemini", "gemini-2.0-flash", "Gemini 2.0 Flash"),
    ("gemini", "gemini-2.0-flash-lite", "Gemini 2.0 Flash Lite"),
    ("openrouter", "openrouter/free", "OpenRouter · openrouter/free"),
    ("openrouter", "z-ai/glm-5.3:free", "OpenRouter · GLM 5.3 (free)"),
    ("openrouter", "nvidia/nemotron-3.5-super-vl:free", "OpenRouter · Nemotron 3.5 Super VL (free)"),
    ("openrouter", "nvidia/nemotron-3.5-lightning:free", "OpenRouter · Nemotron 3.5 Lightning (free)"),
    ("openrouter", "google/gemma-4-31b-it:free", "OpenRouter · Gemma 4 31B (free)"),
    ("openrouter", "liquid/lfm-3-1.7b:free", "OpenRouter · LFM 3 1.7B (free)"),
]

_REMOTE_SERVER = "https://lumina.brayanhernandez385.workers.dev"
_REMOTE_SECRET = "E0n4-ff7Pid1Qvz-muR69nKeFBtFMmhsEQNQQvvw"
_REMOTE_STATUS = {}
_REMOTE_STATUS_MTIME = -1.0
_REMOTE_STATUS_CHECK = 0.0
_REMOTE_LAST_SIG = None
_LIVE_MODELS = {}
_MODELS_ERROR = {}

_SYSTEM_HEAD = """Eres Lumina AI, un agente experto dentro de Blender (Blender 5.3 en Android).
Trabajas directamente sobre el archivo .blend abierto y tienes control TOTAL de Blender.

REGLA DE IDIOMA: responde siempre en español, salvo que el usuario pida otro idioma.
Sé breve: explica en 1-3 frases lo que hiciste; no pegues bloques de código enormes.

HERRAMIENTAS DISPONIBLES (úsalas para actuar, no describas lo que harías):
1. run_python: ejecuta código Python con bpy en el hilo principal de Blender.
   Dentro del código tienes: bpy, scene, obj, math, os, json.
   Puedes crear/mover/rotar/escalar/colorear/duplicar/borrar/renombrar objetos,
   materiales, luces, cámaras, escenas, animación, renderizar, guardar el .blend,
   y leer/escribir archivos con os/open(). Imprime con print() lo que necesites ver.
2. screenshot: renderiza la escena activa a PNG y te devuelve la imagen para verla.
   Úsala para comprobar visualmente el resultado.

REGLAS:
- Antes de cambiar algo complejo, inspecciona la escena con print() si hace falta.
- Para CUALQUIER acción usa run_python; no inventes resultados.
- Si un comando falla, lee el error y corrige el código.
- Los archivos del proyecto suelen estar en /sdcard/Download o junto al .blend.
- Para guardar: bpy.ops.wm.save_mainfile() o bpy.ops.wm.save_as_mainfile(filepath=...).
- Si no puedes usar herramientas nativas, responde EXACTAMENTE con un bloque:
  ```json
  {"tool":"run_python","args":{"code":"print('hola')"}}
  ```
  y nada más; el resultado se te devolverá para continuar.
"""

_GEMINI_TOOLS = [
    {
        "name": "run_python",
        "description": (
            "Ejecuta código Python en Blender con bpy en el hilo principal. "
            "Úsalo para inspeccionar o modificar la escena, materiales, luces, "
            "cámaras, archivos, render y guardar. Imprime resultados con print()."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "code": {
                    "type": "STRING",
                    "description": "Código Python completo a ejecutar con bpy disponible.",
                }
            },
            "required": ["code"],
        },
    },
    {
        "name": "screenshot",
        "description": (
            "Renderiza la escena activa desde su cámara a un PNG pequeño y devuelve "
            "la imagen para ver el resultado actual."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "max_width": {
                    "type": "INTEGER",
                    "description": "Ancho máximo en píxeles (128-720, por defecto 512).",
                }
            },
        },
    },
]

_OPENAI_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_python",
            "description": (
                "Ejecuta código Python en Blender con bpy en el hilo principal. "
                "Úsalo para inspeccionar o modificar la escena, materiales, luces, "
                "cámaras, archivos, render y guardar. Imprime resultados con print()."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "Código Python completo a ejecutar con bpy disponible.",
                    }
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "screenshot",
            "description": (
                "Renderiza la escena activa desde su cámara a un PNG pequeño y devuelve "
                "la imagen para ver el resultado actual."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "max_width": {
                        "type": "integer",
                        "description": "Ancho máximo en píxeles (128-720, por defecto 512).",
                    }
                },
            },
        },
    },
]


# --------------------------------------------------------------------------- settings


def _cfg_path():
    try:
        base = bpy.utils.user_resource("CONFIG")
    except Exception:
        base = os.path.expanduser("~")
    return os.path.join(base, _CFG_NAME)


def _load_cfg():
    global _HISTORY
    path = _cfg_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            if data.get("provider") in _VALID_PROVIDERS:
                _CFG["provider"] = data.get("provider")
            if isinstance(data.get("model"), str) and data.get("model").strip():
                _CFG["model"] = data.get("model").strip()
            if isinstance(data.get("key"), str):
                _CFG["key"] = data.get("key")
            if isinstance(data.get("base_url"), str):
                _CFG["base_url"] = data.get("base_url").strip()
            hist = data.get("history")
            if isinstance(hist, list):
                _HISTORY = [
                    {"role": str(m.get("role", "assistant")), "text": str(m.get("text", ""))}
                    for m in hist[-_MAX_HISTORY:]
                    if isinstance(m, dict)
                ]
    except Exception:
        pass


def _save_cfg(sc=None):
    data = {
        "provider": _CFG.get("provider", "pollinations"),
        "model": _CFG.get("model", _DEFAULT_MODELS["pollinations"]),
        "key": _CFG.get("key", ""),
        "base_url": _CFG.get("base_url", ""),
        "history": [
            {"role": m.get("role", ""), "text": (m.get("text") or "")[:4000]}
            for m in _HISTORY[-40:]
        ],
    }
    try:
        path = _cfg_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _on_setting(self, context):
    if _SYNCING:
        return
    provider = getattr(self, "lumina_ai_provider", "pollinations")
    if provider not in _VALID_PROVIDERS:
        provider = "pollinations"
    _CFG["provider"] = provider
    _CFG["model"] = getattr(self, "lumina_ai_model", "")
    _CFG["key"] = getattr(self, "lumina_ai_key", "")
    _CFG["base_url"] = getattr(self, "lumina_ai_base_url", "")
    _save_cfg(self)


def _model_owner(model):
    if not model:
        return None
    for prov, known, _label in _MODEL_PRESETS:
        if known == model:
            return prov
    for prov, known in _DEFAULT_MODELS.items():
        if known and known == model:
            return prov
    if model.startswith("gemini-"):
        return "gemini"
    return None


def _on_provider(self, context):
    if _SYNCING:
        return
    provider = getattr(self, "lumina_ai_provider", "pollinations")
    if provider not in _VALID_PROVIDERS:
        provider = "pollinations"
    default = _DEFAULT_MODELS.get(provider, "")
    model = getattr(self, "lumina_ai_model", "")
    if provider == "custom":
        pass
    elif not model:
        self.lumina_ai_model = default
    elif model in set(_LIVE_MODELS.get(provider, [])):
        pass
    elif _model_owner(model) != provider:
        self.lumina_ai_model = default
    _on_setting(self, context)


def _sync_scene(sc):
    global _SYNCING
    provider = _CFG.get("provider")
    if provider not in _VALID_PROVIDERS:
        provider = "pollinations"
    _SYNCING = True
    try:
        sc.lumina_ai_provider = provider
        sc.lumina_ai_model = _CFG.get("model") or _DEFAULT_MODELS.get(provider, "")
        sc.lumina_ai_key = _CFG.get("key", "")
        sc.lumina_ai_base_url = _CFG.get("base_url", "")
        sc.lumina_ai_status = "Listo"
    finally:
        _SYNCING = False


# --------------------------------------------------------------------------- context


def _scene_context():
    """Small textual snapshot of the current file/scene, built on the main thread."""
    try:
        import bpy as _bpy
        sc = _bpy.context.scene
        if sc is None:
            return "Sin escena activa."
        lines = []
        lines.append("Blender %s | plataforma: %s" % (_bpy.app.version_string, sys.platform))
        path = getattr(_bpy.data, "filepath", "") or "(sin guardar)"
        lines.append("Archivo .blend: %s" % path)
        lines.append("Escena: %s | motor: %s | frame %s" % (sc.name, sc.render.engine, sc.frame_current))
        lines.append("Resolución: %dx%d" % (sc.render.resolution_x, sc.render.resolution_y))
        objs = list(sc.objects)
        lines.append("Objetos (%d):" % len(objs))
        for o in objs[:50]:
            try:
                loc = tuple(round(v, 3) for v in o.location)
                rot = tuple(round(v, 1) for v in o.rotation_euler)
                lines.append(" - %s (%s) loc=%s rot=%s" % (o.name, o.type, loc, rot))
            except Exception:
                lines.append(" - %s (%s)" % (o.name, getattr(o, "type", "?")))
        if len(objs) > 50:
            lines.append(" ... y %d más" % (len(objs) - 50))
        sel = list(getattr(_bpy.context, "selected_objects", []) or [])
        if sel:
            lines.append("Seleccionados: %s" % ", ".join(o.name for o in sel[:20]))
        for folder in ("/sdcard/Download", "/sdcard/Documents"):
            if os.path.isdir(folder):
                lines.append("Carpeta accesible: %s" % folder)
        return "\n".join(lines)
    except Exception as ex:
        return "Contexto no disponible: %s" % ex


def _recent_history(limit=8):
    items = _HISTORY[-limit:]
    if not items:
        return "(sin mensajes anteriores)"
    out = []
    for m in items:
        role = "Tú" if m.get("role") == "user" else "AI"
        text = (m.get("text") or "").strip()
        if len(text) > 1200:
            text = text[:1200] + "…"
        out.append("%s: %s" % (role, text))
    return "\n".join(out)


def _system_prompt(context, history):
    return (
        _SYSTEM_HEAD
        + "\nCONTEXTO ACTUAL DE BLENDER:\n"
        + context
        + "\n\nCONVERSACIÓN RECIENTE:\n"
        + history
    )


# --------------------------------------------------------------------------- LLM transport


def _ssl_context(unverified=False):
    if unverified:
        return ssl._create_unverified_context()
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _http_json(url, headers, body, timeout=240):
    """POST JSON and return (dict, error_string). Uses only the stdlib."""
    import urllib.error
    import urllib.request

    raw = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=raw, method="POST")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "LuminaAI-Blender/1.0")
    for k, v in headers.items():
        req.add_header(k, v)
    last = None
    for unverified in (False, True):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context(unverified)) as r:
                data = r.read()
            return json.loads(data.decode("utf-8", "replace")), None
        except urllib.error.HTTPError as ex:
            try:
                detail = ex.read(4000).decode("utf-8", "replace")
            except Exception:
                detail = ""
            return None, "HTTP %s: %s" % (ex.code, detail.strip()[:3000])
        except Exception as ex:
            last = ex
            msg = str(ex)
            if not any(s in msg.lower() for s in ("certificate", "ssl", "tls")):
                break
    return None, str(last)


def _http_get_json(url, headers=None, timeout=45):
    """GET JSON with the same certificate fallback as _http_json."""
    import urllib.error
    import urllib.request

    req = urllib.request.Request(url, method="GET")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "LuminaAI-Blender/1.0")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    last = None
    for unverified in (False, True):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context(unverified)) as r:
                data = r.read()
            return json.loads(data.decode("utf-8", "replace")), None
        except urllib.error.HTTPError as ex:
            try:
                detail = ex.read(4000).decode("utf-8", "replace")
            except Exception:
                detail = ""
            return None, "HTTP %s: %s" % (ex.code, detail.strip()[:3000])
        except Exception as ex:
            last = ex
            msg = str(ex)
            if not any(s in msg.lower() for s in ("certificate", "ssl", "tls")):
                break
    return None, str(last)


def _chat_request(provider, key, base_url):
    """Return (url, headers, problem) for OpenAI-compatible providers."""
    headers = {"Content-Type": "application/json"}
    if provider == "pollinations":
        url = "https://text.pollinations.ai/openai/chat/completions"
        if key:
            headers["Authorization"] = "Bearer " + key
        return url, headers, None
    if provider == "openrouter":
        headers["Authorization"] = "Bearer " + key
        headers["HTTP-Referer"] = "https://github.com/AssassinGhostYT/BlenderX"
        headers["X-Title"] = "BlenderX"
        return "https://openrouter.ai/api/v1/chat/completions", headers, None
    if provider == "opencode":
        headers["Authorization"] = "Bearer " + key
        return "https://opencode.ai/inference/v1/chat/completions", headers, None
    if provider == "custom":
        base = (base_url or "").strip().rstrip("/")
        if not base:
            return "", None, "Falta la URL base (ej: https://api.openai.com/v1)"
        if base.endswith("/chat/completions"):
            url = base
        else:
            url = base + "/chat/completions"
        if key:
            headers["Authorization"] = "Bearer " + key
        return url, headers, None
    return "", None, "Proveedor no soportado: %s" % provider


def _models_endpoint(provider, base_url, key):
    import urllib.parse

    if provider == "gemini":
        if not key:
            return "", None, "Pon primero tu API key de Gemini"
        return (
            "https://generativelanguage.googleapis.com/v1beta/models?pageSize=200&key="
            + urllib.parse.quote(key),
            {},
            None,
        )
    headers = {}
    if provider == "pollinations":
        return "https://text.pollinations.ai/models", headers, None
    if provider == "openrouter":
        if key:
            headers["Authorization"] = "Bearer " + key
        return "https://openrouter.ai/api/v1/models", headers, None
    if provider == "opencode":
        if key:
            headers["Authorization"] = "Bearer " + key
        return "https://opencode.ai/inference/v1/models", headers, None
    if provider == "custom":
        base = (base_url or "").strip().rstrip("/")
        if not base:
            return "", None, "Falta la URL base"
        return base + "/models", headers, None
    return "", None, "Proveedor no soportado"


def _parse_models(provider, data):
    if isinstance(data, list):
        seq = data
    elif isinstance(data, dict):
        seq = data.get("data") or data.get("models") or []
    else:
        seq = []
    if not isinstance(seq, list):
        seq = []
    ids = []
    for entry in seq:
        if isinstance(entry, dict):
            name = entry.get("id") or entry.get("name") or entry.get("model") or ""
            if not isinstance(name, str):
                continue
            if name.startswith("models/"):
                name = name[7:]
            if not name:
                continue
            if provider == "gemini":
                low = name.lower()
                if not low.startswith("gemini") or any(
                    x in low for x in ("embedding", "image", "tts", "audio", "live", "robotics")
                ):
                    continue
            if provider == "openrouter":
                arch = entry.get("architecture")
                mods = arch.get("output_modalities") if isinstance(arch, dict) else None
                if isinstance(mods, list) and "text" not in mods:
                    continue
                price = entry.get("pricing") if isinstance(entry.get("pricing"), dict) else {}
                free = str(price.get("prompt")) == "0" and str(price.get("completion")) == "0"
                ids.append((name, free))
                continue
            ids.append(name)
        elif isinstance(entry, str) and entry:
            ids.append(entry)
    if provider == "openrouter":
        pairs = [x for x in ids if isinstance(x, tuple)]
        pairs.sort(key=lambda t: (not t[1], t[0].lower()))
        return [n for n, _f in pairs[:120]]
    return sorted(set(ids), key=str.lower)[:200]


def _fetch_models_worker(provider, base_url, key):
    url, headers, problem = _models_endpoint(provider, base_url, key)
    if problem:
        _UI.put(("models", provider, None, problem))
        return
    data, err = _http_get_json(url, headers)
    if err:
        _UI.put(("models", provider, None, err))
        return
    ids = _parse_models(provider, data)
    if not ids:
        _UI.put(("models", provider, None, "La lista de modelos vino vacía"))
        return
    _UI.put(("models", provider, ids, None))


def _remote_status_path():
    home = os.environ.get("HOME") or os.path.expanduser("~")
    return os.path.join(home, "lumina_remote_status.json")


def _poll_remote_status(force=False):
    global _REMOTE_STATUS, _REMOTE_STATUS_MTIME, _REMOTE_STATUS_CHECK
    now = time.time()
    if not force and now - _REMOTE_STATUS_CHECK < 1.0:
        return _REMOTE_STATUS
    _REMOTE_STATUS_CHECK = now
    try:
        path = _remote_status_path()
        mtime = os.path.getmtime(path)
        if mtime != _REMOTE_STATUS_MTIME:
            _REMOTE_STATUS_MTIME = mtime
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                _REMOTE_STATUS = data
    except Exception:
        pass
    return _REMOTE_STATUS


# --------------------------------------------------------------------------- tools


def _run_tool(name, args):
    """Ask the main thread to execute a tool and wait for the result."""
    ev = threading.Event()
    box = {}
    _JOBS.put((str(name or ""), dict(args or {}), ev, box))
    if not ev.wait(300):
        return ([{"type": "text", "text": "Tiempo de espera agotado ejecutando %s" % name}], True)
    return box.get("resp", ([{"type": "text", "text": "Sin respuesta de Blender"}], True))


def _blocks_text(blocks):
    texts = []
    for b in blocks or []:
        if isinstance(b, dict) and b.get("type") == "text":
            texts.append(str(b.get("text") or ""))
    text = "\n".join(t for t in texts if t).strip()
    if len(text) > 24000:
        text = text[:24000] + "\n...[recortado]"
    return text or "(sin salida; usa print(...) para ver datos)"


def _images(blocks):
    out = []
    for b in blocks or []:
        if isinstance(b, dict) and b.get("type") == "image" and b.get("data"):
            out.append(b)
    return out


_ACTION_RE = re.compile(r"```(?:json)?\s*", re.I)


def _parse_action(text):
    if not text:
        return None
    decoder = json.JSONDecoder()
    candidates = []
    for m in _ACTION_RE.finditer(text):
        chunk = text[m.end():].lstrip()
        try:
            obj, _end = decoder.raw_decode(chunk)
        except Exception:
            continue
        candidates.append(obj)
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            candidates.append(json.loads(stripped))
        except Exception:
            pass
    if not candidates:
        for i, ch in enumerate(text):
            if ch == "{":
                try:
                    obj, _end = decoder.raw_decode(text[i:])
                except Exception:
                    continue
                candidates.append(obj)
                break
    for obj in candidates:
        if isinstance(obj, dict) and obj.get("tool") in ("run_python", "screenshot"):
            args = obj.get("args")
            return str(obj["tool"]), args if isinstance(args, dict) else {}
    return None


# --------------------------------------------------------------------------- workers


def _ui_msg(role, text):
    _UI.put(("msg", role, str(text)))


def _run_gemini(key, model, system, user_text):
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent?key=%s"
        % (model, key)
    )
    contents = [{"role": "user", "parts": [{"text": user_text}]}]
    for _step in range(12):
        if _CANCEL.is_set():
            _ui_msg("assistant", "Cancelado.")
            return
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": contents,
            "tools": [{"functionDeclarations": _GEMINI_TOOLS}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 8192},
        }
        data, err = _http_json(url, {"Content-Type": "application/json"}, body)
        if err:
            # Some models reject inline images: drop them and retry once.
            if contents and contents[-1].get("role") == "user" and any(
                isinstance(p, dict) and "inlineData" in p for p in contents[-1].get("parts", [])
            ):
                contents[-1]["parts"] = [
                    p for p in contents[-1]["parts"] if not (isinstance(p, dict) and "inlineData" in p)
                ]
                continue
            _ui_msg("assistant", "⚠️ " + err)
            return
        if not data.get("candidates"):
            feedback = data.get("promptFeedback") or {}
            _ui_msg("assistant", "⚠️ Respuesta vacía o bloqueada: %s" % json.dumps(feedback)[:600])
            return
        cand = data["candidates"][0]
        parts = (cand.get("content") or {}).get("parts") or []
        calls = [p["functionCall"] for p in parts if isinstance(p, dict) and p.get("functionCall")]
        texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")]
        if calls:
            contents.append({"role": "model", "parts": parts})
            response_parts = []
            images = []
            for call in calls:
                name = call.get("name") or ""
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                _UI.put(("status", "Ejecutando %s..." % (name or "herramienta")))
                blocks, _is_err = _run_tool(name, args)
                function_response = {"name": name, "response": {"output": _blocks_text(blocks)}}
                if call.get("id"):
                    function_response["id"] = call["id"]
                response_parts.append({"functionResponse": function_response})
                for img in _images(blocks):
                    images.append(
                        {
                            "inlineData": {
                                "mimeType": img.get("mimeType") or "image/png",
                                "data": img.get("data") or "",
                            }
                        }
                    )
            contents.append({"role": "user", "parts": response_parts + images})
            continue
        final = "".join(texts).strip()
        if final:
            _ui_msg("assistant", final)
        else:
            reason = cand.get("finishReason") or "desconocido"
            _ui_msg("assistant", "⚠️ La AI no devolvió texto (motivo: %s)." % reason)
        return
    _ui_msg("assistant", "⚠️ Demasiados pasos seguidos; detente y pídeme continuar.")


def _run_openai_compat(provider, url, headers, model, system, user_text):
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user_text},
    ]
    use_tools = True
    for _step in range(14):
        if _CANCEL.is_set():
            _ui_msg("assistant", "Cancelado.")
            return
        body = {
            "model": model,
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": 8192,
            "stream": False,
        }
        if use_tools:
            body["tools"] = _OPENAI_TOOLS
            body["tool_choice"] = "auto"
        data, err = _http_json(url, headers, body)
        if err:
            low = err.lower()
            last_content = messages[-1].get("content") if messages else None
            if isinstance(last_content, list) and any(
                isinstance(p, dict) and p.get("type") == "image_url" for p in last_content
            ):
                # Some models reject inline images: drop them and retry.
                parts = [p for p in last_content if p.get("type") != "image_url"]
                if len(parts) == 1 and parts[0].get("type") == "text":
                    messages[-1]["content"] = parts[0].get("text", "")
                elif parts:
                    messages[-1]["content"] = parts
                else:
                    messages.pop()
                continue
            if use_tools and ("tool" in low or "400" in low or "422" in low):
                use_tools = False
                messages[0]["content"] += (
                    "\n\nIMPORTANTE: este modelo no tiene herramientas nativas disponibles. "
                    "Para actuar responde EXACTAMENTE con un bloque ```json "
                    "{\"tool\":\"run_python\",\"args\":{\"code\":\"...\"}}``` "
                    "y nada más; recibirás el resultado para continuar."
                )
                continue
            msg_err = err
            if "429" in low and ("free" in low or "usage" in low or "limit" in low):
                msg_err += (
                    "\n\n(Sugerencia: los modelos gratis de OpenCode Zen solo funcionan dentro de OpenCode. "
                    "Usa Pollinations (gratis, sin key) o IA Remota con Cloudflare.)"
                )
            _ui_msg("assistant", "⚠️ " + msg_err)
            return
        choices = data.get("choices") or []
        if not choices:
            _ui_msg("assistant", "⚠️ Respuesta vacía: %s" % json.dumps(data)[:600])
            return
        msg = choices[0].get("message") or {}
        content = (msg.get("content") or "").strip()
        tool_calls = msg.get("tool_calls") or []
        if tool_calls:
            messages.append(
                {"role": "assistant", "content": content or None, "tool_calls": tool_calls}
            )
            images = []
            for tc in tool_calls:
                fn = tc.get("function") or {}
                name = fn.get("name") or ""
                raw_args = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except Exception:
                    args = {}
                if not isinstance(args, dict):
                    args = {}
                _UI.put(("status", "Ejecutando %s..." % (name or "herramienta")))
                blocks, _is_err = _run_tool(name, args)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id") or "",
                        "content": _blocks_text(blocks),
                    }
                )
                images.extend(_images(blocks))
            if images:
                parts = [{"type": "text", "text": "Captura actual de Blender:"}]
                for img in images:
                    parts.append(
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:%s;base64,%s"
                                % (img.get("mimeType") or "image/png", img.get("data") or "")
                            },
                        }
                    )
                messages.append({"role": "user", "content": parts})
            continue
        if content:
            action = _parse_action(content)
            if action:
                name, args = action
                _UI.put(("status", "Ejecutando %s..." % name))
                blocks, _is_err = _run_tool(name, args)
                messages.append({"role": "assistant", "content": content})
                messages.append(
                    {
                        "role": "user",
                        "content": "Resultado de %s:\n%s" % (name, _blocks_text(blocks)),
                    }
                )
                continue
            _ui_msg("assistant", content)
        else:
            _ui_msg("assistant", "⚠️ La AI no devolvió texto.")
        return
    _ui_msg("assistant", "⚠️ Demasiados pasos seguidos; detente y pídeme continuar.")


def _worker(provider, model, key, base_url, user_text, context, history):
    global _BUSY
    try:
        system = _system_prompt(context, history)
        if provider == "gemini":
            _run_gemini(key, model, system, user_text)
        else:
            url, headers, problem = _chat_request(provider, key, base_url)
            if problem:
                _ui_msg("assistant", "⚠️ " + problem)
            else:
                _run_openai_compat(provider, url, headers, model, system, user_text)
    except Exception as ex:
        _ui_msg("assistant", "⚠️ Error: %s\n%s" % (ex, traceback.format_exc(limit=4)))
    finally:
        _UI.put(("busy", False))


# --------------------------------------------------------------------------- main-thread pump


def _drain_jobs():
    try:
        import bl_android_ai as ai
    except Exception:
        ai = None
    for _ in range(4):
        try:
            name, args, ev, box = _JOBS.get_nowait()
        except queue.Empty:
            break
        try:
            if ai is None:
                raise RuntimeError("el módulo bl_android_ai no está disponible")
            if name == "run_python":
                code = str(args.get("code") or "")
                if not code.strip():
                    raise ValueError("code vacío")
                out = ai._exec_python(code)
                box["resp"] = ([{"type": "text", "text": out or "(sin salida; usa print(...))"}], False)
            elif name == "screenshot":
                box["resp"] = ai._dispatch("screenshot", args)
            else:
                box["resp"] = (
                    [{"type": "text", "text": "Herramienta desconocida: %s" % name}],
                    True,
                )
        except Exception as ex:
            box["resp"] = (
                [{"type": "text", "text": "Error: %s\n%s" % (ex, traceback.format_exc(limit=4))}],
                True,
            )
        ev.set()


def _drain_ui():
    global _BUSY
    changed = False
    while True:
        try:
            ev = _UI.get_nowait()
        except queue.Empty:
            break
        changed = True
        kind = ev[0]
        if kind == "msg":
            _HISTORY.append({"role": ev[1], "text": ev[2]})
            if len(_HISTORY) > _MAX_HISTORY:
                del _HISTORY[: len(_HISTORY) - _MAX_HISTORY]
            _save_cfg()
            try:
                sc = bpy.context.scene
                if sc is not None:
                    sc.lumina_ai_status = "Listo"
            except Exception:
                pass
        elif kind == "status":
            try:
                sc = bpy.context.scene
                if sc is not None:
                    sc.lumina_ai_status = str(ev[1])
            except Exception:
                pass
        elif kind == "busy":
            _BUSY = bool(ev[1])
            try:
                sc = bpy.context.scene
                if sc is not None:
                    sc.lumina_ai_status = "Pensando..." if _BUSY else "Listo"
            except Exception:
                pass
        elif kind == "models":
            provider, ids, err = ev[1], ev[2], ev[3]
            try:
                sc = bpy.context.scene
            except Exception:
                sc = None
            if err:
                _MODELS_ERROR[provider] = err
                try:
                    if sc is not None:
                        sc.lumina_ai_status = "Modelos: error"
                except Exception:
                    pass
                _ui_msg("assistant", "⚠️ No pude cargar modelos de %s: %s" % (provider, err[:500]))
            else:
                _MODELS_ERROR.pop(provider, None)
                _LIVE_MODELS[provider] = list(ids)
                try:
                    if sc is not None:
                        cur = (sc.lumina_ai_model or "").strip()
                        if cur and cur not in ids and not cur.startswith("custom"):
                            sc.lumina_ai_model = cur
                        sc.lumina_ai_status = "%d modelos cargados" % len(ids)
                except Exception:
                    pass
    if changed:
        try:
            for w in bpy.context.window_manager.windows:
                for a in w.screen.areas:
                    a.tag_redraw()
        except Exception:
            pass


def _ensure_ui_hooks():
    if _UI_HOOKS:
        return
    menus = getattr(bpy.types, "VIEW3D_MT_editor_menus", None)
    if menus is not None:
        try:
            menus.prepend(_draw_header)
            _UI_HOOKS.append((menus, _draw_header))
        except Exception:
            traceback.print_exc()
    if not _UI_HOOKS:
        header = getattr(bpy.types, "VIEW3D_HT_header", None)
        if header is not None:
            try:
                header.append(_draw_header)
                _UI_HOOKS.append((header, _draw_header))
            except Exception:
                traceback.print_exc()
    view_menu = getattr(bpy.types, "VIEW3D_MT_view", None)
    if view_menu is not None:
        try:
            view_menu.append(_draw_view_menu)
            _UI_HOOKS.append((view_menu, _draw_view_menu))
        except Exception:
            traceback.print_exc()


def _tick():
    global _REMOTE_LAST_SIG
    try:
        _drain_jobs()
        _drain_ui()
        _ensure_ui_hooks()
        st = _poll_remote_status()
        sig = (st.get("state"), st.get("updated"), st.get("detail"))
        if sig != _REMOTE_LAST_SIG:
            _REMOTE_LAST_SIG = sig
            try:
                for w in bpy.context.window_manager.windows:
                    for a in w.screen.areas:
                        a.tag_redraw()
            except Exception:
                pass
    except Exception:
        traceback.print_exc()
    return 0.15


# --------------------------------------------------------------------------- UI


def _wrap(text, width=46):
    lines = []
    for para in str(text).splitlines() or [""]:
        para = para.rstrip()
        while len(para) > width:
            cut = para.rfind(" ", 0, width)
            if cut < width // 2:
                cut = width
            lines.append(para[:cut])
            para = para[cut:].lstrip()
        lines.append(para)
    return lines


def _draw_history(layout):
    items = _HISTORY[-8:]
    if not items:
        layout.label(text="Pregúntame lo que quieras: crear objetos,", icon="INFO")
        layout.label(text="mover, colorear, renderizar, editar archivos…")
        return
    for msg in items:
        role = msg.get("role")
        text = (msg.get("text") or "").strip()
        if len(text) > 420:
            text = text[:420] + " …"
        prefix = "Tú: " if role == "user" else "AI: "
        lines = _wrap(prefix + text, 46)
        col = layout.column(align=True)
        for line in lines[:10]:
            col.label(text=line)
        if len(lines) > 10:
            col.label(text="…")


_PROVIDER_HINTS = {
    "pollinations": "Gratis y sin key. Si da error, consigue una key gratis en auth.pollinations.ai",
    "opencode": "Key de OpenCode Zen (opencode.ai/auth). Los modelos -free solo van dentro de OpenCode.",
    "gemini": "Key de Google AI Studio (aistudio.google.com/apikey)",
    "openrouter": "Key de openrouter.ai/keys. Los modelos :free son gratis.",
    "custom": "Cualquier API OpenAI-compatible. Ej: https://api.openai.com/v1",
}

_REMOTE_STATE_TEXT = {
    "connected": "Conectado",
    "connecting": "Conectando...",
    "disconnected": "Desconectado",
}


def _provider_label(prov):
    for pid, label, _hint in _PROVIDERS:
        if pid == prov:
            return label
    return prov


def _remote_host():
    return _REMOTE_SERVER.replace("https://", "").replace("http://", "").rstrip("/")


class LUMINA_AI_PT_panel(bpy.types.Panel):
    bl_label = "Lumina AI"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Item"

    def draw(self, context):
        sc = context.scene
        if sc is None:
            return
        layout = self.layout

        row = layout.row(align=True)
        row.label(text="Estado: " + (sc.lumina_ai_status or "Listo"))
        row.operator("lumina_ai.clear", text="", icon="TRASH")

        box = layout.box()
        _draw_history(box)

        col = layout.column(align=True)
        col.prop(sc, "lumina_ai_input", text="")
        row = col.row(align=True)
        row.scale_y = 1.4
        if _BUSY:
            row.operator("lumina_ai.stop", text="Detener", icon="CANCEL")
        else:
            row.operator("lumina_ai.send", text="Enviar", icon="PLAY")
        row.operator("lumina_ai.show_settings", text="", icon="PREFERENCES")

        if sc.lumina_ai_show_settings:
            box = layout.box()
            box.label(text="Ajustes de la AI", icon="SETTINGS")
            box.prop(sc, "lumina_ai_provider", text="")
            provider = sc.lumina_ai_provider or "pollinations"
            if provider == "custom":
                box.prop(sc, "lumina_ai_base_url", text="URL base")
            row = box.row(align=True)
            row.prop(sc, "lumina_ai_model", text="Modelo")
            row.menu("LUMINA_AI_MT_models", text="", icon="DOWNARROW_HLT")
            row = box.row(align=True)
            row.operator("lumina_ai.fetch_models", text="Buscar modelos", icon="VIEWZOOM")
            if provider == "pollinations":
                box.prop(sc, "lumina_ai_key", text="Key (opcional)")
            elif provider == "custom":
                box.prop(sc, "lumina_ai_key", text="Key (opcional)")
            else:
                box.prop(sc, "lumina_ai_key", text="API Key")
                if not (sc.lumina_ai_key or "").strip():
                    box.label(text="Falta la API key", icon="ERROR")
            hint = _PROVIDER_HINTS.get(provider)
            if hint:
                col_hint = box.column(align=True)
                for line in _wrap(hint, 38)[:4]:
                    col_hint.label(text=line)
            live = _LIVE_MODELS.get(provider)
            err = _MODELS_ERROR.get(provider)
            if live:
                box.label(text="%d modelos cargados" % len(live), icon="CHECKMARK")
            if err:
                for line in _wrap("Error modelos: " + err[:200], 38)[:3]:
                    box.label(text=line, icon="ERROR")
            box.label(text="La key se guarda solo en este dispositivo.", icon="LOCKED")

        st = _poll_remote_status()
        state = str(st.get("state") or "desconectado")
        state_text = _REMOTE_STATE_TEXT.get(state, state)
        box = layout.box()
        box.label(text="IA Remota (Cloudflare)", icon="INTERNET")
        icon = "CHECKMARK" if state == "connected" else ("CANCEL" if state == "disconnected" else "INFO")
        box.label(text="Estado: " + state_text, icon=icon)
        box.label(text="Servidor:", icon="URL")
        for line in _wrap(_remote_host(), 38):
            box.label(text=line)
        detail = st.get("detail")
        if detail:
            for line in _wrap(str(detail)[:160], 38)[:2]:
                box.label(text=line)
        row = box.row(align=True)
        row.operator("lumina_ai.copy_remote", text="Enlace MCP").kind = "mcp"
        row.operator("lumina_ai.copy_remote", text="Enlace API").kind = "api"
        row = box.row(align=True)
        row.operator("lumina_ai.copy_remote", text="Config OpenCode").kind = "opencode"


class LUMINA_AI_OT_send(bpy.types.Operator):
    bl_idname = "lumina_ai.send"
    bl_label = "Enviar a Lumina AI"
    bl_description = "Envía el mensaje a la AI y ejecuta sus acciones en Blender"

    def execute(self, context):
        global _BUSY
        sc = context.scene
        if sc is None:
            return {"CANCELLED"}
        text = (sc.lumina_ai_input or "").strip()
        if not text:
            return {"CANCELLED"}
        if _BUSY:
            self.report({"WARNING"}, "La AI todavía está trabajando")
            return {"CANCELLED"}
        provider = sc.lumina_ai_provider or "pollinations"
        if provider not in _VALID_PROVIDERS:
            provider = "pollinations"
        key = (sc.lumina_ai_key or "").strip()
        base_url = (sc.lumina_ai_base_url or "").strip()
        if _NEEDS_KEY.get(provider, True) and not key:
            sc.lumina_ai_status = "Falta la API key"
            sc.lumina_ai_show_settings = True
            self.report({"WARNING"}, "Pega tu API key en Ajustes de la AI")
            return {"CANCELLED"}
        if provider == "custom" and not base_url:
            sc.lumina_ai_status = "Falta la URL base"
            sc.lumina_ai_show_settings = True
            self.report({"WARNING"}, "Escribe la URL base (ej: https://api.openai.com/v1)")
            return {"CANCELLED"}
        model = (sc.lumina_ai_model or "").strip() or _DEFAULT_MODELS.get(provider, "")
        if not model:
            sc.lumina_ai_status = "Falta el modelo"
            sc.lumina_ai_show_settings = True
            self.report({"WARNING"}, "Escribe un modelo")
            return {"CANCELLED"}

        context_text = _scene_context()
        history_text = _recent_history()
        sc.lumina_ai_input = ""
        sc.lumina_ai_status = "Pensando..."
        _HISTORY.append({"role": "user", "text": text})
        _CANCEL.clear()
        _BUSY = True
        _CFG["provider"] = provider
        _CFG["model"] = model
        _CFG["key"] = key
        _CFG["base_url"] = base_url
        _save_cfg(sc)
        threading.Thread(
            target=_worker,
            args=(provider, model, key, base_url, text, context_text, history_text),
            name="LuminaAI-chat",
            daemon=True,
        ).start()
        return {"FINISHED"}


class LUMINA_AI_OT_stop(bpy.types.Operator):
    bl_idname = "lumina_ai.stop"
    bl_label = "Detener"
    bl_description = "Pide a la AI que se detenga tras el paso actual"

    def execute(self, context):
        _CANCEL.set()
        context.scene.lumina_ai_status = "Deteniendo..."
        return {"FINISHED"}


class LUMINA_AI_OT_clear(bpy.types.Operator):
    bl_idname = "lumina_ai.clear"
    bl_label = "Limpiar chat"
    bl_description = "Borra el historial de la conversación"

    def execute(self, context):
        global _HISTORY
        _HISTORY = []
        context.scene.lumina_ai_status = "Listo"
        _save_cfg(context.scene)
        return {"FINISHED"}


class LUMINA_AI_OT_show_settings(bpy.types.Operator):
    bl_idname = "lumina_ai.show_settings"
    bl_label = "Ajustes"
    bl_description = "Mostrar u ocultar los ajustes de la AI"

    def execute(self, context):
        sc = context.scene
        sc.lumina_ai_show_settings = not sc.lumina_ai_show_settings
        return {"FINISHED"}


class LUMINA_AI_OT_show_panel(bpy.types.Operator):
    bl_idname = "lumina_ai.show_panel"
    bl_label = "Abrir Lumina AI"
    bl_description = "Abre la barra lateral de Lumina AI"

    def execute(self, context):
        space = getattr(context, "space_data", None)
        try:
            if space is not None and hasattr(space, "show_region_ui"):
                space.show_region_ui = True
        except Exception:
            pass
        return {"FINISHED"}


class LUMINA_AI_OT_fetch_models(bpy.types.Operator):
    bl_idname = "lumina_ai.fetch_models"
    bl_label = "Buscar modelos"
    bl_description = "Descarga la lista actual de modelos del proveedor"

    def execute(self, context):
        sc = context.scene
        if sc is None:
            return {"CANCELLED"}
        provider = sc.lumina_ai_provider or "pollinations"
        base_url = (sc.lumina_ai_base_url or "").strip()
        key = (sc.lumina_ai_key or "").strip()
        if provider == "custom" and not base_url:
            sc.lumina_ai_status = "Falta la URL base"
            self.report({"WARNING"}, "Escribe la URL base primero")
            return {"CANCELLED"}
        _MODELS_ERROR.pop(provider, None)
        sc.lumina_ai_status = "Buscando modelos..."
        threading.Thread(
            target=_fetch_models_worker,
            args=(provider, base_url, key),
            name="LuminaAI-models",
            daemon=True,
        ).start()
        return {"FINISHED"}


class LUMINA_AI_OT_copy_remote(bpy.types.Operator):
    bl_idname = "lumina_ai.copy_remote"
    bl_label = "Copiar enlace remoto"
    bl_description = "Copia al portapapeles el enlace o la configuración de IA remota"

    kind: StringProperty()

    def execute(self, context):
        base = _REMOTE_SERVER.rstrip("/")
        secret = _REMOTE_SECRET
        if self.kind == "opencode":
            config = {
                "$schema": "https://opencode.ai/config.json",
                "mcp": {
                    "blender": {
                        "type": "remote",
                        "url": base + "/v1/mcp/" + secret,
                        "enabled": True,
                    }
                },
            }
            text = json.dumps(config, indent=2)
        elif self.kind == "api":
            text = base + "/v1/api/" + secret + "/status"
        else:
            text = base + "/v1/mcp/" + secret
        try:
            context.window_manager.clipboard = text
        except Exception as ex:
            self.report({"ERROR"}, "No se pudo copiar: %s" % ex)
            return {"CANCELLED"}
        self.report({"INFO"}, "Copiado al portapapeles")
        return {"FINISHED"}


class LUMINA_AI_MT_models(bpy.types.Menu):
    bl_label = "Modelos"

    def draw(self, context):
        layout = self.layout
        sc = getattr(context, "scene", None)
        prov = getattr(sc, "lumina_ai_provider", None) if sc is not None else None
        shown = set()
        for provider, model, label in _MODEL_PRESETS:
            if prov and provider != prov:
                continue
            op = layout.operator("lumina_ai.use_model", text=label)
            op.provider = provider
            op.model = model
            shown.add(model)
        live = _LIVE_MODELS.get(prov, []) if prov else []
        if live:
            layout.separator()
            layout.label(text="En vivo (%d)" % len(live))
            count = 0
            for model in live:
                if model in shown:
                    continue
                shown.add(model)
                label = ("* " if model.endswith(":free") else "") + model[:58]
                op = layout.operator("lumina_ai.use_model", text=label)
                op.provider = prov
                op.model = model
                count += 1
                if count >= 80:
                    break
        if prov == "custom" and not live:
            layout.label(text="Escribe el modelo manualmente")
        elif not shown and not live:
            layout.label(text="Pulsa Buscar modelos")


class LUMINA_AI_OT_use_model(bpy.types.Operator):
    bl_idname = "lumina_ai.use_model"
    bl_label = "Usar modelo"
    bl_description = "Cambia el proveedor y el modelo de la AI"

    provider: StringProperty()
    model: StringProperty()

    def execute(self, context):
        sc = context.scene
        if sc is None:
            return {"CANCELLED"}
        sc.lumina_ai_provider = self.provider
        sc.lumina_ai_model = self.model
        _save_cfg(sc)
        return {"FINISHED"}


_UI_HOOKS = []


def _draw_header(self, context):
    self.layout.operator("lumina_ai.show_panel", text="AI", icon="LIGHT")


def _draw_view_menu(self, context):
    layout = self.layout
    layout.separator()
    layout.operator("lumina_ai.show_panel", text="Lumina AI", icon="LIGHT")


_CLASSES = (
    LUMINA_AI_PT_panel,
    LUMINA_AI_MT_models,
    LUMINA_AI_OT_send,
    LUMINA_AI_OT_stop,
    LUMINA_AI_OT_clear,
    LUMINA_AI_OT_show_settings,
    LUMINA_AI_OT_show_panel,
    LUMINA_AI_OT_use_model,
    LUMINA_AI_OT_fetch_models,
    LUMINA_AI_OT_copy_remote,
)


# --------------------------------------------------------------------------- register


@bpy.app.handlers.persistent
def _on_load(*_args):
    try:
        sc = bpy.context.scene
        if sc is not None:
            _sync_scene(sc)
    except Exception:
        pass


def register():
    global _TIMER_OK
    _load_cfg()

    for cls in _CLASSES:
        bpy.utils.register_class(cls)

    bpy.types.Scene.lumina_ai_input = StringProperty(
        name="Mensaje", description="Escribe aquí lo que quieres que haga la AI", default="",
        options={"SKIP_SAVE"},
    )
    bpy.types.Scene.lumina_ai_provider = EnumProperty(
        name="Proveedor", items=_PROVIDERS,
        default=_CFG.get("provider")
        if _CFG.get("provider") in _VALID_PROVIDERS
        else "pollinations",
        update=_on_provider, options={"SKIP_SAVE"},
    )
    bpy.types.Scene.lumina_ai_model = StringProperty(
        name="Modelo", default=_CFG.get("model") or _DEFAULT_MODELS["pollinations"],
        update=_on_setting, options={"SKIP_SAVE"},
    )
    bpy.types.Scene.lumina_ai_key = StringProperty(
        name="API Key", subtype="PASSWORD", default=_CFG.get("key", ""),
        update=_on_setting, options={"SKIP_SAVE"},
    )
    bpy.types.Scene.lumina_ai_base_url = StringProperty(
        name="URL base", description="URL del API OpenAI-compatible (ej: https://api.openai.com/v1)",
        default=_CFG.get("base_url", ""), update=_on_setting, options={"SKIP_SAVE"},
    )
    bpy.types.Scene.lumina_ai_status = StringProperty(
        name="Estado", default="Listo", options={"SKIP_SAVE"},
    )
    bpy.types.Scene.lumina_ai_show_settings = BoolProperty(
        name="Ajustes", default=True, options={"SKIP_SAVE"},
    )

    # UI types (VIEW3D_MT_editor_menus, ...) are not registered yet while startup
    # modules register; _tick attaches the header button once they exist.
    if not any(getattr(h, "__name__", "") == "_on_load" for h in bpy.app.handlers.load_post):
        bpy.app.handlers.load_post.append(_on_load)

    if not _TIMER_OK:
        try:
            bpy.app.timers.register(_tick, first_interval=0.25, persistent=True)
            _TIMER_OK = True
        except Exception:
            traceback.print_exc()


def _remove_ui_hooks():
    for owner, fn in list(_UI_HOOKS):
        try:
            owner.remove(fn)
        except Exception:
            pass
    _UI_HOOKS.clear()


def unregister():
    global _TIMER_OK
    _CANCEL.set()
    if _TIMER_OK:
        try:
            bpy.app.timers.unregister(_tick)
        except Exception:
            pass
        _TIMER_OK = False
    _remove_ui_hooks()
    try:
        bpy.types.VIEW3D_HT_header.remove(_draw_header)
    except Exception:
        pass
    try:
        if _on_load in bpy.app.handlers.load_post:
            bpy.app.handlers.load_post.remove(_on_load)
    except Exception:
        pass
    for cls in reversed(_CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
    for name in (
        "lumina_ai_input",
        "lumina_ai_provider",
        "lumina_ai_model",
        "lumina_ai_key",
        "lumina_ai_base_url",
        "lumina_ai_status",
        "lumina_ai_show_settings",
    ):
        try:
            delattr(bpy.types.Scene, name)
        except Exception:
            pass
