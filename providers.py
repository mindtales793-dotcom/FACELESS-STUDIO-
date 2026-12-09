"""Bancos de mídia: catálogo, busca por cena e ordenação das opções."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any

import requests

from keys_mgr import is_active_key
from scenes import translate_to_english
from store import DATA_DIR
import quota_tracker
import storyblocks_mgr
import youtube_mgr

# Cache de busca por cena (em memória): evita consultar a mesma fonte com a
# mesma query repetidamente em cenas diferentes. TTL de 10 minutos.
_SCENE_SEARCH_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_SCENE_SEARCH_LOCK = threading.Lock()
_SCENE_SEARCH_TTL = 10 * 60  # 10 minutos

# Catálogo mostrado na interface. A chave "env" indica qual Secret ativa a fonte.
SOURCES: list[dict[str, Any]] = [
    {"id": "youtube_video", "provider": "YouTube", "kind": "video", "env": None, "blurb": "Vídeos do YouTube (confira os direitos de uso antes de publicar)", "link": "https://www.youtube.com"},
    {"id": "youtube_frame", "provider": "YouTube · quadro", "kind": "image", "env": None, "blurb": "Extrai um quadro de até dez segundos de vídeo. Desmarcado por padrão; use somente com autorização.", "link": "https://www.youtube.com"},
    {"id": "storyblocks_video", "provider": "Storyblocks", "kind": "video", "env": "STORYBLOCKS_API_KEY", "blurb": "Vídeos cinematográficos do Storyblocks", "link": "https://www.storyblocks.com"},
    {"id": "storyblocks_image", "provider": "Storyblocks", "kind": "image", "env": "STORYBLOCKS_API_KEY", "blurb": "Imagens e ilustrações do Storyblocks", "link": "https://www.storyblocks.com"},
    {"id": "pexels_video", "provider": "Pexels", "kind": "video", "env": "PEXELS_API_KEY", "blurb": "Vídeos stock em boa qualidade", "link": "https://www.pexels.com/api/"},
    {"id": "pixabay_video", "provider": "Pixabay", "kind": "video", "env": "PIXABAY_API_KEY", "blurb": "Vídeos livres, resultados em cache por 24 h", "link": "https://pixabay.com/api/docs/"},
    {"id": "coverr_video", "provider": "Coverr", "kind": "video", "env": "COVERR_API_KEY", "blurb": "Vídeos stock reais, exige crédito ao autor", "link": "https://coverr.co/developers"},
    {"id": "wikimedia_video", "provider": "Wikimedia Commons", "kind": "video", "env": None, "blurb": "Arquivos históricos e documentais, licenças variadas", "link": "https://commons.wikimedia.org/"},
    {"id": "prelinger_video", "provider": "Prelinger Archives", "kind": "video", "env": None, "blurb": "Filmes históricos do Internet Archive; só retorna itens com licença reutilizável verificada", "link": "https://archive.org/details/prelinger"},
    {"id": "pexels_image", "provider": "Pexels", "kind": "image", "env": "PEXELS_API_KEY", "blurb": "Fotos de alta resolução", "link": "https://www.pexels.com/api/"},
    {"id": "pixabay_image", "provider": "Pixabay", "kind": "image", "env": "PIXABAY_API_KEY", "blurb": "Fotos e ilustrações livres", "link": "https://pixabay.com/api/docs/"},
    {"id": "unsplash_image", "provider": "Unsplash", "kind": "image", "env": "UNSPLASH_ACCESS_KEY", "blurb": "Fotos artísticas, exige atribuição", "link": "https://unsplash.com/developers"},
    {"id": "openverse_image", "provider": "Openverse", "kind": "image", "env": None, "blurb": "Obras abertas com licença Creative Commons", "link": "https://openverse.org/"},
    {"id": "wikimedia_image", "provider": "Wikimedia Commons", "kind": "image", "env": None, "blurb": "Fotos históricas e de domínio público", "link": "https://commons.wikimedia.org/"},
    {"id": "nasa_image", "provider": "NASA", "kind": "image", "env": None, "blurb": "Fotos de espaço, ciência e tecnologia (em geral domínio público)", "link": "https://images.nasa.gov/"},
    {"id": "nasa_video", "provider": "NASA", "kind": "video", "env": None, "blurb": "Vídeos de missões, lançamentos e ciência (em geral domínio público)", "link": "https://images.nasa.gov/"},
    {"id": "loc_image", "provider": "Library of Congress", "kind": "image", "env": None, "blurb": "Fotos históricas dos EUA; só itens sem restrição de direitos", "link": "https://www.loc.gov/photos/"},
    {"id": "smithsonian_image", "provider": "Smithsonian", "kind": "image", "env": "SMITHSONIAN_API_KEY", "blurb": "Museus e acervos científicos, só imagens CC0 (chave gratuita)", "link": "https://api.data.gov/signup/"},
]
SOURCE_IDS = {s["id"] for s in SOURCES}

# Fontes sem API pública confirmada: o app abre uma pesquisa no domínio oficial
# em vez de raspar páginas ou contornar mecanismos de download.
EXTERNAL_STOCK_SOURCES: list[dict[str, str]] = [
    {"id": "videezy_external", "name": "Videezy", "kind": "video", "site": "videezy.com", "search_prefix": "https://www.google.com/search?q=site%3Avideezy.com%2Ffree-video%20", "link": "https://www.videezy.com/", "license": "Arquivos gratuitos exigem atribuição; verificar a licença de cada item."},
    {"id": "vecteezy_external", "name": "Vecteezy", "kind": "mixed", "site": "vecteezy.com", "search_prefix": "https://www.google.com/search?q=site%3Avecteezy.com%20", "link": "https://www.vecteezy.com/", "license": "API oficial disponível; plano gratuito informado de até 500 downloads/mês. Licença gratuita exige atribuição."},
    {"id": "dareful_external", "name": "Dareful", "kind": "video", "site": "dareful.com", "search_prefix": "https://www.google.com/search?q=site%3Adareful.com%20", "link": "https://dareful.com/", "license": "CC BY 4.0; atribuição obrigatória."},
    {"id": "lifeofvids_external", "name": "Life of Vids", "kind": "video", "site": "lifeofvids.com", "search_prefix": "https://www.google.com/search?q=site%3Alifeofvids.com%20", "link": "https://www.lifeofvids.com/", "license": "Verificar as condições de cada coleção e arquivo."},
    {"id": "stocksnap_external", "name": "StockSnap", "kind": "image", "site": "stocksnap.io", "search_prefix": "https://www.google.com/search?q=site%3Astocksnap.io%20", "link": "https://stocksnap.io/", "license": "CC0 conforme os termos do site; não possui API pública atualmente."},
    {"id": "isorepublic_external", "name": "ISO Republic", "kind": "mixed", "site": "isorepublic.com", "search_prefix": "https://www.google.com/search?q=site%3Aisorepublic.com%20", "link": "https://isorepublic.com/", "license": "Verificar a licença e as restrições de cada arquivo."},
    {"id": "kaboompics_external", "name": "Kaboompics", "kind": "image", "site": "kaboompics.com", "search_prefix": "https://www.google.com/search?q=site%3Akaboompics.com%20", "link": "https://kaboompics.com/", "license": "Uso comercial permitido na Standard License; arquivos Editorial Use Only são não comerciais."},
    {"id": "burst_external", "name": "Burst by Shopify", "kind": "image", "site": "shopify.com/stock-photos", "search_prefix": "https://www.google.com/search?q=site%3Ashopify.com%2Fstock-photos%20", "link": "https://www.shopify.com/stock-photos", "license": "Licença varia entre CC0 e Licensed Photo; não redistribuir como arquivo stock isolado."},
]

def public_external_sources() -> list[dict[str, str]]:
    return [dict(source) for source in EXTERNAL_STOCK_SOURCES]


# Acervos de nicho: aparecem na lista de fontes, mas só entram se o usuário marcar (evita gastar consultas à toa).
OPT_IN_SOURCES = frozenset({"nasa_image", "nasa_video", "loc_image", "smithsonian_image"})

def public_sources() -> list[dict[str, Any]]:
    out = []
    for s in SOURCES:
        ready = True if not s["env"] else is_active_key(os.getenv(s["env"], ""))
        if s["provider"] == "Storyblocks":
            ready = ready and is_active_key(os.getenv("STORYBLOCKS_API_SECRET", ""))
        out.append({**s, "ready": ready, "needs_key": bool(s["env"])})
    return out


def provider_key(env_name: str, provider_name: str) -> str:
    key = os.getenv(env_name, "").strip()
    if not is_active_key(key):
        raise RuntimeError(f"{provider_name}: configure {env_name} na tela de Chaves para ativar esta fonte.")
    return key


def orientation_for(ratio: str) -> str:
    return {"9:16": "portrait", "1:1": "square"}.get(ratio, "landscape")


def _asset_option(*, provider: str, media_type: str, asset_id: Any, download_url: str, thumbnail: str,
                  source_url: str, creator: str = "", license_name: str = "", width: int | None = None,
                  height: int | None = None, duration: float | None = None,
                  download_location: str | None = None, **extra: Any) -> dict[str, Any]:
    option = {
        "id": str(asset_id), "provider": provider, "media_type": media_type,
        "download_url": download_url, "thumbnail": thumbnail or download_url,
        "source_url": source_url, "photographer": creator or provider,
        "license": license_name, "width": width, "height": height,
        "duration": duration, "download_location": download_location,
    }
    for key in ("title", "tags", "description", "downloads", "likes", "views", "relevance", "preview_only", "requires_permission", "frame_from_video", "preview_frames"):
        if extra.get(key) not in (None, "", []):
            option[key] = extra[key]
    return option


# ------------------------------------------------------------------ cache e ranking

_CACHE_DIR = DATA_DIR / "provider_cache"
_CACHE_TTL = 24 * 60 * 60


def _cache_read(key: str) -> Any | None:
    path = _CACHE_DIR / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}.json"
    try:
        if path.exists() and (datetime.now().timestamp() - path.stat().st_mtime) < _CACHE_TTL:
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return None


def _cache_write(key: str, value: Any) -> None:
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = _CACHE_DIR / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}.json"
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _cached(key: str, loader):
    cached = _cache_read(key)
    if cached is not None:
        return cached
    value = loader()
    if value:
        _cache_write(key, value)
    return value


def _words(value: Any) -> set[str]:
    text = " ".join(str(x) for x in (value if isinstance(value, (list, tuple)) else [value]))
    return {w for w in re.findall(r"[a-z0-9À-ÿ]+", text.lower()) if len(w) > 1}


def _decorate(options: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Calcula relevância textual e uma nota final para ordenar as opções."""
    q = _words(query)
    for option in options:
        blob = " ".join(str(option.get(k, "")) for k in ("title", "tags", "description", "photographer"))
        tokens = _words(blob)
        overlap = len(q & tokens) / max(1, len(q))
        if not isinstance(option.get("relevance"), (int, float)):
            option["relevance"] = round(overlap, 3)
        w, h = int(option.get("width") or 0), int(option.get("height") or 0)
        short = min(w, h) if w and h else 0
        quality = 0.0
        if short >= 2160:
            quality = 3.0
        elif short >= 1080:
            quality = 2.4
        elif short >= 720:
            quality = 1.6
        elif short >= 480:
            quality = 0.8
        popularity = option.get("downloads") or option.get("likes") or option.get("views") or 0
        try:
            popularity = math.log10(float(popularity) + 1) * 0.4
        except (TypeError, ValueError):
            popularity = 0.0
        option["rank"] = round(float(option.get("relevance") or 0) * 5 + quality + min(2.0, popularity), 3)
    return options


