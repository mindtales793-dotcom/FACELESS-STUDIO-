"""Cliente do useapi.net «Google Flow API» (github.com/useapi/google-flow-api).

Segundo motor de geração do Flow, ao lado do Flow Agent. Em vez de um servidor local e de uma
extensão do Chrome, o useapi.net é um serviço de terceiros (assinatura paga, ~US$ 15/mês) que
usa a SUA conta do Google Flow: você conecta a conta uma vez no site deles e passa a chamar a
API com um token. Os créditos gastos são os do seu plano do Flow, não da Gemini API.

    POST /v1/google-flow/images              (síncrono, 10-20 s)  -> media[].image.generatedImage.fifeUrl
    POST /v1/google-flow/videos  async=true  (201 + jobid)        -> GET /jobs/{jobId} -> response.media[].videoUrl
    POST /v1/google-flow/assets/{email}      (corpo = imagem)     -> mediaGenerationId
    GET  /v1/google-flow/accounts

Autenticação: `Authorization: Bearer <USEAPI_TOKEN>`. O serviço recusa o User-Agent padrão do
Python (HTTP 403), por isso mandamos um próprio.
"""
from __future__ import annotations

import mimetypes
import os
import time
from pathlib import Path
from typing import Any, Callable

import requests

import project_config
from keys_mgr import is_active_key

BASE = "https://api.useapi.net/v1/google-flow"
USER_AGENT = "FacelessStudio/1.0 (+useapi-google-flow)"
DEFAULT_IMAGE_MODEL = "nano-banana-2-lite"   # o mais barato dos três
DEFAULT_VIDEO_MODEL = "veo-3.1-lite"          # idem; veo-3.1-fast / veo-3.1-quality custam mais créditos
IMAGE_MODELS = ("nano-banana-2-lite", "nano-banana-2", "nano-banana-pro")
VIDEO_MODELS = ("veo-3.1-lite", "veo-3.1-fast", "veo-3.1-quality", "omni-flash-1.2", "omni-flash")
POLL_SECONDS = 10
VIDEO_TIMEOUT = 900


def config() -> dict[str, Any]:
    try:
        return project_config.load_system_config().get("useapi", {}) or {}
    except Exception:
        return {}


def enabled() -> bool:
    """O usuário ligou o useapi.net na aba Flow AI?"""
    return bool(config().get("ativo"))


def token() -> str:
    return (os.getenv("USEAPI_TOKEN") or "").strip()


def has_token() -> bool:
    return is_active_key(token())


def available() -> bool:
    return enabled() and has_token()


def image_model() -> str:
    value = (config().get("image_model") or os.getenv("USEAPI_IMAGE_MODEL") or DEFAULT_IMAGE_MODEL).strip()
    return value if value in IMAGE_MODELS else DEFAULT_IMAGE_MODEL


def video_model() -> str:
    value = (config().get("video_model") or os.getenv("USEAPI_VIDEO_MODEL") or DEFAULT_VIDEO_MODEL).strip()
    return value if value in VIDEO_MODELS else DEFAULT_VIDEO_MODEL


def _headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    if not has_token():
        raise RuntimeError("Falta o token do useapi.net. Cole em Chaves de API → useapi.net (USEAPI_TOKEN).")
    return {"Authorization": f"Bearer {token()}", "Accept": "application/json", "User-Agent": USER_AGENT, **(extra or {})}


