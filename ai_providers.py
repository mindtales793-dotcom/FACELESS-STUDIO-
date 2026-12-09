"""IAs gratuitas usadas pelo Diretor de IA: Gemini (principal), Groq e OpenRouter free.

Todas recebem texto e, opcionalmente, imagens, e devolvem um objeto JSON (o Gemini
também assiste a vídeos públicos do YouTube pelo link). A cadeia
tenta o próximo modelo/provedor quando há limite de cota, modelo indisponível ou
resposta inválida. Modelos pagos do OpenRouter nunca são usados aqui.
"""
from __future__ import annotations

import base64
import os
import re
import threading
import time
from typing import Any, Callable

import requests

import quota_tracker
from keys_mgr import is_active_key

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# Planejar o roteiro exige poucas chamadas (modelo mais forte primeiro); conferir
# miniaturas exige muitas (modelo "lite", com mais cota, primeiro).
GEMINI_PLAN_MODELS = "gemini-3.8-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite"
GEMINI_VISION_MODELS = "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-3.8-flash"
GROQ_PLAN_MODELS = "openai/gpt-oss-120b"
GROQ_VISION_MODELS = "qwen/qwen3.8-27b"
OPENROUTER_MODELS = "openrouter/free"

ENV_KEYS = {"gemini": "GEMINI_API_KEY", "groq": "GROQ_API_KEY", "openrouter": "OPENROUTER_API_KEY"}
MAX_IMAGES = {"gemini": 24, "groq": 3, "openrouter": 8}
# Intervalo mínimo entre chamadas ao mesmo provedor (planos gratuitos limitam por minuto).
DEFAULT_INTERVAL = {"gemini": 4.5, "groq": 2.5, "openrouter": 3.5}

_LOCK = threading.Lock()
_NEXT_SLOT: dict[str, float] = {}
_BLOCKED: dict[str, float] = {}  # "provedor:modelo" -> instante em que volta a valer


class AIUnavailable(RuntimeError):
    """Nenhuma IA gratuita conseguiu responder."""


def key_for(provider: str) -> str:
    value = (os.getenv(ENV_KEYS[provider]) or "").strip()
    if provider == "gemini" and not value:
        value = (os.getenv("GOOGLE_API_KEY") or "").strip()
    return value if is_active_key(value) else ""


def provider_order() -> list[str]:
    raw = os.getenv("AI_ORDER", "gemini,groq,openrouter")
    order = [p.strip().lower() for p in raw.split(",") if p.strip().lower() in ENV_KEYS]
    return [p for p in order if key_for(p)]


def available() -> bool:
    return bool(provider_order())


def models_for(provider: str, vision: bool) -> list[str]:
    if provider == "gemini":
        env, default = ("GEMINI_VISION_MODELS", GEMINI_VISION_MODELS) if vision else ("GEMINI_PLAN_MODELS", GEMINI_PLAN_MODELS)
    elif provider == "groq":
        env, default = ("GROQ_VISION_MODELS", GROQ_VISION_MODELS) if vision else ("GROQ_PLAN_MODELS", GROQ_PLAN_MODELS)
    else:
        env, default = "OPENROUTER_FREE_MODELS", OPENROUTER_MODELS
    models = [m.strip() for m in (os.getenv(env) or default).split(",") if m.strip()]
    if provider == "openrouter":
        # Trava de custo: somente o roteador gratuito ou modelos ":free".
        models = [m for m in models if m == "openrouter/free" or m.endswith(":free")] or [OPENROUTER_MODELS]
    return models


def blocked_snapshot() -> dict[str, float]:
    with _LOCK:
        return dict(_BLOCKED)


def reset_state() -> None:
    with _LOCK:
        _NEXT_SLOT.clear()
        _BLOCKED.clear()


def _blocked(provider: str, model: str) -> bool:
    with _LOCK:
        return time.time() < _BLOCKED.get(f"{provider}:{model}", 0.0)