def pexels_search(query: str, api_key: str, media_type: str, per: int, orientation: str) -> list[dict[str, Any]]:
    cache_key = f"pexels|{media_type}|{per}|{orientation}|{query.lower().strip()}"
    cached = _cache_read(cache_key)
    if cached is not None:
        return cached
    headers = {"Authorization": api_key}
    params = {"query": query, "per_page": per, "orientation": orientation}
    if media_type == "video":
        response = requests.get("https://api.pexels.com/videos/search", headers=headers, params=params, timeout=35)
        response.raise_for_status()
        options = []
        for video in response.json().get("videos", []):
            files = [f for f in video.get("video_files", []) if f.get("link") and f.get("file_type") == "video/mp4"]
            if not files:
                continue
            # prefere ~720p: não baixa originais 4K
            files.sort(key=lambda f: (abs(max(f.get("width") or 0, f.get("height") or 0) - 1280), max(f.get("width") or 0, f.get("height") or 0) > 1920))
            chosen = files[0]
            # Quadros do começo, meio e fim: a IA confere o vídeo, não só a capa.
            frames = [f.get("picture") for f in video.get("video_pictures", []) if f.get("picture")]
            if len(frames) >= 3:
                frames = [frames[0], frames[len(frames) // 2], frames[-1]]
            options.append(_asset_option(
                provider="Pexels", media_type="video", asset_id=video.get("id", ""),
                download_url=chosen["link"], thumbnail=video.get("image", ""),
                source_url=video.get("url", ""), creator=video.get("user", {}).get("name", "Pexels creator"),
                license_name="Pexels License", width=chosen.get("width"), height=chosen.get("height"),
                duration=video.get("duration"), tags=video.get("tags"), description=video.get("url", ""),
                preview_frames=frames,
            ))
        _cache_write(cache_key, options)
        return options
    response = requests.get("https://api.pexels.com/v1/search", headers=headers, params=params, timeout=35)
    response.raise_for_status()
    options = []
    for photo in response.json().get("photos", []):
        src = photo.get("src", {})
        download = src.get("large2x") or src.get("large") or src.get("original")
        if not download:
            continue
        options.append(_asset_option(
            provider="Pexels", media_type="image", asset_id=photo.get("id", ""),
            download_url=download, thumbnail=src.get("medium") or src.get("small") or download,
            source_url=photo.get("url", ""), creator=photo.get("photographer", "Pexels creator"),
            license_name="Pexels License", width=photo.get("width"), height=photo.get("height"),
            title=(photo.get("alt") or "")[:140], description=photo.get("alt") or "",
        ))
    _cache_write(cache_key, options)
    return options


def pixabay_search(query: str, api_key: str, media_type: str, per: int, orientation: str) -> list[dict[str, Any]]:
    # A Pixabay pede cache de 24 h nas respostas.
    cache_dir = DATA_DIR / "provider_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_key = hashlib.sha256(f"pixabay|{media_type}|{per}|{orientation}|{query.lower().strip()}".encode("utf-8")).hexdigest()
    cache_file = cache_dir / f"{cache_key}.json"
    if cache_file.exists() and (datetime.now().timestamp() - cache_file.stat().st_mtime) < 24 * 60 * 60:
        try:
            return json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    endpoint = "https://pixabay.com/api/videos/" if media_type == "video" else "https://pixabay.com/api/"
    params: dict[str, Any] = {"key": api_key, "q": query, "per_page": max(3, per), "safesearch": "true"}
    if media_type == "image" and orientation in ("landscape", "portrait"):
        params["orientation"] = "horizontal" if orientation == "landscape" else "vertical"
    response = requests.get(endpoint, params=params, timeout=35)
    response.raise_for_status()
    payload = response.json()
    options = []
    if media_type == "video":
        for video in payload.get("hits", [])[:per]:
            variants = video.get("videos", {})
            candidates = [variants.get(k) for k in ("medium", "small", "large", "tiny") if variants.get(k, {}).get("url")]
            if not candidates:
                continue
            candidates.sort(key=lambda f: abs((f.get("width") or 720) - 1280))
            selected = candidates[0]
            options.append(_asset_option(
                provider="Pixabay", media_type="video", asset_id=video.get("id", ""),
                download_url=selected["url"], thumbnail=selected.get("thumbnail") or video.get("userImageURL", ""),
                source_url=video.get("pageURL", ""), creator=video.get("user", "Pixabay creator"),
                license_name="Pixabay Content License", width=selected.get("width"), height=selected.get("height"),
                duration=video.get("duration"), tags=video.get("tags"), likes=video.get("likes"),
                downloads=video.get("downloads"), views=video.get("views"),
                title=(video.get("tags") or "")[:140],
            ))
    else:
        for photo in payload.get("hits", [])[:per]:
            download = photo.get("largeImageURL") or photo.get("webformatURL")
            if not download:
                continue
            options.append(_asset_option(
                provider="Pixabay", media_type="image", asset_id=photo.get("id", ""),
                download_url=download, thumbnail=photo.get("previewURL") or photo.get("webformatURL"),
                source_url=photo.get("pageURL", ""), creator=photo.get("user", "Pixabay creator"),
                license_name="Pixabay Content License", width=photo.get("imageWidth"), height=photo.get("imageHeight"),
                tags=photo.get("tags"), likes=photo.get("likes"), downloads=photo.get("downloads"),
                views=photo.get("views"), title=(photo.get("tags") or "")[:140],
            ))
    cache_file.write_text(json.dumps(options, ensure_ascii=False), encoding="utf-8")
    return options


def coverr_search(query: str, api_key: str, per: int) -> list[dict[str, Any]]:
    """API oficial da Coverr, só stock real (sem conteúdo gerado por IA)."""
    cache_key = f"coverr|{per}|{query.lower().strip()}"
    cached = _cache_read(cache_key)
    if cached is not None:
        return cached
    response = requests.get(
        "https://api.coverr.co/videos", headers={"x-api-key": api_key},
        params={"query": query, "page_size": per, "urls": "true", "filter": "is_ai_generated:false"}, timeout=35,
    )
    response.raise_for_status()
    options: list[dict[str, Any]] = []
    for video in response.json().get("hits", []):
        urls = video.get("urls") or {}
        download = urls.get("mp4_download") or urls.get("mp4")
        if not download:
            continue
        if video.get("is_sponsored") or video.get("sponsored") or video.get("partner_content") or video.get("is_premium"):
            continue
        author = video.get("creator") or video.get("author") or video.get("user") or "Coverr"
        if isinstance(author, dict):
            author = author.get("name") or author.get("title") or "Coverr"
        options.append(_asset_option(
            provider="Coverr", media_type="video", asset_id=video.get("id", ""),
            download_url=download, thumbnail=video.get("thumbnail") or video.get("poster", ""),
            source_url="https://coverr.co/", creator=str(author),
            license_name="Coverr Stock License · atribuição obrigatória na conta Demo",
            width=video.get("max_width"), height=video.get("max_height"), duration=video.get("duration"),
            title=(video.get("title") or video.get("description") or "")[:140], tags=video.get("tags"),
            description=video.get("description") or "",
        ))
    _cache_write(cache_key, options)
    return options


def unsplash_search(query: str, api_key: str, per: int, orientation: str) -> list[dict[str, Any]]:
    cache_key = f"unsplash|{per}|{orientation}|{query.lower().strip()}"
    cached = _cache_read(cache_key)
    if cached is not None:
        return cached
    response = requests.get(
        "https://api.unsplash.com/search/photos", headers={"Authorization": f"Client-ID {api_key}"},
        params={"query": query, "per_page": per, "orientation": "squarish" if orientation == "square" else orientation, "content_filter": "high"},
        timeout=35,
    )
    response.raise_for_status()
    options = []
    for photo in response.json().get("results", []):
        urls = photo.get("urls", {})
        links = photo.get("links", {})
        download = urls.get("regular") or urls.get("full")
        if not download:
            continue
        tags = photo.get("tags") or []
        options.append(_asset_option(
            provider="Unsplash", media_type="image", asset_id=photo.get("id", ""),
            download_url=download, thumbnail=urls.get("small") or urls.get("thumb") or download,
            source_url=links.get("html", ""), creator=photo.get("user", {}).get("name", "Unsplash creator"),
            license_name="Unsplash License", width=photo.get("width"), height=photo.get("height"),
            download_location=links.get("download_location"),
            title=(photo.get("alt_description") or photo.get("description") or "")[:140],
            description=(photo.get("description") or photo.get("alt_description") or ""),
            tags=[t.get("title") for t in tags if isinstance(t, dict) and t.get("title")],
            likes=photo.get("likes"), downloads=photo.get("downloads"),
        ))
    _cache_write(cache_key, options)
    return options


def openverse_search(query: str, per: int, orientation: str = "landscape") -> list[dict[str, Any]]:
    cache_key = f"openverse|{per}|{orientation}|{query.lower().strip()}"
    cached = _cache_read(cache_key)
    if cached is not None:
        return cached
    params: dict[str, Any] = {"q": query, "page_size": per, "mature": "false", "license_type": "commercial"}
    aspect = {"portrait": "tall", "square": "square", "landscape": "wide"}.get(orientation)
    if aspect:
        params["aspect_ratio"] = aspect
    response = requests.get(
        "https://api.openverse.org/v1/images/", params=params,
        headers={"User-Agent": "FacelessCloudStudio/0.5 (media search tool)"}, timeout=35,
    )
    response.raise_for_status()
    options = []
    for item in response.json().get("results", []):
        download = item.get("url")
        if not download:
            continue
        tags = item.get("tags") or []
        options.append(_asset_option(
            provider="Openverse", media_type="image", asset_id=item.get("id", ""),
            download_url=download, thumbnail=item.get("thumbnail") or download,
            source_url=item.get("foreign_landing_url") or item.get("detail_url", ""),
            creator=item.get("creator") or "Autor não informado",
            license_name=f"{item.get('license', 'Licença não informada')} {item.get('license_version', '')}".strip(),
            width=item.get("width"), height=item.get("height"),
            title=(item.get("title") or "")[:140],
            tags=[t.get("name") for t in tags if isinstance(t, dict) and t.get("name")],
        ))
    _cache_write(cache_key, options)
    return options


# ------------------------------------------------------------------ acervos públicos: NASA, Library of Congress, Smithsonian

_HTTP_HEADERS = {"User-Agent": "FacelessCloudStudio/1.0 (media search tool)"}


def _nasa_pick(urls: list[str], media_type: str) -> str:
    """Escolhe o arquivo de tamanho útil na lista de arquivos de um item da NASA."""
    if media_type == "video":
        order = ("~large.mp4", "~medium.mp4", "~mobile.mp4", "~small.mp4", "~orig.mp4")
    else:
        order = ("~large.jpg", "~medium.jpg", "~orig.jpg", "~small.jpg")
    lowered = {u.lower(): u for u in urls}
    for suffix in order:
        for low, original in lowered.items():
            if low.endswith(suffix):
                return original
    return ""


def nasa_search(query: str, media_type: str, per: int) -> list[dict[str, Any]]:
    """Biblioteca de imagens e vídeos da NASA (sem chave). Em geral é domínio público."""
    cache_key = f"nasa|{media_type}|{per}|{query.lower().strip()}"
    cached = _cache_read(cache_key)
    if cached is not None:
        return cached
    response = requests.get("https://images-api.nasa.gov/search", params={"q": query, "media_type": media_type, "page_size": max(per * 2, 4)},
                            headers=_HTTP_HEADERS, timeout=30)
    response.raise_for_status()
    options: list[dict[str, Any]] = []
    for item in (response.json().get("collection", {}) or {}).get("items", []):
        if len(options) >= per:
            break
        data = (item.get("data") or [{}])[0]
        nasa_id = data.get("nasa_id")
        manifest = item.get("href")
        if not nasa_id or not manifest:
            continue
        try:
            files = requests.get(manifest, headers=_HTTP_HEADERS, timeout=20).json()
        except Exception:
            continue
        download = _nasa_pick([str(u).replace("http://", "https://") for u in files if isinstance(u, str)], media_type)
        if not download:
            continue
        thumb = next((l.get("href") for l in item.get("links", []) if l.get("render") == "image"), "") or download
        options.append(_asset_option(
            provider="NASA", media_type=media_type, asset_id=nasa_id, download_url=download,
            thumbnail=str(thumb).replace("http://", "https://"), source_url=f"https://images.nasa.gov/details/{nasa_id}",
            creator=data.get("secondary_creator") or data.get("center") or "NASA",
            license_name="Domínio público (NASA) · confira restrições se houver pessoas reconhecíveis",
            title=str(data.get("title") or "")[:140], description=str(data.get("description") or "")[:240],
            tags=[str(k) for k in (data.get("keywords") or [])][:12],
        ))
    _cache_write(cache_key, options)
    return options


_LOC_FREE = ("no known restrictions", "no known copyright", "public domain", "no restrictions", "sem restrições")


def loc_search(query: str, per: int) -> list[dict[str, Any]]:
    """Fotos históricas da Library of Congress. Só entram itens cuja ficha diz que não há restrição de uso."""
    cache_key = f"loc|{per}|{query.lower().strip()}"
    cached = _cache_read(cache_key)
    if cached is not None:
        return cached
    response = requests.get("https://www.loc.gov/photos/", params={"q": query, "fo": "json", "c": max(per * 3, 6)},
                            headers=_HTTP_HEADERS, timeout=35)
    response.raise_for_status()
    options: list[dict[str, Any]] = []
    for item in response.json().get("results", []):
        if len(options) >= per:
            break
        rights = _loc_rights(item)
        if not any(marker in rights.lower() for marker in _LOC_FREE):
            continue
        images = [u for u in (item.get("image_url") or []) if isinstance(u, str)]
        if not images:
            continue
        download = images[-1].split("#")[0].replace("http://", "https://")
        thumb = images[0].split("#")[0].replace("http://", "https://")
        contributors = item.get("contributor") or item.get("contributor_names") or []
        creator = ", ".join(contributors[:2]) if isinstance(contributors, list) and contributors else "Library of Congress"
        options.append(_asset_option(
            provider="Library of Congress", media_type="image", asset_id=str(item.get("id") or item.get("url", ""))[-80:],
            download_url=download, thumbnail=thumb, source_url=str(item.get("url") or item.get("id") or ""),
            creator=creator[:140], license_name="Sem restrições conhecidas de direitos autorais (Library of Congress)",
            title=str(item.get("title") or "")[:140], description=_flat(item.get("description"))[:240],
            tags=[str(x) for x in (item.get("subject") or [])][:12],
        ))
    _cache_write(cache_key, options)
    return options


def _flat(value: Any) -> str:
    if isinstance(value, list):
        return " ".join(str(x) for x in value if x)
    return str(value or "")


def _loc_rights(item: dict[str, Any]) -> str:
    """Texto de direitos da ficha, que pode estar no item ou dentro de item["item"]."""
    bits: list[str] = []
    for holder in (item, item.get("item") or {}):
        for field in ("rights", "rights_advisory", "rights_information"):
            bits.append(_flat(holder.get(field)))
    return " ".join(b for b in bits if b)


def smithsonian_search(query: str, api_key: str, per: int) -> list[dict[str, Any]]:
    """Smithsonian Open Access: só imagens CC0 (chave gratuita do api.data.gov)."""
    cache_key = f"smithsonian|{per}|{query.lower().strip()}"
    cached = _cache_read(cache_key)
    if cached is not None:
        return cached
    response = requests.get("https://api.si.edu/openaccess/api/v1.0/search",
                            params={"q": f'{query} AND online_media_type:"Images"', "api_key": api_key, "rows": max(per * 3, 6)},
                            headers=_HTTP_HEADERS, timeout=35)
    response.raise_for_status()
    options: list[dict[str, Any]] = []
    for row in (response.json().get("response", {}) or {}).get("rows", []):
        if len(options) >= per:
            break
        content = row.get("content", {}) or {}
        descriptive = content.get("descriptiveNonRepeating", {}) or {}
        media = next((m for m in (descriptive.get("online_media", {}) or {}).get("media", [])
                      if str((m.get("usage") or {}).get("access", "")).upper() == "CC0" and str(m.get("type", "")).lower().startswith("image")), None)
        if not media or not media.get("content"):
            continue
        freetext = content.get("freetext", {}) or {}
        creators = [str(x.get("content", "")) for x in freetext.get("name", []) if x.get("content")]
        options.append(_asset_option(
            provider="Smithsonian", media_type="image", asset_id=str(row.get("id") or descriptive.get("record_ID") or ""),
            download_url=str(media["content"]).replace("http://", "https://"), thumbnail=str(media.get("thumbnail") or media["content"]).replace("http://", "https://"),
            source_url=str(descriptive.get("record_link") or descriptive.get("guid") or ""),
            creator=(creators[0] if creators else descriptive.get("data_source") or "Smithsonian")[:140],
            license_name="CC0 (Smithsonian Open Access)", title=str((descriptive.get("title") or {}).get("content") or row.get("title") or "")[:140],
        ))
    _cache_write(cache_key, options)
    return options


def prelinger_search(query: str, per: int) -> list[dict[str, Any]]:
    """Busca filmes do Prelinger no Internet Archive e só aceita licenças reutilizáveis verificáveis."""
    cache_key = f"prelinger|{per}|{query.lower().strip()}"
    cached = _cache_read(cache_key)
    if cached is not None:
        return cached
    search_q = f'collection:prelinger AND mediatype:movies AND ({query})'
    response = requests.get(
        "https://archive.org/advancedsearch.php",
        params={"q": search_q, "fl[]": ["identifier", "title"], "rows": per, "page": 1, "output": "json"},
        headers={"User-Agent": "FacelessStudio/1.0 (media search; contact via project repository)"},
        timeout=20,
    )
    response.raise_for_status()
    docs = response.json().get("response", {}).get("docs", [])
    allowed_markers = ("creativecommons.org/licenses/by/", "creativecommons.org/licenses/by-sa/",
                       "creativecommons.org/publicdomain/zero/", "creativecommons.org/publicdomain/mark/")
    from urllib.parse import quote

    def build_option(doc: dict[str, Any]) -> dict[str, Any] | None:
        identifier = str(doc.get("identifier") or "").strip()
        if not identifier:
            return None
        try:
            meta_response = requests.get(
                f"https://archive.org/metadata/{identifier}",
                headers={"User-Agent": "FacelessStudio/1.0 (media search)"},
                timeout=10,
            )
            meta_response.raise_for_status()
            metadata_payload = meta_response.json()
        except Exception:
            return None
        metadata = metadata_payload.get("metadata") or {}
        license_url = str(metadata.get("licenseurl") or "").strip()
        rights = str(metadata.get("rights") or "").strip()
        license_lower = license_url.lower()
        rights_lower = rights.lower()
        # Sem licença explícita não entra na busca automática. NC e ND são excluídas
        # porque o app pode cortar, redimensionar e combinar o clipe em obras monetizadas.
        if "by-nc" in license_lower or "by-nd" in license_lower:
            return None
        if not (any(marker in license_lower for marker in allowed_markers)
                or "public domain" in rights_lower or "domínio público" in rights_lower):
            return None
        files = metadata_payload.get("files") or []
        candidates = [
            f for f in files
            if str(f.get("name") or "").lower().endswith(".mp4")
            and "thumb" not in str(f.get("name") or "").lower()
            and f.get("name")
        ]
        if not candidates:
            return None
        # Prioriza arquivos com dimensões conhecidas e evita escolher um arquivo excessivamente grande.
        candidates.sort(key=lambda f: (
            0 if int(f.get("height") or 0) in range(480, 1441) else 1,
            abs(int(f.get("height") or 720) - 720),
            int(f.get("size") or 0) if str(f.get("size") or "").isdigit() else 0,
        ))
        chosen = candidates[0]
        filename = str(chosen["name"])
        download_url = f"https://archive.org/download/{identifier}/{quote(filename)}"
        return _asset_option(
            provider="Prelinger Archives", media_type="video", asset_id=identifier,
            download_url=download_url, thumbnail=f"https://archive.org/services/img/{identifier}",
            source_url=f"https://archive.org/details/{identifier}",
            creator=str(metadata.get("creator") or "Prelinger Archives"),
            license_name=license_url or rights or "Public domain",
            width=int(chosen.get("width") or 0) or None,
            height=int(chosen.get("height") or 0) or None,
            duration=float(metadata.get("length")) if str(metadata.get("length") or "").replace(".", "", 1).isdigit() else None,
            title=str(metadata.get("title") or doc.get("title") or identifier)[:140],
            description=str(metadata.get("description") or "")[:240],
        )

    docs = docs[:per]
    if docs:
        # Consulta os metadados em paralelo: antes cada item esperava o anterior
        # e uma busca sem resultados levava mais de dez segundos.
        with ThreadPoolExecutor(max_workers=min(6, len(docs))) as pool:
            built = list(pool.map(build_option, docs))
        options = [item for item in built if item]
    else:
        options = []
    _cache_write(cache_key, options)
    return options


_WIKIMEDIA_THROTTLED: set[str] = set()  # project ids where wikimedia was rate-limited


def wikimedia_search(query: str, media_type: str, per: int, project_id: str = "") -> list[dict[str, Any]]:
    if project_id and project_id in _WIKIMEDIA_THROTTLED:
        return []
    cache_key = f"wikimedia|{media_type}|{per}|{query.lower().strip()}"
    cached = _cache_read(cache_key)
    if cached is not None:
        return cached
    file_filter = "video" if media_type == "video" else "bitmap"
    try:
        response = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query", "generator": "search", "gsrsearch": f"filetype:{file_filter} {query}",
                "gsrnamespace": 6, "gsrlimit": per, "prop": "imageinfo", "iiprop": "url|extmetadata|mime|size",
                "iiurlwidth": 1200, "format": "json",
            },
            headers={"User-Agent": "FacelessCloudStudio/0.4 (media search tool)"}, timeout=35,
        )
        if response.status_code == 429:
            if project_id:
                _WIKIMEDIA_THROTTLED.add(project_id)
            return []
        response.raise_for_status()
    except Exception:
        return []
    pages = response.json().get("query", {}).get("pages", {})
    options = []
    for page in pages.values():
        info = (page.get("imageinfo") or [{}])[0]
        ext = info.get("extmetadata", {})
        mime = str(info.get("mime", "")).lower()
        if media_type == "video" and not mime.startswith("video/"):
            continue
        if media_type == "image" and not mime.startswith("image/"):
            continue
        download = info.get("url") if media_type == "video" else (info.get("thumburl") or info.get("url"))
        if not download:
            continue
        creator = re.sub(r"<[^>]+>", "", ext.get("Artist", {}).get("value", "Autor não informado"))
        license_name = ext.get("LicenseShortName", {}).get("value", "Licença a verificar")
        description = re.sub(r"<[^>]+>", "", ext.get("ImageDescription", {}).get("value", ""))
        options.append(_asset_option(
            provider="Wikimedia Commons", media_type=media_type, asset_id=page.get("pageid", ""),
            download_url=download, thumbnail=info.get("thumburl") or info.get("descriptionurl", "") or download,
            source_url=info.get("descriptionurl", ""), creator=creator[:140], license_name=license_name,
            width=info.get("width"), height=info.get("height"),
            title=re.sub(r"^File:", "", str(page.get("title", "")))[:140], description=description[:240],
        ))
    if options:
        _cache_write(cache_key, options)
    return options


