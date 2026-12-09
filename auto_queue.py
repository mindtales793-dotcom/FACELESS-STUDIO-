"""Fila de projetos: deixa vários vídeos processando um depois do outro (por exemplo, de madrugada).

Cada item roda a busca de mídia do Diretor de IA e, se você pediu, já manda montar o vídeo. A fila
fica gravada em disco: se o app fechar ou o computador reiniciar, o item que estava rodando volta
para o começo da fila e o trabalho continua sozinho. Item que falha é tentado mais uma vez no fim da fila.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from typing import Any, Callable

from store import DATA_DIR

MAX_ATTEMPTS = 2
_LOCK = threading.RLock()
_WAKE = threading.Event()
_thread: threading.Thread | None = None
_hooks: dict[str, Callable[..., Any]] = {}
_paused = False


def _path():
    return DATA_DIR / "auto_queue.json"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _load() -> list[dict[str, Any]]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        return [i for i in data.get("items", []) if isinstance(i, dict)]
    except (OSError, ValueError, AttributeError):
        return []


def _save(items: list[dict[str, Any]]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"items": items[-200:]}, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def configure(*, analyze: Callable[[str], None], render: Callable[[str], Any], status: Callable[[str], dict[str, Any]]) -> None:
    """`analyze(pid)` busca a mídia; `render(pid)` põe na fila de montagem; `status(pid)` lê o estado do projeto."""
    _hooks.update({"analyze": analyze, "render": render, "status": status})


def add(pids: list[str], render: bool = False) -> list[dict[str, Any]]:
    """Coloca projetos na fila (ignora os que já estão esperando ou rodando)."""
    with _LOCK:
        items = _load()
        busy = {i["pid"] for i in items if i["status"] in ("pending", "running")}
        for pid in dict.fromkeys(pids):
            if pid in busy:
                continue
            items.append({"pid": pid, "render": bool(render), "status": "pending", "attempts": 0, "error": "",
                          "added": _now(), "started": "", "finished": ""})
        _save(items)
    start()
    _WAKE.set()
    return snapshot()["items"]


def snapshot() -> dict[str, Any]:
    with _LOCK:
        items = _load()
    title = _hooks.get("status")
    out = []
    for item in items:
        row = dict(item)
        try:
            row["title"] = (title(item["pid"]) or {}).get("title") if title else None
        except Exception:
            row["title"] = None
        out.append(row)
    counts = {k: sum(1 for i in items if i["status"] == k) for k in ("pending", "running", "done", "error", "cancelled")}
    return {"items": out[::-1], "counts": counts, "paused": _paused}


def cancel(pid: str) -> bool:
    with _LOCK:
        items = _load()
        changed = False
        for item in items:
            if item["pid"] == pid and item["status"] == "pending":
                item.update(status="cancelled", finished=_now())
                changed = True
        if changed:
            _save(items)
    return changed


def clear_finished() -> int:
    with _LOCK:
        items = _load()
        keep = [i for i in items if i["status"] in ("pending", "running")]
        _save(keep)
    return len(items) - len(keep)


def set_paused(value: bool) -> None:
    global _paused
    _paused = bool(value)
    _WAKE.set()


def _take_next() -> dict[str, Any] | None:
    with _LOCK:
        items = _load()
        for item in items:
            if item["status"] == "pending":
                item.update(status="running", started=_now(), attempts=int(item.get("attempts", 0)) + 1)
                _save(items)
                return dict(item)
    return None


def _finish(pid: str, status: str, error: str = "") -> None:
    with _LOCK:
        items = _load()
        for item in reversed(items):
            if item["pid"] == pid and item["status"] == "running":
                if status == "error" and int(item.get("attempts", 0)) < MAX_ATTEMPTS:
                    # nova tentativa no fim da fila: copia o item e marca o antigo como falha
                    item.update(status="error", error=error, finished=_now())
                    items.append({**item, "status": "pending", "error": f"tentativa {item['attempts']} falhou: {error}"[:300], "finished": ""})
                else:
                    item.update(status=status, error=error[:300], finished=_now())
                break
        _save(items)


def _process(item: dict[str, Any]) -> None:
    pid = item["pid"]
    try:
        _hooks["analyze"](pid)
        state = _hooks["status"](pid) or {}
        if state.get("status") in ("error", "failed"):
            return _finish(pid, "error", str(state.get("error") or "erro na busca de mídia")[:260])
        if item.get("render") and state.get("status") not in ("queued_render", "rendering", "complete"):
            gaps = [s for s in state.get("scenes", []) if not s.get("options")]
            if len(gaps) == len(state.get("scenes", [])):
                return _finish(pid, "error", "nenhuma cena encontrou mídia; nada para montar")
            _hooks["render"](pid)
        _finish(pid, "done")
    except Exception as exc:  # um projeto com problema não pode parar a fila inteira
        detail = getattr(exc, "detail", None) or str(exc)
        _finish(pid, "error", str(detail)[:260])


def _loop() -> None:
    while True:
        if _paused or "analyze" not in _hooks:
            _WAKE.wait(5)
            _WAKE.clear()
            continue
        item = _take_next()
        if item is None:
            _WAKE.wait(30)
            _WAKE.clear()
            continue
        _process(item)
        time.sleep(1)


def recover() -> int:
    """Depois de um reinício: o que estava 'rodando' volta para a fila. Devolve quantos itens voltaram."""
    with _LOCK:
        items = _load()
        n = 0
        for item in items:
            if item["status"] == "running":
                item.update(status="pending", error="retomado após reinício do app")
                n += 1
        if n:
            _save(items)
    return n


def start() -> None:
    global _thread
    with _LOCK:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_loop, name="auto-queue", daemon=True)
            _thread.start()
