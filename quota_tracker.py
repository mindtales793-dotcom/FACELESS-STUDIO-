"""Painel de cotas: quanto cada IA e cada banco de mídia foi usado hoje.

O app não consegue ler a cota restante dos provedores gratuitos (eles não informam), então
mede o que ele mesmo consumiu: chamadas bem-sucedidas, bloqueadas por limite e com erro,
além das trocas automáticas de provedor. O limite diário é opcional e informado por você
(AI_DAILY_LIMIT_GEMINI, AI_DAILY_LIMIT_GROQ, AI_DAILY_LIMIT_OPENROUTER).
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from typing import Any

from store import DATA_DIR

_LOCK = threading.Lock()
_MAX_EVENTS = 30
_cache: dict[str, Any] | None = None


def _path():
    return DATA_DIR / "quota_usage.json"


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _empty() -> dict[str, Any]:
    return {"day": _today(), "usage": {}, "events": []}


def _load() -> dict[str, Any]:
    """Lê o arquivo (uma vez por processo) e zera os contadores quando o dia muda."""
    global _cache
    if _cache is None:
        try:
            data = json.loads(_path().read_text(encoding="utf-8"))
            _cache = data if isinstance(data, dict) else _empty()
        except (OSError, ValueError):
            _cache = _empty()
        _cache.setdefault("usage", {})
        _cache.setdefault("events", [])
    if _cache.get("day") != _today():
        _cache["day"] = _today()
        _cache["usage"] = {}
    return _cache


def _save() -> None:
    try:
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(_cache, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass  # contador é informativo; nunca derruba uma busca


def reset() -> None:
    """Usado nos testes."""
    global _cache
    with _LOCK:
        _cache = _empty()


def record(kind: str, name: str, outcome: str = "ok", model: str = "") -> None:
    """kind: 'ia' ou 'banco'. outcome: ok | limit | error."""
    if outcome not in ("ok", "limit", "error"):
        outcome = "error"
    key = f"{kind}|{name}|{model}"
    with _LOCK:
        data = _load()
        row = data["usage"].setdefault(key, {"ok": 0, "limit": 0, "error": 0})
        row[outcome] = int(row.get(outcome, 0)) + 1
        _save()


def note_event(message: str, level: str = "info") -> None:
    with _LOCK:
        data = _load()
        data["events"].append({"t": datetime.now().strftime("%H:%M:%S"), "level": level, "msg": str(message)[:240]})
        del data["events"][:-_MAX_EVENTS]
        _save()


def _limit_for(provider: str) -> int | None:
    raw = (os.getenv(f"AI_DAILY_LIMIT_{provider.upper()}") or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def snapshot(blocked: dict[str, float] | None = None) -> dict[str, Any]:
    """Resumo para a tela. `blocked` = modelos pausados pela IA ("provedor:modelo" -> instante)."""
    with _LOCK:
        data = _load()
        usage = json.loads(json.dumps(data["usage"]))
        events = list(data["events"])
    providers: dict[str, dict[str, Any]] = {}
    banks: list[dict[str, Any]] = []
    for key, row in usage.items():
        kind, name, model = (key.split("|") + ["", "", ""])[:3]
        total = int(row["ok"]) + int(row["limit"]) + int(row["error"])
        if kind == "ia":
            entry = providers.setdefault(name, {"id": name, "ok": 0, "limit": 0, "error": 0, "models": []})
            for field in ("ok", "limit", "error"):
                entry[field] += int(row[field])
            entry["models"].append({"model": model, **row, "total": total})
        else:
            banks.append({"id": name, **row, "total": total})
    now = time.time()
    paused = [{"provider": k.split(":", 1)[0], "model": k.split(":", 1)[1] if ":" in k else k,
               "seconds": int(until - now)} for k, until in (blocked or {}).items() if until > now]
    for entry in providers.values():
        limit = _limit_for(entry["id"])
        entry["daily_limit"] = limit
        entry["used"] = entry["ok"]
        entry["remaining"] = max(0, limit - entry["ok"]) if limit else None
        entry["percent"] = min(100, int(100 * entry["ok"] / limit)) if limit else None
        entry["paused"] = [p for p in paused if p["provider"] == entry["id"]]
    banks.sort(key=lambda b: -b["total"])
    return {"day": _today(), "providers": sorted(providers.values(), key=lambda p: p["id"]),
            "banks": banks, "paused": paused, "events": events[::-1],
            "note": "Contagem feita pelo app. As cotas gratuitas reiniciam por conta do provedor (a do Gemini, à meia-noite do horário do Pacífico)."}
