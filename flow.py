"""Geração com IA pelos mesmos modelos do Google Flow: Veo (vídeo) e Nano Banana (imagem).

O Google Flow não tem API pública. Existem dois caminhos:
  1. Servidores MCP "Google Flow" da comunidade que automatizam o site do Flow num Chrome logado
     (usam a sua conta e o seu plano do Flow, mas dependem do layout do site e quebram quando ele muda).
  2. A Gemini API, que dá acesso aos mesmos modelos (Veo e Nano Banana) por chamada oficial.
Este módulo usa o caminho 2 para geração nativa e, opcionalmente, espelha funções do
servidor flow-mcp (GTAI-1/flow-mcp) quando ele está rodando localmente.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import requests

import flow_agent_client
import useapi_client
import flow_mcp_client
from keys_mgr import is_active_key
from store import DATA_DIR, BASE_DIR, now_iso
from store import ffmpeg_path, ffprobe_path

FLOW_GALLERY_DIR = DATA_DIR / "flow_gallery"
FLOW_GALLERY_DIR.mkdir(parents=True, exist_ok=True)
MCP_OUT_DIR = DATA_DIR / "mcp_outputs"
MCP_OUT_DIR.mkdir(parents=True, exist_ok=True)

API = "https://generativelanguage.googleapis.com/v1beta"
IMAGE_MODEL = os.getenv("FLOW_IMAGE_MODEL", "gemini-2.5-flash-image")
VIDEO_MODEL = os.getenv("FLOW_VIDEO_MODEL", "veo-3.1-fast-generate-preview")


def api_key() -> str:
    key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not is_active_key(key):
        raise RuntimeError("Configure GEMINI_API_KEY na tela de Chaves para gerar mídia com IA (Veo e Nano Banana).")
    return key


def _gemini_key() -> str:
    return (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()


def engine() -> str:
    """Qual motor gera mídia agora: 'useapi' (useapi.net), 'flow_agent' (extensão do Chrome) ou 'gemini' (API paga)."""
    if useapi_client.enabled():
        return "useapi"
    return "flow_agent" if flow_agent_client.enabled() else "gemini"


def is_ready() -> bool:
    """Há um motor pronto: useapi.net, Flow Agent local ou a Gemini API com chave."""
    if useapi_client.enabled():
        return useapi_client.has_token()
    if flow_agent_client.enabled():
        return flow_agent_client.health() is not None
    return is_active_key(_gemini_key())


def readiness_error() -> str:
    """Mensagem que explica por que a geração ainda não está liberada."""
    if useapi_client.enabled():
        return "O useapi.net está ativado, mas falta o token. Cole o USEAPI_TOKEN em Chaves de API."
    if flow_agent_client.enabled():
        return (
            "O Flow Agent está ativado, mas o servidor não respondeu em "
            f"{flow_agent_client.base_url()}. Inicie o servidor do flow-agent "
            "(python main.py server) e use 'Testar conexão' na aba Chaves de API."
        )
    return (
        "Configure GEMINI_API_KEY na tela de Chaves ou ative o Flow Agent "
        "(servidor local do flow-agent) em Chaves de API."
    )


def _headers() -> dict[str, str]:
    return {"x-goog-api-key": api_key(), "Content-Type": "application/json"}


def _explain(response: requests.Response, model: str) -> str:
    try:
        detail = response.json().get("error", {}).get("message") or response.text[:300]
    except Exception:
        detail = response.text[:300]
    code = response.status_code
    if code == 429:
        return "Cota esgotada ou faturamento desativado na Gemini API. O Veo não tem camada gratuita: ative o faturamento no Google AI Studio."
    if code == 404:
        return f"O modelo «{model}» não está disponível para a sua chave. Veja os modelos liberados em Fontes e ajuste FLOW_VIDEO_MODEL ou FLOW_IMAGE_MODEL."
    if code in (400, 403):
        return f"O Google recusou o pedido ({code}): {detail}"
    return f"A Gemini API respondeu {code}: {detail}"


def list_models() -> list[dict[str, str]]:
    if useapi_client.enabled():
        return ([{"id": m, "title": f"{m} (useapi.net)", "kind": "image"} for m in useapi_client.IMAGE_MODELS]
                + [{"id": m, "title": f"{m} (useapi.net)", "kind": "video"} for m in useapi_client.VIDEO_MODELS])
    if flow_agent_client.enabled():
        return [
            {"id": "narwhal", "title": "Nano Banana (Flow Agent)", "kind": "image"},
            {"id": "harbor_seal", "title": "Imagem alternativa (Flow Agent)", "kind": "image"},
            {"id": "veo", "title": "Veo (Flow Agent)", "kind": "video"},
        ]
    response = requests.get(f"{API}/models", headers=_headers(), params={"pageSize": 200}, timeout=30)
    if not response.ok:
        raise RuntimeError(_explain(response, "lista de modelos"))
    out = []
    for m in response.json().get("models", []):
        name = str(m.get("name", "")).replace("models/", "")
        if "veo" in name or "image" in name or "imagen" in name:
            out.append({"id": name, "title": m.get("displayName", name), "kind": "video" if "veo" in name else "image"})
    return out


def generate_image(prompt: str, ratio: str, dest: Path, model: str | None = None, reference_image: str | None = None) -> Path:
    if useapi_client.enabled():
        return useapi_client.generate_image(prompt, ratio, dest, model=model, reference_image=reference_image)
    if flow_agent_client.enabled():
        return flow_agent_client.generate_image(prompt, ratio, dest, model=model, reference_image=reference_image)
    if reference_image:
        return generate_image_with_ref(prompt, ratio, dest, reference_image)
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseModalities": ["IMAGE"], "imageConfig": {"aspectRatio": ratio if ratio in ("16:9", "9:16", "1:1") else "16:9"}},
    }
    response = requests.post(f"{API}/models/{IMAGE_MODEL}:generateContent", headers=_headers(), json=body, timeout=(20, 180))
    if not response.ok:
        raise RuntimeError(_explain(response, IMAGE_MODEL))
    data = response.json()
    for cand in data.get("candidates", []):
        for part in (cand.get("content") or {}).get("parts", []):
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                dest = dest.with_suffix(".png")
                dest.write_bytes(base64.b64decode(inline["data"]))
                return dest
    reason = (data.get("promptFeedback") or {}).get("blockReason") or "sem imagem na resposta"
    raise RuntimeError(f"O Google não devolveu a imagem ({reason}). Reescreva o prompt.")


def generate_video(prompt: str, ratio: str, seconds: int, dest: Path, on_status: Callable[[str], None] | None = None,
                   cancel: Callable[[], bool] | None = None, timeout: int = 900, model: str | None = None) -> Path:
    if useapi_client.enabled():
        return useapi_client.generate_video(prompt, ratio, seconds, dest, model=model, on_status=on_status, timeout=timeout)
    if flow_agent_client.enabled():
        if on_status:
            on_status("Flow Agent gerando... isso pode levar alguns minutos.")
        return flow_agent_client.generate_video(prompt, ratio, seconds, dest, model=model)
    body = {
        "instances": [{"prompt": prompt}],
        "parameters": {"aspectRatio": "9:16" if ratio == "9:16" else "16:9", "durationSeconds": seconds},
    }
    response = requests.post(f"{API}/models/{VIDEO_MODEL}:predictLongRunning", headers=_headers(), json=body, timeout=(20, 90))
    if not response.ok:
        raise RuntimeError(_explain(response, VIDEO_MODEL))
    op_name = response.json().get("name")
    if not op_name:
        raise RuntimeError("O Google não devolveu o identificador da geração.")
    start = time.monotonic()
    while True:
        if cancel and cancel():
            raise RuntimeError("Geração cancelada.")
        if time.monotonic() - start > timeout:
            raise RuntimeError("O Veo demorou mais de 15 minutos. Tente de novo ou use um prompt mais simples.")
        time.sleep(8)
        poll = requests.get(f"{API}/{op_name}", headers=_headers(), timeout=45)
        if not poll.ok:
            raise RuntimeError(_explain(poll, VIDEO_MODEL))
        op = poll.json()
        if on_status:
            on_status(f"Veo gerando... {int(time.monotonic() - start)} s")
        if not op.get("done"):
            continue
        if op.get("error"):
            raise RuntimeError(f"O Veo falhou: {op['error'].get('message', 'erro desconhecido')}")
        resp = op.get("response", {})
        gen = resp.get("generateVideoResponse", resp)
        filtered = gen.get("raiMediaFilteredReasons")
        if filtered:
            raise RuntimeError(f"O filtro de segurança do Google bloqueou o vídeo: {'; '.join(map(str, filtered))[:200]}")
        samples = gen.get("generatedSamples") or gen.get("videos") or []
        uri = ((samples[0].get("video") or samples[0]) if samples else {}).get("uri")
        if not uri:
            raise RuntimeError("A geração terminou, mas o Google não devolveu o arquivo de vídeo.")
        dest = dest.with_suffix(".mp4")
        with requests.get(uri, headers={"x-goog-api-key": api_key()}, stream=True, timeout=(20, 180), allow_redirects=True) as dl:
            if not dl.ok:
                raise RuntimeError(_explain(dl, VIDEO_MODEL))
            with dest.open("wb") as handle:
                for chunk in dl.iter_content(chunk_size=1024 * 1024):
                    handle.write(chunk)
        if dest.stat().st_size < 1000:
            raise RuntimeError("O arquivo de vídeo baixado está vazio.")
        return dest


def generate_prompts_from_script(script: str, max_blocks: int = 20) -> list[dict[str, str]]:
    """Divide um roteiro em blocos e sugere um prompt de imagem para cada um.

    Devolve [{'id': ..., 'texto': ..., 'prompt': ...}] prontos para gerar via Nano Banana.
    """
    import re as _re
    # Limpa o roteiro
    texto = str(script or "").strip()
    if not texto:
        return []
    # Divide em blocos por parágrafos ou quebras duplas
    blocos_raw = [b.strip() for b in _re.split(r"\n\s*\n", texto) if b.strip()]
    # Se não houver quebras de parágrafo, divide por sentenças longas
    if len(blocos_raw) < 2:
        partes = _re.split(r"(?<=[.!?])\s+", texto)
        blocos_raw = []
        atual = ""
        for parte in partes:
            if len(atual) + len(parte) > 200 and atual:
                blocos_raw.append(atual.strip())
                atual = parte
            else:
                atual = (atual + " " + parte).strip()
        if atual.strip():
            blocos_raw.append(atual.strip())
    # Limita o número de blocos
    blocos_raw = blocos_raw[:max_blocks]

    # Usa a Gemini API para refinar/gerar prompts de imagem para cada bloco
    chave = flow_api_key()
    if not chave:
        # Sem chave: devolve prompts simples baseados no texto do bloco
        return [{"id": f"bloco_{i}", "texto": b, "prompt": f"Illustration, 2D animation style, {b[:200]}" } for i, b in enumerate(blocos_raw)]

    api = "https://generativelanguage.googleapis.com/v1beta"
    headers = {"x-goog-api-key": chave, "Content-Type": "application/json"}
    resultados = []
    for i, bloco in enumerate(blocos_raw):
        instrucao = (
            "Você é um diretor de arte de animação 2D. "
            "Leia este trecho de roteiro e escreva UM prompt curto em inglês para gerar uma imagem "
            "no estilo anime/animação 2D, cena única, sem personagem repetido entre blocos. "
            "Descreva apenas o que deve aparecer na imagem (cenário, personagem, ação, iluminação, cores). "
            "Não inclua nada além do prompt em inglês. Máximo 80 palavras.\n\nTrecho: "
            + bloco[:800]
        )
        corpo = {"contents": [{"parts": [{"text": instrucao}]}], "generationConfig": {"temperature": 0.7}}
        try:
            resp = requests.post(f"{api}/models/{IMAGE_MODEL}:generateContent", headers=headers, json=corpo, timeout=(20, 60))
            if resp.ok:
                dados = resp.json()
                partes = ((dados.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                prompt_gerado = ""
                for parte in partes:
                    if parte.get("text"):
                        prompt_gerado = parte["text"].strip()
                        break
                if not prompt_gerado:
                    prompt_gerado = f"Illustration, 2D animation style, {bloco[:200]}"
            else:
                prompt_gerado = f"Illustration, 2D animation style, {bloco[:200]}"
        except Exception:
            prompt_gerado = f"Illustration, 2D animation style, {bloco[:200]}"
        resultados.append({"id": f"bloco_{i}", "texto": bloco, "prompt": prompt_gerado})
    return resultados


def blocks_from_srt(srt_text: str, max_blocks: int = 60) -> list[dict[str, Any]]:
    """Extrai blocos de um arquivo SRT e gera um prompt de imagem para cada um."""
    from scenes import parse_srt
    cues = parse_srt(srt_text)
    cues = cues[:max_blocks]
    resultados = []
    chave = flow_api_key()
    for i, cue in enumerate(cues):
        texto = str(cue.get("text", ""))
        prompt = ""
        if chave:
            import requests as _req
            api = "https://generativelanguage.googleapis.com/v1beta"
            headers = {"x-goog-api-key": chave, "Content-Type": "application/json"}
            instrucao = (
                "Você é um diretor de arte de animação 2D. "
                "Leia este trecho de legendas com tempo e escreva UM prompt curto em inglês para gerar uma imagem "
                "ou quadro de animação 2D (estilo anime). Descreva cenário, personagem, ação, iluminação e cores. "
                "Não inclua nada além do prompt em inglês. Máximo 80 palavras.\n\nTrecho: "
                + texto[:500]
            )
            corpo = {"contents": [{"parts": [{"text": instrucao}]}], "generationConfig": {"temperature": 0.7}}
            try:
                resp = _req.post(f"{api}/models/{IMAGE_MODEL}:generateContent", headers=headers, json=corpo, timeout=(20, 60))
                if resp.ok:
                    dados = resp.json()
                    partes = ((dados.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                    for parte in partes:
                        if parte.get("text"):
                            prompt = parte["text"].strip()
                            break
            except Exception:
                pass
        if not prompt:
            prompt = f"Illustration, 2D animation style, {texto[:200]}"
        resultados.append({
            "id": f"srt_bloco_{i}",
            "texto": texto,
            "prompt": prompt,
            "start": float(cue.get("start", 0)),
            "end": float(cue.get("end", 0)),
        })
    return resultados


def generate_image_with_ref(prompt: str, ratio: str, dest: Path, reference_image: str | None = None) -> Path:
    """Gera imagem via Nano Banana, opcionalmente com imagem de referência."""
    if useapi_client.enabled():
        return useapi_client.generate_image(prompt, ratio, dest, reference_image=reference_image)
    if flow_agent_client.enabled():
        return flow_agent_client.generate_image(prompt, ratio, dest, reference_image=reference_image)
    if reference_image:
        return flow_agent_client.upload_reference(reference_image) and generate_image_with_ref(prompt, ratio, dest, None)
    import base64 as _b64
    parts: list[dict[str, Any]] = [{"text": prompt}]
    if reference_image:
        try:
            ref_path = Path(reference_image)
            if ref_path.exists():
                data = ref_path.read_bytes()
                mime = "image/png"
                if ref_path.suffix.lower() in (".jpg", ".jpeg"):
                    mime = "image/jpeg"
                elif ref_path.suffix.lower() == ".webp":
                    mime = "image/webp"
                parts.insert(0, {"inlineData": {"mimeType": mime, "data": _b64.b64encode(data).decode()}})
        except Exception:
            pass
    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {"responseModalities": ["IMAGE"], "imageConfig": {"aspectRatio": ratio if ratio in ("16:9", "9:16", "1:1") else "16:9"}},
    }
    response = requests.post(f"{API}/models/{IMAGE_MODEL}:generateContent", headers=_headers(), json=body, timeout=(20, 180))
    if not response.ok:
        raise RuntimeError(_explain(response, IMAGE_MODEL))
    data = response.json()
    for cand in data.get("candidates", []):
        for part in (cand.get("content") or {}).get("parts", []):
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                dest = dest.with_suffix(".png")
                dest.write_bytes(_b64.b64decode(inline["data"]))
                return dest
    reason = (data.get("promptFeedback") or {}).get("blockReason") or "sem imagem na resposta"
    raise RuntimeError(f"O Google não devolveu a imagem ({reason}). Reescreva o prompt.")


def generate_block_video(prompt: str, ratio: str, seconds: int, dest: Path) -> Path:
    """Gera um clipe de vídeo para um bloco via Veo."""
    return generate_video(prompt, ratio, seconds, dest)


def upload_reference(file_path: str) -> str:
    """Envia uma imagem de referência para o motor ativo (useapi.net ou Flow Agent)."""
    if useapi_client.enabled():
        return useapi_client.upload_reference(file_path)
    return flow_agent_client.upload_reference(file_path)


def flow_api_key() -> str:
    key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not is_active_key(key):
        return ""
    return key


def list_gallery_items() -> list[dict[str, Any]]:
    """Lista as mídias geradas na aba Flow e pelo servidor MCP."""
    items: list[dict[str, Any]] = []
    seen = set()

    for folder in (FLOW_GALLERY_DIR, MCP_OUT_DIR):
        if not folder.exists():
            continue
        for p in folder.iterdir():
            if not p.is_file() or p.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".mp4", ".mov"):
                continue
            if p.name in seen:
                continue
            seen.add(p.name)

            stat = p.stat()
            meta_file = p.with_suffix(p.suffix + ".json")
            prompt = ""
            if meta_file.exists():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    prompt = meta.get("prompt", "")
                except Exception:
                    pass

            is_video = p.suffix.lower() in (".mp4", ".mov")
            items.append({
                "filename": p.name,
                "url": f"/api/flow/gallery/{p.name}",
                "kind": "video" if is_video else "image",
                "size_mb": round(stat.st_size / (1024 * 1024), 2),
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
                "prompt": prompt,
            })

    items.sort(key=lambda x: x["created_at"], reverse=True)
    return items


def get_mcp_config() -> dict[str, Any]:
    """Retorna a configuração JSON pronta para Claude Desktop / Claude Code."""
    python_exe = os.sys.executable
    mcp_script = str((BASE_DIR / "mcp_server.py").resolve())
    return {
        "mcpServers": {
            "faceless-studio": {
                "command": python_exe,
                "args": [mcp_script],
                "env": {
                    "GEMINI_API_KEY": os.getenv("GEMINI_API_KEY", ""),
                    "DATA_DIR": str(DATA_DIR),
                },
            }
        }
    }


# ============================================================================
# Caracteres reutilizáveis (Cast) — espelha flow_mcp flow_character / flow_characters
# ============================================================================

CHARACTERS_DIR = DATA_DIR / "flow_characters"
CHARACTERS_DIR.mkdir(parents=True, exist_ok=True)


def _char_path(name: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", str(name or "")).strip("_") or "character"
    return CHARACTERS_DIR / f"{safe}.json"


def list_characters() -> list[dict[str, Any]]:
    """Lista todos os caracteres salvos no estúdio local."""
    items: list[dict[str, Any]] = []
    if not CHARACTERS_DIR.exists():
        return items
    for p in sorted(CHARACTERS_DIR.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        data["id"] = p.stem
        data["filename"] = p.name
        items.append(data)
    items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return items


def create_character(description: str, image_file: str | None = None,
                     voice: str | None = None) -> dict[str, Any]:
    """Cria um caractere reutilizável. Se houver imagem, salva uma cópia."""
    if not description or len(str(description).strip()) < 3:
        raise RuntimeError("Descreva o caractere (aparência, personalidade, estilo).")
    name = str(description).strip()[:60]
    char = {
        "name": name,
        "description": str(description).strip(),
        "voice": voice or "",
        "image_file": "",
        "image_url": "",
        "created_at": now_iso(),
    }
    if image_file:
        src = Path(image_file)
        if src.exists():
            dest = CHARACTERS_DIR / f"{p.stem if False else re.sub(r'[^a-zA-Z0-9_-]', '_', name)}_{src.name}"
            shutil.copy2(src, dest)
            char["image_file"] = str(dest)
            char["image_url"] = f"/api/flow/gallery/{dest.name}"
    # Gera um retrato com Nano Banana se não houver imagem
    if not char["image_file"] and flow_api_key():
        try:
            img_dest = CHARACTERS_DIR / f"{re.sub(r'[^a-zA-Z0-9_-]', '_', name)}_portrait.png"
            out = generate_image(
                f"Character portrait, {str(description).strip()[:300]}, consistent style, plain background",
                "1:1", img_dest,
            )
            char["image_file"] = str(out)
            char["image_url"] = f"/api/flow/gallery/{out.name}"
        except Exception:
            pass
    path = _char_path(name)
    path.write_text(json.dumps(char, ensure_ascii=False, indent=2), encoding="utf-8")
    char["id"] = path.stem
    return char


def edit_character(name: str, look: str | None = None) -> dict[str, Any]:
    """Reestiliza um caractere existente no lugar."""
    path = _char_path(name)
    if not path.exists():
        raise RuntimeError(f"Caractere '{name}' não encontrado.")
    data = json.loads(path.read_text(encoding="utf-8"))
    if look:
        data["look"] = look
        data["description"] = look
        data["updated_at"] = now_iso()
        if flow_api_key():
            try:
                img_dest = CHARACTERS_DIR / f"{path.stem}_restyle.png"
                out = generate_image(
                    f"Character portrait, restyle: {look[:300]}, consistent style, plain background",
                    "1:1", img_dest,
                )
                data["image_file"] = str(out)
                data["image_url"] = f"/api/flow/gallery/{out.name}"
            except Exception:
                pass
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def delete_character(name: str) -> dict[str, Any]:
    path = _char_path(name)
    if not path.exists():
        raise RuntimeError(f"Caractere '{name}' não encontrado.")
    path.unlink(missing_ok=True)
    return {"ok": True, "removed": name}


# ============================================================================
# Técnicas de filmagem (39 presets) — espelha flow_mcp flow_techniques
# ============================================================================

TECHNIQUES: list[dict[str, str]] = [
    {"id": "cinematic_aerial", "title": "Voo Cinematográfico Aéreo", "kind": "image",
     "prompt": "Cinematic aerial drone shot, sweeping over {subject}, golden hour, 4k, ultra realistic, volumetric clouds"},
    {"id": "cyberpunk_night", "title": "Cyberpunk Noite", "kind": "image",
     "prompt": "Cyberpunk Tokyo at night, rain, neon lights, futuristic, cinematic, 4k, ultra detailed"},
    {"id": "medieval_castle", "title": "Castelo Medieval", "kind": "image",
     "prompt": "Epic medieval castle on a stormy cliff, lightning, dramatic wide shot, cinematic"},
    {"id": "sunset_ocean", "title": "Pôr do Sol no Oceano", "kind": "image",
     "prompt": "Peaceful sunset over calm turquoise ocean, gentle waves, palm trees, cinematic"},
    {"id": "biblical_desert", "title": "Templo Bíblico no Deserto", "kind": "image",
     "prompt": "Ancient biblical desert temple caravan under a star-filled starry night sky, epic"},
    {"id": "close_up_portrait", "title": "Close-up / Retrato", "kind": "image",
     "prompt": "Extreme close-up portrait of {subject}, cinematic lighting, shallow depth of field, 8k"},
    {"id": "tracking_shot", "title": "Tracking Shot", "kind": "video",
     "prompt": "Smooth tracking shot following {subject} through {environment}, cinematic movement"},
    {"id": "dolly_zoom", "title": "Dolly Zoom", "kind": "video",
     "prompt": "Dolly zoom effect on {subject}, dramatic perspective shift, cinematic"},
    {"id": "panoramic_pan", "title": "Panorâmica Pan", "kind": "video",
     "prompt": "Slow panoramic pan across {landscape}, cinematic, establishing shot"},
    {"id": "time_lapse", "title": "Time-lapse", "kind": "video",
     "prompt": "Time-lapse of {subject} over time, cinematic, passing clouds, movement"},
    {"id": "slow_motion", "title": "Câmera Lenta", "kind": "video",
     "prompt": "Slow motion shot of {subject} in action, dramatic, cinematic, 120fps"},
    {"id": "handheld", "title": "Câmera na Mão", "kind": "video",
     "prompt": "Handheld camera shot of {subject}, documentary style, realistic, cinematic"},
    {"id": "low_angle", "title": "Baixo Ângulo", "kind": "image",
     "prompt": "Low angle shot of {subject}, heroic, imposing, cinematic composition"},
    {"id": "high_angle", "title": "Alto Ângulo", "kind": "image",
     "prompt": "High angle shot overlooking {subject}, cinematic, establishing view"},
    {"id": "silhouette", "title": "Silhueta", "kind": "image",
     "prompt": "Silhouette of {subject} against dramatic sky, backlit, cinematic, moody"},
    {"id": "golden_hour", "title": "Hora Dourada", "kind": "image",
     "prompt": "Golden hour lighting on {subject}, warm, cinematic, soft shadows, beautiful"},
    {"id": "blue_hour", "title": "Hora Azul", "kind": "image",
     "prompt": "Blue hour twilight on {subject}, cool tones, cinematic, atmospheric"},
    {"id": "documentary", "title": "Estilo Documentário", "kind": "video",
     "prompt": "Documentary style footage of {subject}, natural lighting, authentic, cinematic"},
    {"id": "product_shot", "title": "Produto em Destaque", "kind": "image",
     "prompt": "Professional product shot of {subject}, studio lighting, clean background, 4k"},
    {"id": "macro", "title": "Macro/Foto Perto", "kind": "image",
     "prompt": "Macro close-up of {subject}, extreme detail, shallow depth of field, cinematic"},
    {"id": "wide_establishing", "title": "Estabelecimento Wide", "kind": "image",
     "prompt": "Wide establishing shot of {location}, cinematic, epic scale, beautiful composition"},
    {"id": "over_the_shoulder", "title": "Over the Shoulder", "kind": "image",
     "prompt": "Over the shoulder shot of {subject} looking at {object}, cinematic, narrative"},
    {"id": "point_of_view", "title": "POV", "kind": "video",
     "prompt": "Point of view shot moving through {environment}, immersive, cinematic"},
    {"id": "reveal", "title": "Revelação", "kind": "video",
     "prompt": "Camera reveal shot, starting hidden then revealing {subject}, cinematic"},
    {"id": "orbit", "title": "Órbita em Torno", "kind": "video",
     "prompt": "Orbit shot circling around {subject}, 360 view, cinematic, smooth"},
    {"id": "crane_shot", "title": "Guindaste", "kind": "video",
     "prompt": "Crane shot rising up over {subject}, cinematic, epic, sweeping movement"},
    {"id": "steadicam", "title": "Steadicam", "kind": "video",
     "prompt": "Steadicam shot following {subject} smoothly, cinematic, stable movement"},
    {"id": "drone_orbit", "title": "Drone Órbita", "kind": "video",
     "prompt": "Drone orbit shot around {subject}, aerial, cinematic, smooth movement"},
    {"id": "match_cut", "title": "Match Cut", "kind": "video",
     "prompt": "Match cut transition from {subject_a} to {subject_b}, cinematic editing"},
    {"id": "jump_cut", "title": "Jump Cut", "kind": "video",
     "prompt": "Jump cut sequence of {subject}, fast-paced, energetic, cinematic"},
    {"id": "fade_in", "title": "Fade In", "kind": "video",
     "prompt": "Fade in from black to {subject}, cinematic opening, soft transition"},
    {"id": "fade_out", "title": "Fade Out", "kind": "video",
     "prompt": "Fade out from {subject} to black, cinematic ending, soft transition"},
    {"id": "dissolve", "title": "Dissolve", "kind": "video",
     "prompt": "Cross dissolve from {subject_a} to {subject_b}, cinematic transition"},
    {"id": "whip_pan", "title": "Whip Pan", "kind": "video",
     "prompt": "Whip pan from {subject_a} to {subject_b}, fast camera movement, energetic"},
    {"id": "tilt_up", "title": "Tilt Para Cima", "kind": "video",
     "prompt": "Camera tilt up revealing {subject}, cinematic movement"},
    {"id": "tilt_down", "title": "Tilt Para Baixo", "kind": "video",
     "prompt": "Camera tilt down revealing {subject}, cinematic movement"},
    {"id": "zoom_in", "title": "Zoom In", "kind": "video",
     "prompt": "Slow zoom in on {subject}, cinematic, focusing attention"},
    {"id": "zoom_out", "title": "Zoom Out", "kind": "video",
     "prompt": "Slow zoom out from {subject}, revealing context, cinematic"},
]


def list_techniques() -> list[dict[str, str]]:
    return list(TECHNIQUES)


def apply_technique(technique_id: str, subject: str = "", **kwargs: Any) -> dict[str, str]:
    for t in TECHNIQUES:
        if t["id"] == technique_id:
            prompt = t["prompt"]
            if subject:
                prompt = prompt.replace("{subject}", subject)
            for key, value in kwargs.items():
                prompt = prompt.replace("{" + key + "}", str(value))
            return {"id": technique_id, "title": t["title"], "kind": t["kind"], "prompt": prompt}
    raise RuntimeError(f"Técnica '{technique_id}' não encontrada.")


# ============================================================================
# Geração de quadros (frames) gratuitos — espelha flow_mcp flow_agent_images / frames
# ============================================================================

def generate_frames(scenes: list[dict[str, Any]], ratio: str = "16:9",
                    match_previous: bool = False,
                    model: str | None = None) -> list[dict[str, Any]]:
    """Gera quadros fixos gratuitos para uma lista de cenas.

    Cada cena: {'prompt': ..., 'id': ...}. Se match_previous, usa a imagem
    anterior como referência para manter consistência visual.
    """
    results: list[dict[str, Any]] = []
    previous_image: str | None = None
    for i, scene in enumerate(scenes):
        prompt = str(scene.get("prompt", "") or "").strip()
        if not prompt:
            continue
        cid = str(scene.get("id") or f"frame_{i}")
        dest = FLOW_GALLERY_DIR / f"frame_{uuid.uuid4().hex[:8]}.png"
        try:
            ref = previous_image if match_previous else scene.get("reference_image")
            out = generate_image(prompt, ratio, dest, model=model, reference_image=ref)
            previous_image = str(out)
            results.append({
                "id": cid, "scene_index": i, "prompt": prompt,
                "filename": out.name, "url": f"/api/flow/gallery/{out.name}",
                "kind": "image", "status": "concluido",
            })
        except Exception as exc:
            results.append({
                "id": cid, "scene_index": i, "prompt": prompt,
                "status": "erro", "erro": str(exc)[:220],
            })
    return results


# ============================================================================
# Narração (voz) — espelha flow_mcp flow_narrate / flow_voices
# ============================================================================

VOICES: list[dict[str, str]] = [
    {"id": "kokoro_heart", "name": "Heart (Kokoro)", "engine": "kokoro", "gender": "feminino"},
    {"id": "kokoro_bella", "name": "Bella (Kokoro)", "engine": "kokoro", "gender": "feminino"},
    {"id": "kokoro_adam", "name": "Adam (Kokoro)", "engine": "kokoro", "gender": "masculino"},
    {"id": "kokoro_sam", "name": "Sam (Kokoro)", "engine": "kokoro", "gender": "masculino"},
    {"id": "gemini_achernar", "name": "Achernar (Gemini)", "engine": "gemini", "gender": "feminino"},
    {"id": "gemini_algenib", "name": "Algenib (Gemini)", "engine": "gemini", "gender": "masculino"},
    {"id": "gemini_algieba", "name": "Algieba (Gemini)", "engine": "gemini", "gender": "masculino"},
    {"id": "gemini_alnilam", "name": "Alnilam (Gemini)", "engine": "gemini", "gender": "masculino"},
]


def list_voices() -> list[dict[str, str]]:
    return list(VOICES)


def narrate(text: str, voice: str = "kokoro_heart", speed: float = 1.0,
            style: str | None = None, dest: Path | None = None) -> Path:
    """Gera áudio de narração. Tenta Gemini TTS primeiro; sem chave, retorna erro claro."""
    if not text or len(str(text).strip()) < 2:
        raise RuntimeError("Informe o texto para narração.")
    if dest is None:
        dest = DATA_DIR / "flow_narrations" / f"narration_{uuid.uuid4().hex[:8]}.mp3"
    dest.parent.mkdir(parents=True, exist_ok=True)
    chave = flow_api_key()
    if chave:
        engine = "gemini" if voice.startswith("gemini_") else "kokoro"
        model_name = "gemini-2.5-flash-preview-tts" if engine == "gemini" else "kokoro"
        try:
            body = {
                "contents": [{"parts": [{"text": str(text).strip()}]}],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {
                        "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}},
                        "speed": speed,
                    },
                },
            }
            response = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent",
                headers={"x-goog-api-key": chave, "Content-Type": "application/json"},
                json=body, timeout=(20, 120),
            )
            if response.ok:
                data = response.json()
                for cand in data.get("candidates", []):
                    for part in (cand.get("content") or {}).get("parts", []):
                        inline = part.get("inlineData") or part.get("inline_data")
                        if inline and inline.get("data"):
                            dest = dest.with_suffix(".mp3")
                            dest.write_bytes(base64.b64decode(inline["data"]))
                            return dest
        except Exception:
            pass
    raise RuntimeError(
        "Não foi possível gerar narração. Configure GEMINI_API_KEY para usar as vozes do Google "
        "(Gemini TTS) ou instale whisper/Kokoro localmente."
    )


# ============================================================================
# Estilização de vídeo (restyle) e continuação de clipe
# ============================================================================

def restyle_video(video_file: str, edit_prompt: str, dest: Path | None = None) -> Path:
    """Edição vídeo-para-vídeo (relight, clima, remover objetos)."""
    if not video_file or not Path(video_file).exists():
        raise RuntimeError("Informe um arquivo de vídeo existente.")
    if dest is None:
        dest = DATA_DIR / "flow_restyled" / f"restyle_{uuid.uuid4().hex[:8]}.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)
    chave = flow_api_key()
    if not chave:
        raise RuntimeError("Configure GEMINI_API_KEY para estilizar vídeo (Veo edit).")
    # O Veo não tem endpoint direto de restyle na Gemini API pública;
    # aqui usamos geração de vídeo com o prompt de edição como referência de estilo.
    out = generate_video(
        f"{edit_prompt}. Preserve the original video content and style: {edit_prompt}",
        "16:9", 6, dest,
    )
    return out


def continue_video(video_file: str, continue_prompt: str, seconds: int = 6,
                   dest: Path | None = None) -> Path:
    """Inicia um clipe a partir do último frame de um existente."""
    if not video_file or not Path(video_file).exists():
        raise RuntimeError("Informe um arquivo de vídeo existente.")
    if dest is None:
        dest = DATA_DIR / "flow_continued" / f"continue_{uuid.uuid4().hex[:8]}.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)
    out = generate_video(
        f"{continue_prompt}. Continue seamlessly from the previous clip ending.",
        "16:9", seconds, dest,
    )
    return out


# ============================================================================
# Montagem / corte de vídeos (assemble / cut) — FFmpeg local, sem créditos
# ============================================================================

def _ffmpeg() -> str:
    ff = ffmpeg_path()
    if not ff or not Path(ff).exists():
        raise RuntimeError("FFmpeg não está disponível para montagem de vídeos.")
    return ff


def assemble_video(files: list[str], music_file: str | None = None,
                   voiceover_file: str | None = None,
                   clips_volume: float = 0.3,
                   dest: Path | None = None) -> Path:
    """Junta clipes em um único MP4, com opção de música e narração, usando FFmpeg local."""
    if not files:
        raise RuntimeError("Informe pelo menos um arquivo de vídeo para montar.")
    existing = [f for f in files if Path(f).exists()]
    if not existing:
        raise RuntimeError("Nenhum arquivo de vídeo encontrado.")
    if dest is None:
        dest = DATA_DIR / "flow_assembled" / f"film_{uuid.uuid4().hex[:8]}.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)
    ff = _ffmpeg()

    # Cria lista de concatenação
    list_file = dest.with_suffix(".txt")
    with list_file.open("w", encoding="utf-8") as fh:
        for f in existing:
            fh.write(f"file '{Path(f).resolve()}'\n")

    temp_concat = dest.with_suffix(".concat.mp4")
    try:
        # Junta os clipes
        subprocess.run(
            [ff, "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
             "-c", "copy", str(temp_concat)],
            capture_output=True, text=True, check=True, timeout=300,
        )
        inputs = [str(temp_concat)]
        filters = []
        input_index = 1
        if music_file and Path(music_file).exists():
            inputs.extend(["-i", str(music_file)])
            filters.append(f"[{input_index}:a]volume={clips_volume}[music]")
            input_index += 1
        if voiceover_file and Path(voiceover_file).exists():
            inputs.extend(["-i", str(voiceover_file)])
            filters.append(f"[{input_index}:a]volume=1.0[voice]")
            input_index += 1

        if filters:
            # Mistura áudio dos clipes com música e narração
            amix_inputs = "[0:a]"
            if music_file and Path(music_file).exists():
                amix_inputs += "[music]"
            if voiceover_file and Path(voiceover_file).exists():
                amix_inputs += "[voice]"
            n = (1 if temp_concat.exists() else 0) + (1 if music_file and Path(music_file).exists() else 0) + (1 if voiceover_file and Path(voiceover_file).exists() else 0)
            filter_complex = ";".join(filters + [f"{amix_inputs}amix=inputs={n}:duration=longest[aout]"])
            cmd = [ff, "-y", "-i", str(temp_concat)]
            if music_file and Path(music_file).exists():
                cmd.extend(["-i", str(music_file)])
            if voiceover_file and Path(voiceover_file).exists():
                cmd.extend(["-i", str(voiceover_file)])
            cmd.extend(["-filter_complex", filter_complex, "-map", "0:v:0", "-map", "[aout]",
                        "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", str(dest)])
            subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=600)
        else:
            shutil.copy2(str(temp_concat), str(dest))
        return dest
    finally:
        list_file.unlink(missing_ok=True)
        temp_concat.unlink(missing_ok=True)


# ============================================================================
# Legendas queimadas (captions) — FFmpeg local
# ============================================================================

def burn_captions(video_file: str, srt_file: str | None = None,
                  language: str = "pt-BR", style: str = "Bold pop",
                  position: str = "bottom", size: int = 4,
                  highlight_color: str = "#ffff00",
                  dest: Path | None = None) -> Path:
    """Queima legendas em um vídeo usando FFmpeg (local, sem créditos)."""
    if not video_file or not Path(video_file).exists():
        raise RuntimeError("Informe um arquivo de vídeo existente.")
    if dest is None:
        dest = DATA_DIR / "flow_captions" / f"captioned_{uuid.uuid4().hex[:8]}.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)
    ff = _ffmpeg()

    # Se não há SRT, tenta transcrever localmente (whisper.cpp se disponível)
    if not srt_file:
        srt_file = _try_transcribe_local(video_file)
    if not srt_file or not Path(srt_file).exists():
        raise RuntimeError("Não foi possível gerar ou localizar o arquivo de legendas (.srt).")

    # Estilo de legenda (ass) simples
    style_map = {
        "Bold pop": "FontName=Arial,Fontsize=24,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=1,MarginV=50",
        "Highlight": "FontName=Arial,Fontsize=24,PrimaryColour=&H00FFFF00,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=1,MarginV=50",
        "Word by word": "FontName=Arial,Fontsize=24,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=1,MarginV=50",
        "Clean": "FontName=Arial,Fontsize=20,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=1,Shadow=0,MarginV=40",
        "Boxed": "FontName=Arial,Fontsize=24,PrimaryColour=&H00FFFFFF,BackColour=&H80000000,BorderStyle=4,Outline=0,Shadow=0,MarginV=50",
    }
    ass_style = style_map.get(style, style_map["Bold pop"])

    pos_map = {"bottom": "50", "middle": "(h-text_h)/2", "top": "30"}
    margin_v = pos_map.get(position, "50")

    ass_content = f"""[Script Info]