def _block(provider: str, model: str, seconds: float) -> None:
    with _LOCK:
        _BLOCKED[f"{provider}:{model}"] = time.time() + seconds


def _interval(provider: str) -> float:
    try:
        return max(0.0, float(os.getenv(f"AI_MIN_INTERVAL_{provider.upper()}", DEFAULT_INTERVAL[provider])))
    except ValueError:
        return DEFAULT_INTERVAL[provider]


def _wait(seconds: float, check: Callable[[], None] | None) -> None:
    end = time.monotonic() + seconds
    while True:
        if check:
            check()  # permite cancelar durante a espera
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(0.5, left))


def _throttle(provider: str, check: Callable[[], None] | None) -> None:
    with _LOCK:
        now = time.monotonic()
        slot = max(now, _NEXT_SLOT.get(provider, 0.0))
        _NEXT_SLOT[provider] = slot + _interval(provider)
    if slot > now:
        _wait(slot - now, check)


def parse_json(text: str) -> dict[str, Any] | None:
    from scene_planner import _extract_json_object

    return _extract_json_object(text)


def _request(provider: str, model: str, key: str, system: str, parts: list[dict[str, Any]], max_tokens: int):
    if provider == "gemini":
        gparts = [
            {"text": p["text"]} if "text" in p else
            {"fileData": {"fileUri": p["youtube"]}} if "youtube" in p else
            {"inlineData": {"mimeType": p.get("mime", "image/jpeg"), "data": base64.b64encode(p["image"]).decode()}}
            for p in parts
        ]
        config: dict[str, Any] = {"temperature": 0.2, "responseMimeType": "application/json", "maxOutputTokens": max_tokens}
        video = any("youtube" in p for p in parts)
        if video:
            config["mediaResolution"] = "MEDIA_RESOLUTION_LOW"  # gasta bem menos cota
        return requests.post(
            GEMINI_URL.format(model=model),
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json={
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": gparts}],
                "generationConfig": config,
            },
            timeout=(15, 240 if video else 120),
        )
    content: Any = [
        {"type": "text", "text": p["text"]} if "text" in p else
        {"type": "image_url", "image_url": {"url": f"data:{p.get('mime', 'image/jpeg')};base64,{base64.b64encode(p['image']).decode()}"}}
        for p in parts
    ]
    if all("text" in p for p in parts):
        content = "\n".join(p["text"] for p in parts)
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
        "temperature": 0.2,
        "max_tokens": max_tokens,
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "FacelessStudio/1.0"}
    if provider == "groq":
        body["response_format"] = {"type": "json_object"}
        body["reasoning_effort"] = "none" if model.startswith("qwen/") else "low"
        body["max_tokens"] = min(max_tokens, 6000)
        return requests.post(GROQ_URL, headers=headers, json=body, timeout=(15, 120))
    headers["X-OpenRouter-Title"] = "Faceless Studio - Diretor de IA"
    return requests.post(OPENROUTER_URL, headers=headers, json=body, timeout=(15, 90))