def _youtube_frame_options(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Vídeos do YouTube como fonte de quadros reais.

    A capa do vídeo serve apenas para o usuário identificar o clipe: ela não
    comprova o conteúdo e não é devolvida como imagem. O quadro usado como
    imagem é extraído do próprio trecho filmado, sob demanda, pelo endpoint
    ``POST /api/media/youtube/frame`` (OpenRouter localiza o momento e o
    FFmpeg retira o quadro real do vídeo autorizado).
    """
    out: list[dict[str, Any]] = []
    for item in items:
        watch_url = str(item.get("source_url") or item.get("download_url") or "").strip()
        if not watch_url:
            continue
        thumb = str(item.get("thumbnail") or "").strip()
        out.append({
            **item,
            "id": f"{item.get('id', 'yt')}_frame_source",
            "provider": "YouTube · quadro real",
            "media_type": "image",
            "download_url": watch_url,
            "source_url": watch_url,
            "video_url": watch_url,
            "thumbnail": thumb,
            "thumbnail_fallback": "",
            "license": "Quadro extraído do vídeo · reutilize somente com autorização",
            "preview_only": True,
            "requires_permission": True,
            "frame_from_video": True,
            "frame_source": True,
            "needs_frame_extraction": True,
            "title": str(item.get("title") or "Vídeo do YouTube")[:120],
        })
    return out


# ------------------------------------------------------------------ IA de busca
def generate_ai_search_variations(query: str, context: str = "", count: int = 4) -> list[str]:
    """Usa OpenRouter para gerar variações de busca mais descritivas.

    Transforma uma consulta genérica (ex: "cidade") em variações específicas
    (ex: "rua movimentada cidade noite chuva neons", "arquitetura moderna vidro
    refletindo sol", etc.), melhorando drasticamente a relevância dos resultados
    nos bancos de stock.
    """
    key = (os.getenv("OPENROUTER_API_KEY") or "").strip()
    if not key:
        return []

    prompt = (
        "Você é um especialista em pesquisa de imagens e vídeos stock. "
        "Gere " + str(count) + " variações curtas em inglês (máximo 4 palavras cada) "
        "que ajudem a encontrar imagens/vídeos mais relevantes e específicos.\n\n"
        "Consulta original: \"" + str(query or "") + "\"\n"
        "Contexto da cena: \"" + str(context or "") + "\"\n\n"
        "Regras:\n"
        "- Cada variação: 2-4 palavras em inglês\n"
        "- Foque em elementos visuais concretos (cenário, ação, iluminação, estilo)\n"
        "- Não repita a mesma consulta\n"
        "- Responda APENAS com uma lista JSON de strings\n"
        "Exemplo: [\"cinematic city street night\", \"urban traffic blurred motion\"]\n"
    )
    try:
        response = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            json={
                # Sempre o roteador gratuito: esta chamada acontece uma vez por cena.
                "model": "openrouter/free",
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.4,
                "max_tokens": 200,
            },
            timeout=30,
        )
        if not response.ok:
            return []
        payload = response.json()
        content = str(payload.get("choices", [{}])[0].get("message", {}).get("content", "")).strip()
        match = re.search(r"\[.*\]", content, re.DOTALL)
        if match:
            variations = json.loads(match.group(0))
            return [str(v).strip() for v in variations if str(v).strip()][:count]
    except Exception:
        pass
    return []


# Mapa usado pela busca manual da Biblioteca de Mídia. Cada fonte chama a mesma
# função usada pela busca automática das cenas, preservando cache e licenças.
# YouTube usa a consulta original (conteúdo em português costuma ser melhor lá);
# os bancos internacionais usam a tradução em inglês, quando houver.
def _library_source_call(source: str, query: str, stock_query: str, per: int, orientation: str,
                         media_type: str, project_id: str) -> tuple[list[dict[str, Any]], str | None]:
    if source in ("youtube_video", "youtube_frame"):
        found = youtube_mgr.youtube_search(
            query, per=per, orientation=orientation, add_broll_terms=False,
        )
        if source == "youtube_frame" or media_type == "image":
            # Somente vídeos candidatos: o quadro real é extraído sob demanda.
            return _youtube_frame_options(found), None
        return found, None
    if source == "storyblocks_video":
        return storyblocks_mgr.storyblocks_search(
            stock_query, provider_key("STORYBLOCKS_API_KEY", "Storyblocks"), "video", per, orientation,
            project_id=project_id,
        ), None
    if source == "storyblocks_image":
        return storyblocks_mgr.storyblocks_search(
            stock_query, provider_key("STORYBLOCKS_API_KEY", "Storyblocks"), "image", per, orientation,
            project_id=project_id,
        ), None
    if source == "pexels_video":
        return pexels_search(stock_query, provider_key("PEXELS_API_KEY", "Pexels"), "video", per, orientation), None
    if source == "pexels_image":
        return pexels_search(stock_query, provider_key("PEXELS_API_KEY", "Pexels"), "image", per, orientation), None
    if source == "coverr_video":
        return coverr_search(stock_query, provider_key("COVERR_API_KEY", "Coverr"), per), None
    if source == "pixabay_video":
        return pixabay_search(stock_query, provider_key("PIXABAY_API_KEY", "Pixabay"), "video", per, orientation), None
    if source == "pixabay_image":
        return pixabay_search(stock_query, provider_key("PIXABAY_API_KEY", "Pixabay"), "image", per, orientation), None
    if source == "unsplash_image":
        return unsplash_search(stock_query, provider_key("UNSPLASH_ACCESS_KEY", "Unsplash"), per, orientation), None
    if source == "openverse_image":
        return openverse_search(stock_query, per, orientation), None
    if source == "prelinger_video":
        return prelinger_search(stock_query, per), None
    if source == "wikimedia_image":
        return wikimedia_search(stock_query, "image", per, project_id=project_id), None
    if source == "wikimedia_video":
        return wikimedia_search(stock_query, "video", per, project_id=project_id), None
    if source in ("nasa_image", "nasa_video"):
        return nasa_search(stock_query, "video" if source.endswith("video") else "image", per), None
    if source == "loc_image":
        return loc_search(stock_query, per), None
    if source == "smithsonian_image":
        return smithsonian_search(stock_query, provider_key("SMITHSONIAN_API_KEY", "Smithsonian"), per), None
    return [], None


def search_library(query: str, sources: list[str] | None = None, media_type: str = "image",
                   orientation: str = "landscape", per: int = 12,
                   project_id: str = "faceless-media-library") -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """Busca manual em vários bancos ao mesmo tempo (Biblioteca de Mídia).

    Diferente da busca automática por cena, não aplica o limite global de
    consultas: cada fonte selecionada é chamada uma única vez e os erros são
    devolvidos separadamente para a interface explicar o que falhou.

    Consultas em português são traduzidas para inglês antes de consultar os
    bancos internacionais (Pixabay, Unsplash, Pexels, Openverse, Wikimedia,
    Storyblocks, Coverr e Prelinger). O YouTube continua usando a consulta
    original, onde o conteúdo em português costuma ser mais relevante.
    """
    clean_query = " ".join(str(query or "").split())[:180]
    if not clean_query:
        return [], [], {"query": "", "search_query": ""}
    media_type = media_type if media_type in ("image", "video", "mixed") else "image"
    orientation = orientation if orientation in ("landscape", "portrait", "square") else "landscape"
    try:
        per = max(1, min(24, int(per or 12)))
    except (TypeError, ValueError):
        per = 12

    stock_query = translate_to_english(clean_query)
    available = {s["id"]: s for s in public_sources()}
    if sources:
        chosen = [s for s in dict.fromkeys(str(x) for x in sources) if s in SOURCE_IDS]
    else:
        chosen = [sid for sid, s in available.items()
                  if s.get("ready") and s.get("kind") in (media_type, "mixed")]
        if media_type in ("image", "mixed") and "youtube_frame" not in chosen:
            chosen.append("youtube_frame")
        if media_type in ("video", "mixed") and "youtube_video" not in chosen:
            chosen.append("youtube_video")

    # Impede misturar vídeo e foto quando a interface pediu um tipo específico,
    # mas mantém o YouTube na busca de imagens: ele devolve vídeos candidatos e
    # o quadro real é extraído pelo endpoint /api/media/youtube/frame.
    if media_type == "image":
        chosen = [s for s in chosen if s not in (
            "pexels_video", "pixabay_video", "coverr_video", "wikimedia_video",
            "prelinger_video", "storyblocks_video",
        )]
    elif media_type == "video":
        chosen = [s for s in chosen if s not in (
            "pexels_image", "pixabay_image", "unsplash_image", "openverse_image",
            "wikimedia_image", "storyblocks_image",
        )]

    if not chosen:
        return [], [], {"query": clean_query, "search_query": stock_query}

    report: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []

    def run(source: str) -> tuple[str, list[dict[str, Any]], str | None]:
        try:
            items, error = _library_source_call(
                source, clean_query, stock_query, per, orientation, media_type, project_id,
            )
            return source, items or [], error
        except Exception as exc:  # uma fonte com problema não derruba as outras
            return source, [], str(exc)[:240]

    workers = max(1, min(6, len(chosen)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(run, source): source for source in chosen}
        for future in as_completed(futures):
            source = futures[future]
            try:
                _, items, error = future.result()
            except Exception as exc:
                items, error = [], str(exc)[:240]
            meta = available.get(source, {"id": source, "provider": source})
            label = str(meta.get("provider") or source)
            if source == "youtube_frame":
                label = "YouTube · quadro real"
            elif source == "youtube_video" and media_type == "image":
                label = "YouTube · quadro real"
            report.append({
                "source": source,
                "provider": label,
                "count": len(items),
                "error": error or "",
                "needs_key": bool(meta.get("needs_key")),
                "ready": bool(meta.get("ready", True)),
            })
            results.extend(items)

    # Ordena por relevância textual + qualidade técnica e intercala as fontes,
    # para que uma única fonte não domine o topo da lista.
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[Any, Any, Any]] = set()
    rank_query = clean_query if stock_query.lower() == clean_query.lower() else f"{clean_query} {stock_query}"
    for option in order_options(_decorate(results, rank_query), "image" if media_type == "image" else "video"):
        key = (option.get("provider"), option.get("id"), option.get("media_type"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(option)
    report.sort(key=lambda item: (0 if item.get("count") else 1, str(item.get("provider"))))
    return deduped[: max(40, per * max(1, len(chosen)))], report, {
        "query": clean_query,
        "search_query": stock_query,
    }


def order_options(options: list[dict[str, Any]], pref: str) -> list[dict[str, Any]]:
    """Intercala as fontes e depois ordena por relevância/qualidade técnica."""
    by_source: dict[str, list[dict[str, Any]]] = {}
    for option in options:
        by_source.setdefault(f"{option.get('provider')}|{option.get('media_type')}", []).append(option)
    mixed: list[dict[str, Any]] = []
    queues = list(by_source.values())
    while any(queues):
        for q in queues:
            if q:
                mixed.append(q.pop(0))
    mixed.sort(key=lambda o: (
        0 if (pref in ("video", "image") and o.get("media_type") == pref) else 1,
        -float(o.get("rank") or 0),
    ))
    return mixed


def search_scene_assets(query: str, sources: list[str], source_counts: dict[str, int], *, per: int = 3,
                        orientation: str = "landscape", pref: str = "mixed", project_id: str = "",
                        queries: list[str] | None = None, smart: bool = True,
                        max_requests: int = 12, usage: dict[str, Any] | None = None,
                        ai_variations: bool = True, primary_first: bool = False) -> tuple[list[dict[str, Any]], list[str]]:
    options: list[dict[str, Any]] = []
    messages: list[str] = []
    per = max(1, min(8, int(per)))
    try:
        max_requests = max(1, min(24, int(max_requests or 12)))
    except (TypeError, ValueError):
        max_requests = 12
    # Cada combinação fonte + consulta conta como uma consulta aos bancos.
    source_list = list(dict.fromkeys(str(s) for s in sources if str(s) in SOURCE_IDS))
    requests_made = 0
    requests_by_source: dict[str, int] = {}
    queries_used: list[str] = []
    # Variantes: a principal primeiro; se o banco devolver pouco, tenta a curta.
    query_list: list[str] = []
    for value in ([query] + list(queries or [])):
        clean = " ".join(str(value or "").split())[:160]
        if clean and clean.lower() not in {q.lower() for q in query_list}:
            query_list.append(clean)
    if smart and len(query_list) == 1 and len(query.split()) > 3:
        query_list.append(" ".join(query.split()[:3]))
    query_list = query_list[:12]

    # IA: gera variações de busca descritivas quando OPENROUTER_API_KEY está
    # configurada. Transforma consultas genéricas (ex: "cidade") em variações
    # específicas (ex: "rua movimentada cidade noite chuva neons"), melhorando
    # drasticamente a relevância dos resultados nos bancos de stock.
    if ai_variations and (os.getenv("OPENROUTER_API_KEY") or "").strip():
        try:
            variations = generate_ai_search_variations(query, "", 4)
        except Exception:
            variations = []
        for av in variations:
            av_clean = " ".join(str(av).split())[:160]
            if av_clean and av_clean.lower() not in {q.lower() for q in query_list}:
                query_list.append(av_clean)
        query_list = query_list[:12]

    # Limites automáticos por fonte são decididos no planejamento (uma única
    # thread) para que a execução paralela não estoure a cota do provedor.
    source_limits = {
        "coverr_video": int(os.getenv("COVERR_SCENE_SEARCH_LIMIT", "30")),
        "pixabay_video": int(os.getenv("PIXABAY_SCENE_SEARCH_LIMIT", "12")),
        "pixabay_image": int(os.getenv("PIXABAY_SCENE_SEARCH_LIMIT", "12")),
        "unsplash_image": int(os.getenv("UNSPLASH_SCENE_SEARCH_LIMIT", "25")),
    }
    limit_messages = {
        "coverr_video": "Coverr: limite automático por projeto atingido.",
        "pixabay_video": "Pixabay: limite automático por projeto atingido (pixabay_video). Pesquise esta cena manualmente.",
        "pixabay_image": "Pixabay: limite automático por projeto atingido (pixabay_image). Pesquise esta cena manualmente.",
        "unsplash_image": "Unsplash: limite automático por projeto atingido.",
    }
    plans: list[tuple[str, str]] = []
    planned_by_source: dict[str, int] = {}

    def plan_request(source: str, q: str) -> bool:
        nonlocal requests_made
        if requests_made >= max_requests:
            return False
        limit = source_limits.get(source)
        if limit is not None:
            used = source_counts.get(source, 0) + planned_by_source.get(source, 0)
            if used >= limit:
                message = limit_messages.get(source, "Limite automático da fonte atingido.")
                if message not in messages:
                    messages.append(message)
                return False
        requests_made += 1
        planned_by_source[source] = planned_by_source.get(source, 0) + 1
        requests_by_source[source] = requests_by_source.get(source, 0) + 1
        plans.append((source, q))
        return True

    counts_lock = threading.Lock()
    cache_lock = threading.Lock()

    def _cache_get(source: str, q: str):
        key = f"{source}|{q.lower()}"
        with cache_lock:
            entry = _SCENE_SEARCH_CACHE.get(key)
        if entry and time.time() - entry[0] < _SCENE_SEARCH_TTL:
            return entry[1]
        return None

    def _cache_set(source: str, q: str, items: list[dict[str, Any]]) -> None:
        key = f"{source}|{q.lower()}"
        with cache_lock:
            _SCENE_SEARCH_CACHE[key] = (time.time(), items)

    def run_source(source: str, q: str) -> None:
        cached = _cache_get(source, q)
        if cached is not None:
            options.extend(cached)
            return
        found_items: list[dict[str, Any]] = []
        try:
            if source in ("youtube_video", "youtube_frame"):
                from scenes import make_youtube_query
                yt_query = make_youtube_query(q)
                found = youtube_mgr.youtube_search(yt_query, per=per, orientation=orientation)
                if source == "youtube_video":
                    found_items.extend(found)
                else:
                    # Candidato de vídeo: o quadro real é extraído depois, quando o
                    # usuário autoriza o recorte sincronizado com a fala.
                    found_items.extend(_youtube_frame_options(found))
            elif source == "storyblocks_video":
                found_items.extend(storyblocks_mgr.storyblocks_search(
                    q, provider_key("STORYBLOCKS_API_KEY", "Storyblocks"), "video", per, orientation,
                    project_id=project_id or "faceless-auto-project",
                ))
            elif source == "storyblocks_image":
                found_items.extend(storyblocks_mgr.storyblocks_search(
                    q, provider_key("STORYBLOCKS_API_KEY", "Storyblocks"), "image", per, orientation,
                    project_id=project_id or "faceless-auto-project",
                ))
            elif source == "pexels_video":
                found_items.extend(pexels_search(q, provider_key("PEXELS_API_KEY", "Pexels"), "video", per, orientation))
            elif source == "pexels_image":
                found_items.extend(pexels_search(q, provider_key("PEXELS_API_KEY", "Pexels"), "image", per, orientation))
            elif source == "coverr_video":
                found_items.extend(coverr_search(q, provider_key("COVERR_API_KEY", "Coverr"), per))
                with counts_lock:
                    source_counts[source] = source_counts.get(source, 0) + 1
            elif source in ("pixabay_video", "pixabay_image"):
                found_items.extend(pixabay_search(q, provider_key("PIXABAY_API_KEY", "Pixabay"), "video" if source.endswith("video") else "image", per, orientation))
                with counts_lock:
                    source_counts[source] = source_counts.get(source, 0) + 1
            elif source == "unsplash_image":
                found_items.extend(unsplash_search(q, provider_key("UNSPLASH_ACCESS_KEY", "Unsplash"), per, orientation))
                with counts_lock:
                    source_counts[source] = source_counts.get(source, 0) + 1
            elif source == "openverse_image":
                found_items.extend(openverse_search(q, per, orientation))
            elif source == "prelinger_video":
                found_items.extend(prelinger_search(q, per))
            elif source == "wikimedia_image":
                found_items.extend(wikimedia_search(q, "image", per, project_id=project_id))
            elif source == "wikimedia_video":
                found_items.extend(wikimedia_search(q, "video", per, project_id=project_id))
            elif source in ("nasa_image", "nasa_video"):
                found_items.extend(nasa_search(q, "video" if source.endswith("video") else "image", per))
            elif source == "loc_image":
                found_items.extend(loc_search(q, per))
            elif source == "smithsonian_image":
                found_items.extend(smithsonian_search(q, provider_key("SMITHSONIAN_API_KEY", "Smithsonian"), per))
        except Exception as exc:  # uma fonte com problema não derruba a busca das outras
            message = str(exc)[:220]
            if message not in messages:
                messages.append(message)
            quota_tracker.record("banco", source, "limit" if "429" in message else "error")
        else:
            quota_tracker.record("banco", source, "ok")
        options.extend(found_items)
        _cache_set(source, q, found_items)

    # Primeira rodada: garante ao menos uma consulta de banco para cada bloco
    # visual antes de gastar o orçamento repetindo fontes para o primeiro cue.
    # A fonte é alternada para distribuir as consultas entre os provedores.
    used_sources_by_query: dict[str, set[str]] = {}
    if primary_first and query_list:
        # A busca mais específica passa por várias fontes (2/3 do orçamento) antes das alternativas.
        share = max_requests if len(query_list) == 1 else max(1, (max_requests * 2) // 3)
        for source in source_list[:share]:
            if query_list[0] not in queries_used:
                queries_used.append(query_list[0])
            if plan_request(source, query_list[0]):
                used_sources_by_query.setdefault(query_list[0], set()).add(source)
    for q_index, q in enumerate([] if primary_first else query_list):
        if requests_made >= max_requests or not source_list:
            break
        if q not in queries_used:
            queries_used.append(q)
        source = source_list[q_index % len(source_list)]
        if plan_request(source, q):
            used_sources_by_query.setdefault(q, set()).add(source)

    # Segunda rodada: amplia a variedade de fontes para cada cue enquanto houver
    # orçamento. A primeira rodada já tentou cobrir todos os cues disponíveis.
    pairs = [(q, source) for q in query_list for source in source_list]
    if primary_first and len(query_list) > 1:
        # O orçamento que sobrou vai para as buscas alternativas, alternando entre elas.
        pairs = [(q, source) for source in source_list for q in query_list[1:]] + [(query_list[0], s) for s in source_list]
    for q, source in pairs:
        if requests_made >= max_requests:
            break
        if source in used_sources_by_query.get(q, set()):
            continue
        if plan_request(source, q):
            used_sources_by_query.setdefault(q, set()).add(source)
            if q not in queries_used:
                queries_used.append(q)

    # Executa as consultas planejadas em paralelo: uma fonte lenta (Storyblocks,
    # Prelinger, YouTube) não bloqueia as demais. O resultado final já é ordenado
    # depois, então a ordem de conclusão não altera a saída.
    if plans:
        try:
            source_workers = max(1, min(8, int(os.getenv("SCENE_SOURCE_WORKERS", "6") or 6)))
        except ValueError:
            source_workers = 6
        with ThreadPoolExecutor(max_workers=min(source_workers, len(plans))) as pool:
            futures = [pool.submit(run_source, source, q) for source, q in plans]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as exc:
                    message = str(exc)[:220]
                    if message not in messages:
                        messages.append(message)

    planned_requests = len(query_list) * len(source_list)
    if usage is not None:
        usage.clear()
        usage.update({
            "requests": requests_made,
            "limit": max_requests,
            "remaining": max(0, max_requests - requests_made),
            "queries_used": queries_used,
            "sources_used": list(requests_by_source),
            "requests_by_source": dict(requests_by_source),
            "limit_reached": requests_made >= max_requests and planned_requests > requests_made,
        })

    seen = set()
    deduped = []
    for option in order_options(_decorate(options, query), pref):
        key = (option.get("provider"), option.get("id"), option.get("media_type"))
        if key not in seen:
            seen.add(key)
            deduped.append(option)
    return deduped[:20], messages