def _explain(response: requests.Response) -> str:
    """Traduz os códigos documentados do useapi.net em uma instrução clara."""
    detail = ""
    try:
        body = response.json()
        detail = str(body.get("error") or body.get("message") or body)[:260] if isinstance(body, dict) else str(body)[:260]
    except ValueError:
        detail = response.text[:260]
    code = response.status_code
    hints = {
        401: "Token do useapi.net inválido. Confira em Chaves de API.",
        402: "Sem assinatura do useapi.net ou sem créditos no plano do Flow.",
        403: "O Google recusou o captcha em todas as tentativas (ou o serviço recusou a chamada). Tente de novo ou use outra conta.",
        404: "Conta do Google Flow não encontrada no useapi.net. Conecte a conta no painel deles e confira o e-mail.",
        429: "Limite ou cota atingido (modelo/conta). Espere um pouco e tente de novo.",
        503: "Instabilidade do Google ou do serviço de captcha. Tente de novo em alguns segundos.",
        596: "O Google está reverificando a sessão da conta. Tente de novo em cerca de 1 minuto; se persistir, reconecte a conta no useapi.net.",
    }
    if code == 400:
        return f"O Flow recusou o pedido (validação ou política de conteúdo): {detail}. Reescreva o prompt."
    if code == 500:
        return f"O Flow moderou a geração: {detail}. Mude o prompt e tente de novo."
    retry = response.headers.get("Retry-After")
    extra = f" Tente de novo em {retry}s." if retry and code == 429 else ""
    return f"{hints.get(code, f'useapi.net respondeu {code}')}{extra} {detail if code not in hints else ''}".strip()


def _request(method: str, path: str, *, timeout: tuple[int, int] = (10, 60), **kwargs: Any) -> requests.Response:
    headers = _headers(kwargs.pop("headers", None))
    try:
        response = requests.request(method, f"{BASE}{path}", headers=headers, timeout=timeout, **kwargs)
    except requests.RequestException as exc:
        raise RuntimeError(f"Não consegui falar com o useapi.net ({type(exc).__name__}). Confira a internet.") from exc
    if not response.ok:
        raise RuntimeError(_explain(response))
    return response


def _find(obj: Any, *names: str) -> Any:
    """Primeiro valor não vazio de uma das chaves em qualquer nível do JSON."""
    if isinstance(obj, dict):
        for name in names:
            value = obj.get(name)
            if value:
                return value
        for value in obj.values():
            found = _find(value, *names)
            if found:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _find(value, *names)
            if found:
                return found
    return None


# ------------------------------------------------------------------ contas e referências

def accounts() -> list[dict[str, Any]]:
    """Contas do Google Flow conectadas no useapi.net."""
    data = _request("GET", "/accounts").json()
    rows = data if isinstance(data, list) else (data.get("accounts") if isinstance(data, dict) else None) or []
    if isinstance(data, dict) and not rows:  # formato {email: {...}}
        rows = [{"email": key, **(value if isinstance(value, dict) else {})} for key, value in data.items() if "@" in str(key)]
    return [row for row in rows if isinstance(row, dict)]


def account_email() -> str:
    """E-mail escolhido nas configurações; sem ele, a primeira conta conectada."""
    chosen = str(config().get("email") or "").strip()
    if chosen:
        return chosen
    for row in accounts():
        email = _find(row, "email")
        if email:
            return str(email)
    raise RuntimeError("Nenhuma conta do Google Flow conectada no useapi.net. Conecte uma no painel deles.")


def upload_reference(file_path: str) -> str:
    """Envia uma imagem de referência e devolve o mediaGenerationId."""
    path = Path(file_path)
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    if mime not in ("image/png", "image/jpeg", "image/webp"):
        raise RuntimeError("A referência precisa ser PNG, JPG ou WebP.")
    try:
        body = path.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"Não consegui ler a referência {path.name}.") from exc
    data = _request("POST", f"/assets/{account_email()}", timeout=(10, 120), data=body, headers={"Content-Type": mime}).json()
    media_id = _find(data, "mediaGenerationId")
    if isinstance(media_id, dict):
        media_id = media_id.get("mediaGenerationId")
    if not media_id:
        raise RuntimeError("O useapi.net não devolveu o id da imagem enviada.")
    return str(media_id)


# ------------------------------------------------------------------ download

def _download(url: str, dest: Path, default_suffix: str) -> Path:
    suffix = Path(url.split("?")[0]).suffix.lower()
    if suffix not in (".png", ".jpg", ".jpeg", ".webp", ".mp4", ".mov", ".webm"):
        suffix = default_suffix
    target = dest.with_suffix(suffix)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with requests.get(url, stream=True, timeout=(10, 300), headers={"User-Agent": USER_AGENT}) as response:
            response.raise_for_status()
            with target.open("wb") as handle:
                for chunk in response.iter_content(1024 * 256):
                    if chunk:
                        handle.write(chunk)
    except requests.RequestException as exc:
        raise RuntimeError(f"Falha ao baixar o arquivo gerado: {exc}") from exc
    if target.stat().st_size < 1000:
        target.unlink(missing_ok=True)
        raise RuntimeError("O arquivo devolvido pelo useapi.net está vazio.")
    return target