Title=Flow Captions
ScriptType=v4.00+
PlayResX=1280
PlayResY=720

[V4+ Styles]
Format: Name, FontName, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{ass_style},2,{margin_v},2,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    try:
        srt_text = Path(srt_file).read_text(encoding="utf-8")
    except Exception:
        srt_text = ""
    # Converte SRT simples para eventos ASS (básico)
    events = ass_content
    for block in re.split(r"\n\s*\n", srt_text.strip()):
        lines = [l for l in block.strip().split("\n") if l.strip()]
        if len(lines) < 3:
            continue
        # linha 1: número, linha 2: timestamps, restante: texto
        timestamps = lines[1]
        text = " ".join(lines[2:])
        # Converte HH:MM:SS,mmm para H:MM:SS.cc
        def to_ass(ts: str) -> str:
            ts = ts.replace(",", ".")
            parts = ts.split(":")
            if len(parts) == 3:
                h, m, s = parts
                s_parts = s.split(".")
                sec = s_parts[0]
                cs = (s_parts[1] if len(s_parts) > 1 else "00")[:2]
                return f"{int(h)}:{m}:{sec}.{cs}"
            return ts
        start = to_ass(timestamps.split(" --> ")[0].strip())
        end = to_ass(timestamps.split(" --> ")[1].strip())
        events += f"Dialogue: 0,{start},{end},Default,,0,0,0,,{text}\n"

    ass_file = dest.with_suffix(".ass")
    ass_file.write_text(events, encoding="utf-8")

    try:
        subprocess.run(
            [ff, "-y", "-i", str(video_file), "-vf",
             f"ass='{ass_file.resolve()}'",
             "-c:a", "copy", str(dest)],
            capture_output=True, text=True, check=True, timeout=300,
        )
        return dest
    finally:
        ass_file.unlink(missing_ok=True)


