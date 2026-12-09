"""Biblioteca do canal: tudo o que você já aprovou, pronto para reaproveitar.

Quando um vídeo termina de montar, cada mídia usada é guardada aqui com as palavras-chave da
cena (e com a licença e o autor de origem, para os créditos continuarem corretos). Nos próximos
vídeos a busca olha esta biblioteca antes dos bancos: economiza cota de IA e download e deixa o
visual do canal coerente. O mesmo módulo guarda o histórico de mídia por vídeo, usado para não
repetir os mesmos clipes em vídeos seguidos.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import threading
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

from store import DATA_DIR, ffmpeg_path, project_dir

_LOCK = threading.Lock()
MIN_SCORE = 60  # nota mínima (0-100) para uma mídia da biblioteca entrar sem passar pela IA
STOP = set("""a o os as um uma uns umas de do da dos das em no na nos nas por para com sem sobre entre que se e ou mas
the an and or of in on at to for with from by is are was were be as it its this that these those into over under""".split())


def _root() -> Path:
    root = DATA_DIR / "channel_library"
    (root / "files").mkdir(parents=True, exist_ok=True)
    (root / "thumbs").mkdir(parents=True, exist_ok=True)
    return root


def _index_path() -> Path:
    return _root() / "index.json"


def _history_path() -> Path:
    return _root() / "history.json"


def _read(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(path: Path, data: Any) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def tokens(*texts: Any) -> list[str]:
    """Palavras úteis, sem acento e sem artigos; mantém a ordem e remove repetidas."""
    out: list[str] = []
    for text in texts:
        if isinstance(text, (list, tuple)):
            text = " ".join(str(t) for t in text)
        norm = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
        for word in re.findall(r"[a-z0-9]{3,}", norm):
            if word not in STOP and word not in out:
                out.append(word)
    return out


def _stem(word: str) -> str:
    return word[:-1] if len(word) > 4 and word.endswith("s") else word


def item_id(option: dict[str, Any]) -> str:
    return hashlib.sha1(f"{option.get('provider')}|{option.get('id')}|{option.get('media_type')}".encode()).hexdigest()[:16]


def keywords_from_scene(scene: dict[str, Any], limit: int = 24) -> list[str]:
    plan = scene.get("ai_plan") or {}
    words = tokens(plan.get("consultas") or scene.get("search_queries") or scene.get("query"),
                   plan.get("descricao") or scene.get("visual_description"), plan.get("obrigatorio"))
    if len(words) < 4:  # sem plano da IA: usa a fala
        words += [w for w in tokens(scene.get("text")) if w not in words]
    return words[:limit]


# ------------------------------------------------------------------ guardar

def _thumb_for(src: Path, dest: Path, media_type: str) -> bool:
    try:
        if media_type == "image":
            shutil.copyfile(src, dest)
            return True
        subprocess.run([str(ffmpeg_path()), "-y", "-ss", "0.5", "-i", str(src), "-vf", "scale=480:-2", "-frames:v", "1", str(dest)],
                       capture_output=True, timeout=60, check=True)
        return dest.exists()
    except Exception:
        return False


def save_scene(pid: str, scene: dict[str, Any]) -> dict[str, Any] | None:
    """Guarda a mídia que a cena usou. Devolve o registro, ou None se não houver arquivo para guardar."""
    options = scene.get("options") or []
    index = scene.get("media_option", scene.get("selected", 0))
    try:
        option = options[int(index)]
    except (IndexError, TypeError, ValueError):
        return None
    rel = scene.get("media_file")
    src = project_dir(pid) / rel if rel else None
    if option.get("preview_only") or not src or not src.is_file():
        return None
    media_type = option.get("media_type") or scene.get("media_type") or "video"
    key = item_id(option)
    with _LOCK:
        root = _root()
        index_data = _read(_index_path(), {"items": {}})
        items = index_data.setdefault("items", {})
        entry = items.get(key)
        if entry is None:
            suffix = src.suffix.lower() or (".jpg" if media_type == "image" else ".mp4")
            dest = root / "files" / f"{key}{suffix}"
            if not dest.exists():
                shutil.copyfile(src, dest)
            thumb = root / "thumbs" / f"{key}.jpg"
            has_thumb = thumb.exists() or _thumb_for(dest, thumb, media_type)
            entry = items[key] = {
                "id": key, "file": f"files/{dest.name}", "thumb": f"thumbs/{thumb.name}" if has_thumb else "",
                "provider": option.get("provider"), "source_id": option.get("id"), "media_type": media_type,
                "title": str(option.get("title") or "")[:140], "author": option.get("photographer") or "",
                "license": option.get("license") or "", "source_url": option.get("source_url") or "",
                "youtube_cc": bool(option.get("youtube_cc")), "width": option.get("width"), "height": option.get("height"),
                "duration": option.get("duration"), "keywords": [], "uses": 0, "projects": [],
                "added": datetime.now().isoformat(timespec="seconds"),
            }
        entry["keywords"] = list(dict.fromkeys(entry["keywords"] + keywords_from_scene(scene)))[:40]
        if pid not in entry["projects"]:
            entry["uses"] += 1
            entry["projects"] = (entry["projects"] + [pid])[-20:]
        entry["last_used"] = datetime.now().isoformat(timespec="seconds")
        _write(_index_path(), index_data)
    return entry


def save_project(pid: str, state: dict[str, Any]) -> int:
    """Guarda a mídia de todas as cenas e registra o histórico do vídeo. Devolve quantas mídias foram guardadas."""
    saved = 0
    keys: list[str] = []
    for scene in state.get("scenes", []):
        entry = save_scene(pid, scene)
        if entry:
            saved += 1
            keys.append(f"{entry['provider']}|{entry['source_id']}")
    with _LOCK:
        history = _read(_history_path(), {"projects": []})
        history["projects"] = [p for p in history.get("projects", []) if p.get("pid") != pid]
        history["projects"].append({"pid": pid, "at": datetime.now().isoformat(timespec="seconds"), "keys": keys})
        history["projects"] = history["projects"][-40:]
        _write(_history_path(), history)
    return saved


def recent_keys(videos: int = 5, exclude_pid: str = "") -> set[tuple[str, str]]:
    """Mídias (provedor, id) usadas nos últimos vídeos montados, para não repetir de um vídeo para o outro."""
    projects = [p for p in _read(_history_path(), {"projects": []}).get("projects", []) if p.get("pid") != exclude_pid]
    out: set[tuple[str, str]] = set()
    for project in projects[-max(0, videos):]:
        for key in project.get("keys", []):
            provider, _, ident = str(key).partition("|")
            out.add((provider, ident))
    return out


# ------------------------------------------------------------------ buscar

def score(entry: dict[str, Any], wanted: list[str]) -> int:
    """0-100: quanto das palavras pedidas a mídia cobre (peso maior para as primeiras buscas)."""
    if not wanted:
        return 0
    have = {_stem(w) for w in entry.get("keywords", [])}
    total = hit = 0.0
    for i, word in enumerate(wanted):
        weight = 2.0 if i < 4 else 1.0
        total += weight
        if _stem(word) in have:
            hit += weight
    return int(round(100 * hit / total)) if total else 0


def search(queries: list[str], descricao: str = "", media_type: str | None = None, limit: int = 3,
           min_score: int = MIN_SCORE, avoid: set[tuple[str, str]] | None = None) -> list[dict[str, Any]]:
    wanted = tokens(queries[:1], descricao, queries[1:])[:14]
    found: list[dict[str, Any]] = []
    for entry in _read(_index_path(), {"items": {}}).get("items", {}).values():
        if not (_root() / entry["file"]).is_file():
            continue
        points = score(entry, wanted)
        if media_type and entry.get("media_type") != media_type:
            points -= 8
        if avoid and (str(entry.get("provider")), str(entry.get("source_id"))) in avoid:
            points -= 15
        if points >= min_score:
            found.append({**entry, "library_score": points})
    found.sort(key=lambda e: (-e["library_score"], e.get("uses", 0)))
    return found[:limit]


def to_option(pid: str, entry: dict[str, Any]) -> dict[str, Any]:
    """Copia o arquivo para a pasta do projeto e devolve uma opção de cena (com a licença original)."""
    root = _root()
    uploads = project_dir(pid) / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    source = root / entry["file"]
    name = f"lib_{entry['id']}{source.suffix}"
    if not (uploads / name).exists():
        shutil.copyfile(source, uploads / name)
    thumb_name = name
    if entry.get("thumb") and (root / entry["thumb"]).is_file():
        thumb_name = f"lib_{entry['id']}_thumb.jpg"
        if not (uploads / thumb_name).exists():
            shutil.copyfile(root / entry["thumb"], uploads / thumb_name)
    return {
        "id": str(entry.get("source_id") or entry["id"]), "provider": entry.get("provider"), "media_type": entry.get("media_type"),
        "download_url": "", "local_file": f"uploads/{name}", "thumbnail": f"/api/projects/{pid}/files/{thumb_name}",
        "source_url": entry.get("source_url") or "", "photographer": entry.get("author") or "", "license": entry.get("license") or "",
        "title": entry.get("title") or "", "width": entry.get("width"), "height": entry.get("height"),
        "duration": entry.get("duration"), "youtube_cc": bool(entry.get("youtube_cc")),
        "from_library": True, "library_id": entry["id"], "library_score": entry.get("library_score", 0),
        "media_match_score": min(95, int(entry.get("library_score", 0)) + 10), "relevance_verified": True,
        "media_match_status": "approved", "media_match_reason": "Já aprovada em vídeo anterior do canal.",
    }


# ------------------------------------------------------------------ gerenciar

def list_items(query: str = "", media_type: str = "", limit: int = 200) -> dict[str, Any]:
    items = list(_read(_index_path(), {"items": {}}).get("items", {}).values())
    if media_type in ("image", "video"):
        items = [i for i in items if i.get("media_type") == media_type]
    wanted = tokens(query)
    if wanted:
        items = [{**i, "library_score": score(i, wanted)} for i in items]
        items = [i for i in items if i["library_score"] > 0]
        items.sort(key=lambda i: -i["library_score"])
    else:
        items.sort(key=lambda i: i.get("last_used", ""), reverse=True)
    size = sum((_root() / i["file"]).stat().st_size for i in items if (_root() / i["file"]).is_file())
    return {"items": items[:limit], "total": len(items), "bytes": size}


def delete(item: str) -> bool:
    with _LOCK:
        data = _read(_index_path(), {"items": {}})
        entry = data.get("items", {}).pop(item, None)
        if not entry:
            return False
        for rel in (entry.get("file"), entry.get("thumb")):
            if rel:
                (_root() / rel).unlink(missing_ok=True)
        _write(_index_path(), data)
    return True


def update_keywords(item: str, keywords: list[str]) -> dict[str, Any] | None:
    with _LOCK:
        data = _read(_index_path(), {"items": {}})
        entry = data.get("items", {}).get(item)
        if not entry:
            return None
        entry["keywords"] = tokens(keywords)[:40]
        _write(_index_path(), data)
        return entry


def file_path(item: str, thumb: bool = False) -> Path | None:
    entry = _read(_index_path(), {"items": {}}).get("items", {}).get(item)
    if not entry:
        return None
    path = _root() / (entry.get("thumb") if thumb else entry.get("file") or "")
    return path if entry and path.is_file() and path.is_relative_to(_root()) else None