# ------------------------------------------------------------------ geração

def generate_image(prompt: str, ratio: str, dest: Path, model: str | None = None, reference_image: str | None = None) -> Path:
    """Gera UMA imagem (count=1: o padrão do serviço é 4 e gastaria créditos à toa)."""
    body: dict[str, Any] = {
        "prompt": prompt, "model": model if model in IMAGE_MODELS else image_model(), "count": 1,
        "aspectRatio": ratio if ratio in ("16:9", "9:16", "1:1", "4:3", "3:4") else "16:9",
    }
    email = str(config().get("email") or "").strip()
    if email:
        body["email"] = email
    if reference_image:
        body["reference_1"] = upload_reference(reference_image)
    data = _request("POST", "/images", timeout=(10, 240), json=body).json()
    url = _find(data, "fifeUrl")
    if not url:  # raro: a imagem existe, só falta o link
        media_id = _find(data, "mediaGenerationId")
        if isinstance(media_id, dict):
            media_id = media_id.get("mediaGenerationId")
        if media_id:
            url = _find(_request("GET", f"/assets/{media_id}").json(), "fifeUrl", "url")
    if not url:
        raise RuntimeError("O useapi.net não devolveu a imagem. Reescreva o prompt ou troque o modelo.")
    return _download(str(url), dest, ".png")


def _duration(model: str, seconds: Any) -> int:
    try:
        value = int(round(float(seconds)))
    except (TypeError, ValueError):
        value = 8
    if model.startswith("omni-flash-1.2"):
        return max(3, min(15, value))
    if model == "omni-flash":
        return min((4, 6, 8, 10), key=lambda v: abs(v - value))
    return min((4, 6, 8), key=lambda v: abs(v - value))


def generate_video(prompt: str, ratio: str, seconds: int, dest: Path, model: str | None = None,
                   on_status: Callable[[str], None] | None = None, timeout: int = VIDEO_TIMEOUT,
                   start_image: str | None = None) -> Path:
    """Gera um vídeo: cria o trabalho assíncrono e espera (em geral 1 a 3 minutos)."""
    chosen = model if model in VIDEO_MODELS else video_model()
    body: dict[str, Any] = {
        "prompt": prompt, "model": chosen, "async": True, "count": 1,
        "aspectRatio": "portrait" if ratio in ("9:16", "portrait") else "landscape",
        "duration": _duration(chosen, seconds),
    }
    email = str(config().get("email") or "").strip()
    if email:
        body["email"] = email
    if start_image:
        body["startImage"] = upload_reference(start_image)
    created = _request("POST", "/videos", timeout=(10, 90), json=body).json()
    job = _find(created, "jobid", "jobId")
    if not job:
        url = _find(created, "videoUrl")  # respondeu direto (sem job)
        if url:
            return _download(str(url), dest, ".mp4")
        raise RuntimeError("O useapi.net não devolveu o número do trabalho do vídeo.")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
        state = _request("GET", f"/jobs/{job}", timeout=(10, 60)).json()
        status = str(_find(state, "status") or "").lower()
        if on_status:
            on_status(f"useapi.net · vídeo {status or 'em andamento'}...")
        if status == "failed":
            raise RuntimeError(f"O useapi.net não conseguiu gerar o vídeo: {str(_find(state, 'error', 'failureReasons') or 'sem detalhe')[:240]}")
        if status == "completed":
            url = _find(state, "videoUrl")
            if not url:
                raise RuntimeError("O trabalho terminou, mas não veio o link do vídeo.")
            return _download(str(url), dest, ".mp4")
    raise RuntimeError("O vídeo demorou demais no useapi.net. Veja o trabalho no painel deles e tente de novo.")
