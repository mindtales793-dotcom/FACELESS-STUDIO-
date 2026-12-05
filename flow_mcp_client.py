"""Cliente opcional para o servidor local do flow-mcp (GTAI-1/flow-mcp).

O flow-mcp é um programa separado (Node.js) que controla o Google Flow
pelo Chrome DevTools Protocol. Quando o usuário o tem rodando (``npm run studio``
em http://127.0.0.1:8787), este cliente pode espelhar funções que o app
Python não consegue fazer sozinho (ex.: caracteres reutilizáveis, enquadramento
de cenas, cortes e legendas diretos no Flow).

Lê o token de execução de ~/.flow-mcp/token e a porta da env FLOW_MCP_PORT.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import requests

HOME = Path.home()
TOKEN_FILE = HOME / ".flow-mcp" / "token"
DEFAULT_PORT = int(os.getenv("FLOW_MCP_PORT", "8787") or "8787")

_health_cache: dict[str, Any] = {"at": 0.0, "url": "", "value": None}


def _token() -> str | None:
    try:
        if TOKEN_FILE.exists():
            return TOKEN_FILE.read_text(encoding="utf-8").strip() or None
    except OSError:
        pass
    return None


def base_url() -> str:
    return f"http://127.0.0.1:{DEFAULT_PORT}"


def headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    h: dict[str, str] = {"Content-Type": "application/json"}
    tok = _token()
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    if extra:
        h.update(extra)
    return h


def enabled() -> bool:
    """O flow-mcp parece estar configurado (token existe)."""
    return _token() is not None


def health(timeout: float = 4.0, use_cache: bool = True) -> dict[str, Any] | None:
    """Resposta de saúde do servidor flow-mcp, ou None se não estiver rodando."""
    url = base_url()
    now = time.monotonic()
    if use_cache and _health_cache["url"] == url and now - _health_cache["at"] < 10.0:
        return _health_cache["value"]
    value: dict[str, Any] | None = None
    try:
        response = requests.get(f"{url}/api/health", headers=headers(), timeout=timeout)
        if response.ok:
            data = response.json()
            if isinstance(data, dict):
                value = data
    except Exception:
        value = None
    _health_cache.update({"at": now, "url": url, "value": value})
    return value


def available() -> bool:
    return enabled() and health() is not None


def _post(path: str, payload: dict[str, Any], timeout: tuple[int, int] = (10, 300)) -> dict[str, Any]:
    url = base_url()
    try:
        response = requests.post(f"{url}{path}", json=payload, headers=headers(), timeout=timeout)
    except requests.RequestException as exc:
        raise RuntimeError(
            f"O flow-mcp não respondeu em {url}. Inicie com 'npm run studio' e deixe o Chrome do flow-mcp aberto."
        ) from exc
    if not response.ok:
        detail = response.text[:300]
        raise RuntimeError(f"O flow-mcp respondeu {response.status_code}: {detail}")
    try:
        return response.json()
    except ValueError:
        return {"ok": True, "raw": response.text[:300]}


# --------------------------------------------------------------------------- #
# Funções espelhadas do flow-mcp
# --------------------------------------------------------------------------- #

def mcp_status() -> dict[str, Any]:
    return _post("/api/flow/status", {})


def mcp_generate(
    prompt: str,
    kind: str = "image",
    model: str | None = None,
    aspect: str = "16:9",
    duration: int = 6,
    resolution: str = "720p",
    variants: int = 1,
    first_frame: str | None = None,
    last_frame: str | None = None,
    reference_images: list[str] | None = None,
    max_credits: int = 25,
    chain_previous: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "prompt": prompt,
        "kind": kind,
        "aspect": aspect,
        "variants": variants,
        "max_credits": max_credits,
    }
    if model:
        payload["model"] = model
    if kind == "video":
        payload["duration"] = duration
        payload["resolution"] = resolution
    if first_frame:
        payload["first_frame"] = first_frame
    if last_frame:
        payload["last_frame"] = last_frame
    if reference_images:
        payload["reference_images"] = reference_images
    if chain_previous:
        payload["chain_previous"] = True
    return _post("/api/flow/generate", payload)


def mcp_wait(timeout: int = 300) -> dict[str, Any]:
    return _post("/api/flow/wait", {"timeout": timeout}, timeout=(10, timeout + 10))


def mcp_cancel() -> dict[str, Any]:
    return _post("/api/flow/cancel", {})


def mcp_retry() -> dict[str, Any]:
    return _post("/api/flow/retry", {})


def mcp_assets() -> dict[str, Any]:
    return _post("/api/flow/assets", {})


def mcp_download(filename: str, collection: bool = False) -> dict[str, Any]:
    return _post("/api/flow/download", {"filename": filename, "collection": collection})


def mcp_trash(title: str) -> dict[str, Any]:
    return _post("/api/flow/trash", {"title": title})


def mcp_agent_images(scenes: list[dict[str, Any]], references: list[str] | None = None) -> dict[str, Any]:
    return _post("/api/flow/agent-images", {"scenes": scenes, "references": references or []})


def mcp_edit(video_file: str, edit_prompt: str) -> dict[str, Any]:
    return _post("/api/flow/edit", {"video_file": video_file, "edit_prompt": edit_prompt})


def mcp_continue(video_file: str, continue_prompt: str) -> dict[str, Any]:
    return _post("/api/flow/continue", {"video_file": video_file, "continue_prompt": continue_prompt})


def mcp_character(description: str, image_file: str | None = None, voice: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"description": description}
    if image_file:
        payload["image_file"] = image_file
    if voice:
        payload["voice"] = voice
    return _post("/api/flow/character", payload)


def mcp_character_edit(name: str, look: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"name": name}
    if look:
        payload["look"] = look
    return _post("/api/flow/character-edit", payload)


def mcp_characters() -> dict[str, Any]:
    return _post("/api/flow/characters", {})


def mcp_techniques() -> dict[str, Any]:
    return _post("/api/flow/techniques", {})


def mcp_narrate(text: str, voice: str = "kokoro", speed: float = 1.0, style: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"text": text, "voice": voice, "speed": speed}
    if style:
        payload["style"] = style
    return _post("/api/flow/narrate", payload)


def mcp_voices() -> dict[str, Any]:
    return _post("/api/flow/voices", {})


def mcp_captions(video_file: str, language: str = "auto", style: str = "Bold pop",
                 position: str = "bottom", size: int = 4, highlight_color: str = "#ffff00") -> dict[str, Any]:
    return _post("/api/flow/captions", {
        "video_file": video_file, "language": language, "style": style,
        "position": position, "size": size, "highlight_color": highlight_color,
    })


def mcp_transcribe(file_path: str) -> dict[str, Any]:
    return _post("/api/flow/transcribe", {"file_path": file_path})


def mcp_assemble(files: list[str], music_file: str | None = None,
                 voiceover_file: str | None = None, clips_volume: float = 0.3) -> dict[str, Any]:
    payload: dict[str, Any] = {"files": files, "clips_volume": clips_volume}
    if music_file:
        payload["music_file"] = music_file
    if voiceover_file:
        payload["voiceover_file"] = voiceover_file
    return _post("/api/flow/assemble", payload)