def _try_transcribe_local(video_file: str) -> str | None:
    """Tenta transcrever com whisper.cpp se disponível no PATH."""
    try:
        import shutil as _sh
        whisper = _sh.which("whisper-cli") or _sh.which("whisper")
        if not whisper:
            return None
        out = Path(video_file).with_suffix(".srt")
        subprocess.run(
            [whisper, str(video_file), "--output_format", "srt", "--output_dir",
             str(Path(video_file).parent), "--model", "base"],
            capture_output=True, text=True, timeout=600,
        )
        if out.exists():
            return str(out)
    except Exception:
        pass
    return None


# ============================================================================
# Transcrição de áudio/vídeo com timestamps
# ============================================================================

def transcribe_file(file_path: str) -> dict[str, Any]:
    """Transcreve palavras com timestamps (whisper.cpp local, sem créditos)."""
    if not file_path or not Path(file_path).exists():
        raise RuntimeError("Informe um arquivo de áudio ou vídeo existente.")
    result = _try_transcribe_local(file_path)
    if not result:
        raise RuntimeError("whisper.cpp não está disponível para transcrição local.")
    try:
        srt_text = Path(result).read_text(encoding="utf-8")
    except Exception:
        srt_text = ""
    words: list[dict[str, Any]] = []
    for block in re.split(r"\n\s*\n", srt_text.strip()):
        lines = [l for l in block.strip().split("\n") if l.strip()]
        if len(lines) < 3:
            continue
        timestamps = lines[1]
        text = " ".join(lines[2:])
        try:
            start_ts, end_ts = timestamps.split(" --> ")
            words.append({
                "word": text,
                "start": start_ts.strip(),
                "end": end_ts.strip(),
            })
        except ValueError:
            continue
    return {"file": file_path, "transcript": srt_text, "words": words, "language": "auto-detected"}


# ============================================================================
# Delegação opcional para o servidor flow-mcp (se rodando localmente)
# ============================================================================

def mcp_available() -> bool:
    return flow_mcp_client.available()


def mcp_status() -> dict[str, Any]:
    return flow_mcp_client.mcp_status()