def _answer_text(provider: str, payload: dict[str, Any]) -> str:
    if provider == "gemini":
        parts = ((payload.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        return "".join(p.get("text", "") for p in parts if not p.get("thought"))
    message = (payload.get("choices") or [{}])[0].get("message") or {}
    content = message.get("content") or ""
    if isinstance(content, list):
        content = " ".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return str(content or message.get("reasoning") or "")


def _retry_delay(response: Any) -> tuple[float, bool]:
    """(segundos sugeridos, é cota diária?) a partir de uma resposta 429."""
    body = str(getattr(response, "text", "") or "")
    daily = bool(re.search(r"per ?day|PerDay|RPD|TPD|daily", body))
    header = (getattr(response, "headers", None) or {}).get("retry-after")
    match = re.search(r'retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s', body)
    try:
        delay = float(header) if header else float(match.group(1)) if match else 20.0
    except ValueError:
        delay = 20.0
    return delay, daily


def call_provider(provider: str, system: str, parts: list[dict[str, Any]], *, vision: bool,
                  max_tokens: int = 8000, check: Callable[[], None] | None = None) -> tuple[dict[str, Any], str]:
    """Chama um provedor, alternando entre os modelos dele. Devolve (json, modelo)."""
    key = key_for(provider)
    if not key:
        raise AIUnavailable(f"{provider}: sem chave")
    errors: list[str] = []
    # Vídeo tem cota própria: um limite de vídeo não pode pausar a conferência de imagens.
    video = any("youtube" in p for p in parts)
    for model in models_for(provider, vision):
        slot = f"{model}#video" if video else model
        if _blocked(provider, slot):
            errors.append(f"{model}: pausado por cota/erro recente")
            continue
        for attempt in range(2):
            _throttle(provider, check)
            try:
                response = _request(provider, model, key, system, parts, max_tokens)
            except requests.RequestException as exc:
                errors.append(f"{model}: sem conexão ({type(exc).__name__})")
                quota_tracker.record("ia", provider, "error", model)
                _block(provider, slot, 60)
                break
            status = response.status_code
            if status == 429:
                delay, daily = _retry_delay(response)
                if attempt == 0 and not daily and delay <= 65:
                    _wait(delay + 1, check)
                    continue
                _block(provider, slot, 3600 if daily else 90)
                errors.append(f"{model}: cota gratuita {'diária ' if daily else ''}atingida")
                quota_tracker.record("ia", provider, "limit", model)
                quota_tracker.note_event(f"{provider} · {model}: cota gratuita {'diária ' if daily else ''}atingida; o app passa para o próximo modelo/provedor.", "warn")
                break
            if status in (500, 502, 503, 504) and attempt == 0:
                _wait(3, check)
                continue
            if status >= 400:
                # 401/403: chave recusada; 404: modelo indisponível para esta conta.
                # Em vídeo, 400/403 costuma ser aquele vídeo (privado, restrito): não pausa o modelo.
                if not (video and status in (400, 403)):
                    _block(provider, slot, 1800 if status in (401, 402, 403, 404) else 60)
                errors.append(f"{model}: HTTP {status}")
                quota_tracker.record("ia", provider, "error", model)
                break
            try:
                data = parse_json(_answer_text(provider, response.json()))
            except ValueError:
                data = None
            if data is None:
                errors.append(f"{model}: resposta sem JSON válido")
                if attempt == 0:
                    continue
                break
            quota_tracker.record("ia", provider, "ok", model)
            return data, model
    raise AIUnavailable(f"{provider}: " + "; ".join(errors[-3:]))


def ask(system: str, parts: list[dict[str, Any]], *, vision: bool = False, max_tokens: int = 8000,
        check: Callable[[], None] | None = None) -> tuple[dict[str, Any], str, str]:
    """Percorre a cadeia de provedores. Devolve (json, provedor, modelo)."""
    images = sum(1 for p in parts if "image" in p)
    errors: list[str] = []
    failed: str | None = None
    for provider in provider_order():
        if images > MAX_IMAGES[provider]:
            continue
        try:
            data, model = call_provider(provider, system, parts, vision=vision, max_tokens=max_tokens, check=check)
            if failed:
                quota_tracker.note_event(f"{failed} não respondeu; usando {provider} ({model}).", "warn")
            return data, provider, model
        except AIUnavailable as exc:
            errors.append(str(exc))
            failed = failed or provider
    raise AIUnavailable(" | ".join(errors) or "Nenhuma chave de IA gratuita configurada (GEMINI_API_KEY, GROQ_API_KEY ou OPENROUTER_API_KEY).")


def status() -> dict[str, Any]:
    order = provider_order()
    return {"ready": bool(order), "providers": order,
            "vision_models": {p: models_for(p, True) for p in order},
            "plan_models": {p: models_for(p, False) for p in order}}
