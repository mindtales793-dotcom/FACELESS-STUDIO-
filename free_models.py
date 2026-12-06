"""Catálogo e seleção segura de modelos gratuitos do OpenRouter.

O OpenRouter não expõe uma cota restante confiável na API de modelos. Por isso o
app mostra o uso local por dia e deixa explícito quando o limite externo não foi
publicado pelo provedor, sem inventar um saldo.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from store import DATA_DIR

URL = "https://openrouter.ai/api/v1/models"
_CACHE: dict[str, Any] = {"at": 0.0, "models": []}
_LOCK = threading.Lock()
_USAGE_PATH = DATA_DIR / "openrouter_free_usage.json"


def _key() -> str:
    return os.getenv("OPENROUTER_API_KEY", "").strip()


def _is_free(item: dict[str, Any]) -> bool:
    pricing = item.get("pricing") or {}
    try:
        return float(pricing.get("prompt") or 1) == 0 and float(pricing.get("completion") or 1) == 0
    except (TypeError, ValueError):
        return False


def _normalize(item: dict[str, Any]) -> dict[str, Any]:
    arch = item.get("architecture") or {}
    inputs = arch.get("input_modalities") or ["text"]
    outputs = arch.get("output_modalities") or ["text"]
    return {
        "id": str(item.get("id") or ""),
        "name": str(item.get("name") or item.get("id") or ""),
        "free": True,
        "vision": "image" in inputs,
        "input_modalities": inputs,
        "output_modalities": outputs,
        "context_length": item.get("context_length"),
        "provider": str(item.get("canonical_slug") or "OpenRouter"),
    }


def list_free_models(force: bool = False) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc).timestamp()
    with _LOCK:
        if not force and _CACHE["models"] and now - float(_CACHE["at"]) < 300:
            return list(_CACHE["models"])
    key = _key()
    if not key:
        return []
    response = requests.get(URL, headers={"Authorization": f"Bearer {key}"}, timeout=20)
    response.raise_for_status()
    models = [_normalize(x) for x in (response.json().get("data") or []) if isinstance(x, dict) and _is_free(x)]
    models = [x for x in models if x["id"]]
    models.sort(key=lambda x: (not x["vision"], -(int(x.get("context_length") or 0)), x["name"].lower()))
    with _LOCK:
        _CACHE.update({"at": now, "models": models})
    return models


def _read_usage() -> dict[str, Any]:
    try:
        value = json.loads(_USAGE_PATH.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def record(model: str, task: str) -> None:
    if not model:
        return
    value = _read_usage()
    day = _today()
    if value.get("date") != day:
        value = {"date": day, "models": {}}
    models = value.setdefault("models", {})
    entry = models.setdefault(model, {"total": 0, "text": 0, "vision": 0})
    entry["total"] = int(entry.get("total", 0)) + 1
    entry[task if task in ("text", "vision") else "text"] = int(entry.get(task, 0)) + 1
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _USAGE_PATH.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def choose(task: str = "text", preferred: str | None = None) -> str:
    try:
        models = list_free_models()
    except Exception:  # catálogo fora do ar: o roteador gratuito escolhe o modelo
        models = []
    compatible = [m for m in models if task != "vision" or m.get("vision")]
    if preferred and any(m["id"] == preferred for m in compatible):
        return preferred
    if compatible:
        usage = _read_usage().get("models", {})
        compatible.sort(key=lambda m: (int((usage.get(m["id"]) or {}).get("total", 0)), -int(m.get("context_length") or 0)))
        return compatible[0]["id"]
    return "openrouter/free"


def public_status(force: bool = False) -> dict[str, Any]:
    try:
        models = list_free_models(force=force)
    except Exception:
        models = []
    usage = _read_usage()
    day = _today()
    if usage.get("date") != day:
        usage = {"date": day, "models": {}}
    for model in models:
        entry = usage.get("models", {}).get(model["id"], {"total": 0, "text": 0, "vision": 0})
        model.update({"used_today": int(entry.get("total", 0)), "text_today": int(entry.get("text", 0)), "vision_today": int(entry.get("vision", 0))})
    return {
        "ok": bool(_key()), "date": day, "models": models,
        "quota": {"known": False, "message": "O limite restante do provedor não é exposto pela API; o contador é local e não substitui a cota externa."},
        "recommended": {"text": choose("text"), "vision": choose("vision")},
    }
