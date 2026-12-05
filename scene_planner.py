"""Planejador de cenas — divide um SRT/roteiro em cenas e gera consultas de busca.

Cada bloco do SRT vira uma cena com {início, fim, texto, palavras_chave, consultas,
descricao_visual, mídia}. Um passo de LLM gera 2–4 consultas de busca curtas (em
inglês e no idioma do vídeo) e uma descrição visual por cena.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import requests

import free_models
from scenes import parse_srt, group_cues, _scene
from styles import PACING

API = "https://generativelanguage.googleapis.com/v1beta"
IMAGE_MODEL = os.getenv("FLOW_IMAGE_MODEL", "gemini-2.5-flash-image")
TEXT_MODEL = os.getenv("GEMINI_TEXT_MODEL", "gemini-2.5-flash")


def _gemini_key() -> str:
    key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    return key


def _headers() -> dict[str, str]:
    key = _gemini_key()
    if not key:
        return {}
    return {"x-goog-api-key": key, "Content-Type": "application/json"}


def _detect_lang(texto: str) -> str:
    """Detecta idioma simples: pt se tiver palavras comuns em português, senão en."""
    t = texto.lower()
    pt_words = {"e", "de", "a", "o", "que", "do", "da", "em", "um", "para", "é", "com", "não", "na", "por", "os", "as", "se", "um"}
    hits = sum(1 for w in pt_words if f" {w} " in f" {t} ")
    return "pt" if hits >= 3 else "en"


def parse_srt_to_cenas(srt_text: str) -> list[dict[str, Any]]:
    """Converte um SRT em lista de cenas com timestamps.

    Se o texto não estiver no formato SRT (sem blocos numerados com -->),
    divide por parágrafos e atribui tempos sequenciais simulados.
    """
    texto = str(srt_text or "").strip()
    if not texto:
        return []
    if "-->" not in texto:
        paragrafos = [p.strip() for p in re.split(r"\n\s*\n", texto) if p.strip()]
        if not paragrafos:
            paragrafos = [texto]
        cenas = []
        tempo_atual = 0.0
        duracao_por_paragrafo = 6.0
        for i, para in enumerate(paragrafos):
            cenas.append({
                "id": f"cena_{i}",
                "inicio": tempo_atual,
                "fim": tempo_atual + duracao_por_paragrafo,
                "texto": para,
                "palavras_chave": [],
                "consultas": [],
                "descricao_visual": "",
                "midia": None,
                "status": "pendente",
                "provedor": None,
                "asset_id": None,
                "url_origem": None,
                "licenca": None,
                "autor": None,
            })
            tempo_atual += duracao_por_paragrafo
        return cenas
    cues = parse_srt(texto)
    cenas = []
    for i, cue in enumerate(cues):
        texto_cue = str(cue.get("text", ""))
        cenas.append({
            "id": f"cena_{i}",
            "inicio": float(cue.get("start", 0)),
            "fim": float(cue.get("end", 0)),
            "texto": texto_cue,
            "palavras_chave": [],
            "consultas": [],
            "descricao_visual": "",
            "midia": None,
            "status": "pendente",  # pendente | buscando | ok | para_conferir | erro
            "provedor": None,
            "asset_id": None,
            "url_origem": None,
            "licenca": None,
            "autor": None,
        })
    return cenas


CUES_POR_CHAMADA = 15   # blocos SRT por chamada de LLM (evita resposta truncada)
LOTES_PARALELOS = 3     # chamadas de LLM simultâneas dentro de uma cena grande
LIMITE_FALHAS = 3       # falhas seguidas até "desligar" um provedor por um tempo
PAUSA_PROVEDOR = 300.0  # segundos que o provedor fica desligado após o limite
PAUSA_SEM_CREDITO = 1800.0

# Disjuntor: se o provedor falha várias vezes seguidas, para de tentar por alguns minutos
# e usa o próximo/fallback local na hora, em vez de esperar timeout a cada lote.
_BREAKER_LOCK = threading.Lock()
_BREAKER: dict[str, dict[str, float]] = {
    "openrouter": {"falhas": 0, "ate": 0.0},
    "gemini": {"falhas": 0, "ate": 0.0},
}


def _breaker_aberto(nome: str) -> bool:
    with _BREAKER_LOCK:
        return time.time() < _BREAKER[nome]["ate"]


def _breaker_registrar(nome: str, ok: bool, pausa: float | None = None) -> None:
    with _BREAKER_LOCK:
        b = _BREAKER[nome]
        if ok:
            b["falhas"] = 0
            return
        b["falhas"] += 1
        if pausa is not None:
            b["ate"] = time.time() + pausa
        elif b["falhas"] >= LIMITE_FALHAS:
            b["ate"] = time.time() + PAUSA_PROVEDOR
            b["falhas"] = 0

_STOPWORDS = {
    "a", "o", "e", "de", "do", "da", "dos", "das", "em", "no", "na", "nos", "nas", "um", "uma", "uns", "umas",
    "para", "por", "com", "sem", "que", "se", "não", "nao", "é", "foi", "ser", "era", "são", "mais", "mas",
    "como", "ao", "aos", "à", "às", "ou", "seu", "sua", "seus", "suas", "ele", "ela", "eles", "elas", "isso",
    "esse", "essa", "este", "esta", "já", "só", "também", "então", "quando", "muito", "pelo", "pela", "até",
    "the", "an", "and", "of", "to", "in", "on", "at", "is", "was", "are", "for", "with", "that", "this",
    "it", "he", "she", "they", "his", "her", "their", "but", "or", "as", "by", "from", "be", "had", "have",
}


def _consultas_locais(texto: str, limite: int = 3) -> list[str]:
    """Consultas curtas extraídas do próprio texto (sem LLM): ignora stopwords e junta termos-chave."""
    palavras = re.findall(r"[A-Za-zÀ-ÿ0-9]+", str(texto or ""))
    uteis: list[str] = []
    for p in palavras:
        if p.lower() in _STOPWORDS or len(p) < 3:
            continue
        if p.lower() not in (u.lower() for u in uteis):
            uteis.append(p)
    if not uteis:
        return [" ".join(str(texto or "").split())[:60]] if str(texto or "").strip() else []
    consultas = [" ".join(uteis[:5])]
    if len(uteis) > 2:
        consultas.append(" ".join(uteis[:2]))
        consultas.append(" ".join(uteis[-3:]))
    vistos: list[str] = []
    for c in consultas:
        if c and c not in vistos:
            vistos.append(c)
    return vistos[:limite]


def _reparar_json_truncado(text: str) -> str | None:
    """Fecha um JSON cortado no meio (max_tokens): volta ao último valor completo e fecha colchetes/chaves."""
    stack: list[str] = []
    in_str = False
    esc = False
    ultimo_ok: tuple[int, list[str]] | None = None
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if stack:
                stack.pop()
            ultimo_ok = (i, list(stack))
    if not stack:
        return text
    if ultimo_ok is None:
        return None
    pos, restante = ultimo_ok
    return text[:pos + 1] + "".join(reversed(restante))


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    """Extrai um objeto JSON de respostas de LLM: tolera ```json, <think>, texto extra e JSON truncado."""
    text = str(raw or "").strip()
    if not text:
        return None
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I).strip()
    fence = re.search(r"```(?:json)?\s*(.*?)(?:```|$)", text, flags=re.S | re.I)
    if fence and "{" in fence.group(1):
        text = fence.group(1).strip()
    start = text.find("{")
    if start < 0:
        return None
    text = text[start:]
    text = re.sub(r",\s*([}\]])", r"\1", text)
    try:
        value, _ = json.JSONDecoder().raw_decode(text)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        pass
    reparado = _reparar_json_truncado(text)
    if reparado:
        try:
            value = json.loads(re.sub(r",\s*([}\]])", r"\1", reparado))
            return value if isinstance(value, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def _parse_json_plan(raw: str) -> dict[str, Any] | None:
    """Extrai o plano visual do texto devolvido por um provedor LLM."""
    value = _extract_json_object(raw)
    if value is None:
        return None
    queries = value.get("consultas") or value.get("queries") or []
    if isinstance(queries, str):
        queries = [queries]
    queries = [" ".join(str(q).split())[:100] for q in queries if str(q).strip()]
    keywords = value.get("palavras_chave") or value.get("keywords") or []
    if isinstance(keywords, str):
        keywords = [keywords]
    try:
        motion = max(0, min(100, int(value.get("motion_score", value.get("pontuacao_movimento", 50)))))
    except (TypeError, ValueError):
        motion = 50
    media = str(value.get("recommended_media") or value.get("tipo_midia") or "video").lower()
    media = "image" if media in ("image", "imagem", "foto", "photo") else "video"
    cue_plans = []
    raw_cues = value.get("cue_plans") or value.get("blocos") or []
    if isinstance(raw_cues, list):
        for item in raw_cues[:40]:
            if not isinstance(item, dict):
                continue
            cue_queries = item.get("consultas") or item.get("queries") or []
            if isinstance(cue_queries, str):
                cue_queries = [cue_queries]
            cue_media = str(item.get("recommended_media") or item.get("tipo_midia") or media).lower()
            cue_media = "image" if cue_media in ("image", "imagem", "foto", "photo") else "video"
            try:
                cue_motion = max(0, min(100, int(item.get("motion_score", motion))))
            except (TypeError, ValueError):
                cue_motion = motion
            cue_plans.append({
                "cue_id": str(item.get("cue_id") or item.get("id") or "")[:32],
                "consultas": [" ".join(str(q).split())[:100] for q in cue_queries if str(q).strip()][:3],
                "descricao_visual": str(item.get("descricao_visual") or item.get("visual_description") or "")[:300],
                "recommended_media": cue_media,
                "motion_score": cue_motion,
            })
    # Se o modelo só devolveu cue_plans (sem "consultas" globais), aproveita as consultas dos blocos.
    if not queries:
        for cp in cue_plans:
            for q in cp["consultas"]:
                if q not in queries:
                    queries.append(q)
    return {
        "palavras_chave": [str(x)[:50] for x in keywords[:6]],
        "consultas": queries[:4],
        "descricao_visual": str(value.get("descricao_visual") or value.get("visual_description") or "")[:400],
        "motion_score": motion,
        "recommended_media": media,
        "cue_plans": cue_plans,
    }


def _completar_cue_plans(plan: dict[str, Any], cue_texts: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Garante um cue_plan válido para cada cue: religa ids por posição e preenche faltas com consultas locais."""
    cues = list(cue_texts or [])[:40]
    if not cues:
        return plan
    planos = list(plan.get("cue_plans") or [])
    ids = [str(c.get("id") or "") for c in cues]
    por_id = {p.get("cue_id"): p for p in planos if p.get("cue_id")}
    if not any(i in por_id for i in ids) and len(planos) == len(cues):
        # O modelo usou outros ids (ex.: "1", "cue-1"); casa por ordem.
        for p, i in zip(planos, ids):
            p["cue_id"] = i
        por_id = {p["cue_id"]: p for p in planos}
    final: list[dict[str, Any]] = []
    for cue, cid in zip(cues, ids):
        p = por_id.get(cid)
        if not p or not p.get("consultas"):
            fala = str(cue.get("text") or "")
            p = {
                "cue_id": cid,
                "consultas": _consultas_locais(fala, 2),
                "descricao_visual": (p or {}).get("descricao_visual") or fala[:180],
                "recommended_media": (p or {}).get("recommended_media") or plan.get("recommended_media", "video"),
                "motion_score": (p or {}).get("motion_score", plan.get("motion_score", 50)),
            }
        final.append(p)
    plan["cue_plans"] = final
    return plan


def _openrouter_plan(prompt: str, model: str | None = None) -> dict[str, Any] | None:
    key = (os.getenv("OPENROUTER_API_KEY") or "").strip()
    if not key:
        return None
    selected_model = free_models.choose("text", preferred=model)
    free_models.record(selected_model, "text")
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "http://localhost:3000",
        "X-OpenRouter-Title": "Faceless Studio",
    }
    base_body = {
        "model": selected_model,
        "messages": [
            {"role": "system", "content": "Responda somente com JSON válido, sem markdown e sem texto extra. Não invente fatos sobre a cena."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
        "max_tokens": 6000,  # modelos "reasoning" gastam tokens pensando; 3500 truncava o JSON
    }
    motivo = "sem conteúdo"
    # Tentativa 1: response_format=json_object. Tentativa 2: sem ele (nem todo modelo free aceita).
    for tentativa, extra in enumerate(({"response_format": {"type": "json_object"}}, {})):
        response = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers=headers, json={**base_body, **extra}, timeout=(10, 40),
        )
        if response.status_code == 400 and extra:
            motivo = "modelo não aceita response_format"
            continue
        if response.status_code == 429 and tentativa == 0:
            time.sleep(2)
            motivo = "HTTP 429 (limite do modelo free)"
            continue
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and payload.get("error") and not payload.get("choices"):
            raise RuntimeError(f"OpenRouter erro: {str(payload['error'])[:150]}")
        choice = (payload.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        content = message.get("content") or ""
        if isinstance(content, list):
            content = " ".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
        if not str(content).strip():
            # Alguns modelos free devolvem a resposta só no campo de raciocínio.
            content = message.get("reasoning") or message.get("reasoning_content") or ""
        plan = _parse_json_plan(str(content))
        if plan and (plan["consultas"] or any(cp["consultas"] for cp in plan["cue_plans"])):
            return plan
        motivo = f"finish_reason={choice.get('finish_reason')}; início da resposta: {str(content).strip()[:90]!r}"
        break  # resposta recebida mas inútil: repetir só gasta tempo; segue para o próximo provedor
    raise RuntimeError(f"OpenRouter sem consultas visuais válidas ({motivo})")


def gerar_consultas_para_cena(
    texto: str,
    idioma: str = "auto",
    max_consultas: int = 4,
    contexto: str = "",
    model: str | None = None,
    cue_texts: list[dict[str, Any]] | None = None,
    usar_openrouter: bool = True,
    usar_gemini: bool = True,
    _interno: bool = False,
) -> dict[str, Any]:
    """Gera consultas para a cena e um plano visual independente para cada cue SRT.

    A cena fornece contexto, mas cada cue mantém sua fala e timestamps originais.
    Cenas com muitos cues são processadas em lotes de CUES_POR_CHAMADA para que a
    resposta do LLM não seja truncada.
    """
    if not _interno and len(cue_texts or []) > CUES_POR_CHAMADA:
        todos = list(cue_texts or [])
        partes: list[dict[str, Any]] = []
        cue_plans_total: list[dict[str, Any]] = []
        lotes = [todos[i:i + CUES_POR_CHAMADA] for i in range(0, len(todos), CUES_POR_CHAMADA)]

        def _um_lote(lote: list[dict[str, Any]]) -> dict[str, Any]:
            return gerar_consultas_para_cena(
                texto, idioma=idioma, max_consultas=max_consultas, contexto=contexto, model=model,
                cue_texts=lote, usar_openrouter=usar_openrouter, usar_gemini=usar_gemini, _interno=True,
            )

        with ThreadPoolExecutor(max_workers=max(1, min(LOTES_PARALELOS, len(lotes)))) as pool:
            partes = list(pool.map(_um_lote, lotes))  # mantém a ordem dos cues
        for parte in partes:
            cue_plans_total.extend(parte.get("cue_plans") or [])
        base = dict(next((p for p in partes if p.get("provider") != "fallback"), partes[0]))
        base["cue_plans"] = cue_plans_total
        base["lotes"] = len(partes)
        base["openrouter_quota_exhausted"] = any(p.get("openrouter_quota_exhausted") for p in partes)
        return base

    if idioma == "auto":
        idioma = _detect_lang(str(texto or "") + " " + str(contexto or ""))

    lang_instrucao = {
        "pt": "Escreva consultas em português e também em inglês para os bancos stock.",
        "en": "Write the search queries in English only.",
    }.get(idioma, "Escreva consultas em português e também em inglês.")

    contexto_curto = " ".join(str(contexto or "").split())[:2600]
    instrucao = (
        "Você é diretor de fotografia e pesquisador visual de vídeos documentais faceless. "
        "Interprete o significado exato da fala atual, usando os blocos vizinhos somente para resolver pronomes e contexto. "
        "Identifique o assunto principal, a ação que está sendo narrada e o que precisa aparecer visualmente. "
        "A cena deve ilustrar a afirmação atual, não apenas o tema amplo do vídeo nem uma palavra isolada. "
        "Evite resultados genéricos: se a fala descreve alguém comprando um carro usado à vista, não busque apenas luxo, "
        "dinheiro ou carros esportivos; procure a situação concreta descrita. "
        "Devolva APENAS um JSON válido com os campos: "
        "palavras_chave (até 6 itens), consultas (2 a 4 buscas curtas, até 6 palavras cada, com sujeitos/ações/lugares visíveis), "
        "descricao_visual (uma frase concreta), motion_score (inteiro de 0 a 100; alto quando a cena depende de movimento real), "
        "recommended_media (video ou image). "
        "Escolha vídeo para ação, deslocamento, processos em andamento e movimento; escolha imagem para conceitos, retratos, "
        "objetos, mapas, números, lugares estáticos e cenas simbólicas. Não escolha vídeo apenas para preencher. "
        f"{lang_instrucao}\n\n"
        f"CONTEXTO DO ROTEIRO: {contexto_curto or 'Não fornecido'}\n\n"
        f"TRECHO ATUAL DA CENA: {str(texto)[:1200]}\n\n"
        "BLOCOS SRT INDIVIDUAIS (cada bloco precisa de sua própria interpretação e consultas; não misture as falas):\n"
        f"{json.dumps([{'cue_id': str(c.get('id') or ''), 'inicio': c.get('start'), 'fim': c.get('end'), 'fala': str(c.get('text') or '')[:500]} for c in (cue_texts or [])[:40]], ensure_ascii=False)}\n\n"
        "Responda SOMENTE com o JSON, sem markdown, sem comentários e sem texto antes ou depois. "
        "Inclua cue_plans como uma lista com um item para CADA cue recebido. Cada item deve conter cue_id, consultas (1 a 3 buscas específicas), descricao_visual, motion_score e recommended_media. "
        "A consulta de cada cue deve corresponder àquela fala; use contexto global e vizinhos apenas para desambiguar. "
        'Formato: {"palavras_chave":["..."],"consultas":["...","..."],"descricao_visual":"...","motion_score":65,"recommended_media":"video","cue_plans":[{"cue_id":"cue-0001","consultas":["..."],"descricao_visual":"...","motion_score":70,"recommended_media":"video"}]}'
    )

    # Primeiro tenta OpenRouter. HTTP 402 sinaliza falta de créditos/limite de cobrança;
    # nesse caso o chamador pausa novas chamadas durante o restante desta busca.
    openrouter_error = "OPENROUTER_API_KEY não configurada"
    openrouter_quota_exhausted = False
    if usar_openrouter and _breaker_aberto("openrouter"):
        openrouter_error = "OpenRouter desligado por alguns minutos após falhas seguidas; usando Gemini ou termos locais."
    elif usar_openrouter:
        try:
            plan = _openrouter_plan(instrucao, model=model)
            if plan and plan.get("consultas"):
                plan["consultas"] = plan["consultas"][:max(1, min(4, max_consultas))]
                plan["provider"] = "openrouter"
                _breaker_registrar("openrouter", True)
                return _completar_cue_plans(plan, cue_texts)
            _breaker_registrar("openrouter", False)
            openrouter_error = "OPENROUTER_API_KEY não configurada" if not (os.getenv("OPENROUTER_API_KEY") or "").strip() else "OpenRouter respondeu sem consultas visuais válidas."
        except Exception as exc:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            error_text = str(exc).lower()
            # Só HTTP 402 real (ou a frase) indica falta de créditos; "402" solto no texto do erro não conta.
            openrouter_quota_exhausted = status_code == 402 or "payment required" in error_text
            _breaker_registrar("openrouter", False, PAUSA_SEM_CREDITO if openrouter_quota_exhausted else None)
            if openrouter_quota_exhausted:
                openrouter_error = "HTTP 402 Payment Required: saldo ou limite de créditos do OpenRouter insuficiente."
            else:
                openrouter_error = str(exc)[:180]
    else:
        openrouter_error = "OpenRouter pausado nesta busca após HTTP 402; usando Gemini ou termos locais."

    # Fallback: Gemini, mantendo o mesmo formato editorial.
    chave = _gemini_key()
    if chave and usar_gemini and not _breaker_aberto("gemini"):
        corpo = {
            "contents": [{"parts": [{"text": instrucao}]}],
            "generationConfig": {
                "temperature": 0.3,
                "responseMimeType": "application/json",
                "maxOutputTokens": 8192,
            },
        }
        try:
            resp = requests.post(
                f"{API}/models/{TEXT_MODEL}:generateContent",
                headers=_headers(), json=corpo, timeout=(10, 45),
            )
            if resp.ok:
                dados = resp.json()
                partes = ((dados.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                texto_saida = "".join(parte.get("text", "") for parte in partes if parte.get("text") and not parte.get("thought"))
                plan = _parse_json_plan(texto_saida)
                if plan and plan.get("consultas"):
                    plan["consultas"] = plan["consultas"][:max(1, min(4, max_consultas))]
                    plan["provider"] = "gemini"
                    plan["fallback_reason"] = openrouter_error
                    plan["openrouter_quota_exhausted"] = openrouter_quota_exhausted or not usar_openrouter
                    _breaker_registrar("gemini", True)
                    return _completar_cue_plans(plan, cue_texts)
                _breaker_registrar("gemini", False)
                openrouter_error += f" | Gemini também sem consultas válidas (início: {texto_saida.strip()[:60]!r})"
            else:
                _breaker_registrar("gemini", False, PAUSA_SEM_CREDITO if resp.status_code in (402, 429) else None)
                openrouter_error += f" | Gemini HTTP {resp.status_code}"
        except Exception as exc:
            _breaker_registrar("gemini", False)
            openrouter_error += f" | Gemini erro: {str(exc)[:80]}"

    # Último recurso: termos extraídos localmente (sem stopwords), por cena e por cue.
    consultas_cena = _consultas_locais(texto, max(1, min(4, max_consultas)))
    return {
        "palavras_chave": [w for w in re.findall(r"[A-Za-zÀ-ÿ0-9]+", str(texto)) if w.lower() not in _STOPWORDS and len(w) > 2][:6],
        "consultas": consultas_cena or [str(texto)[:80]],
        "descricao_visual": str(texto)[:160],
        "motion_score": 50,
        "recommended_media": "video",
        "cue_plans": [
            {
                "cue_id": str(cue.get("id") or ""),
                "consultas": _consultas_locais(str(cue.get("text") or ""), 2) or [str(cue.get("text") or "")[:80]],
                "descricao_visual": str(cue.get("text") or "")[:180],
                "recommended_media": "video",
                "motion_score": 50,
            }
            for cue in (cue_texts or [])[:40]
        ],
        "provider": "fallback",
        "fallback_reason": openrouter_error,
        "openrouter_quota_exhausted": openrouter_quota_exhausted or not usar_openrouter,
    }


def planejar_cenas(srt_text: str, idioma: str = "auto", max_cenas: int = 60,
                   usar_llm: bool = True, max_consultas: int = 4) -> list[dict[str, Any]]:
    """Divide um SRT em cenas e gera consultas de busca para cada uma."""
    cenas = parse_srt_to_cenas(srt_text)
    cenas = cenas[:max_cenas]
    for cena in cenas:
        if usar_llm:
            plano = gerar_consultas_para_cena(cena["texto"], idioma=idioma, max_consultas=max_consultas)
            cena["palavras_chave"] = plano.get("palavras_chave", [])
            consulta_pt = plano.get("consultas", [])
            # Garante pelo menos uma consulta em inglês se o idioma for pt
            if idioma == "pt" and len(consulta_pt) > 0:
                consulta_pt.append(cena["texto"][:60])
            cena["consultas"] = consulta_pt[:max_consultas]
            cena["descricao_visual"] = plano.get("descricao_visual", "")
        else:
            cena["consultas"] = [cena["texto"][:60]]
        cena["status"] = "pendente"
    return cenas


def agrupar_cenas_por_significado(
    srt_text: str,
    *,
    ritmo: str = "balanced",
    idioma: str = "auto",
    extra: str = "",
    max_cenas: int = 120,
    model: str | None = None,
) -> tuple[list[dict[str, Any]], bool, dict[str, Any]]:
    """Agrupa cues contíguos do SRT por assunto/ação sem alterar texto ou timestamps.

    A IA escolhe somente os limites entre cues. O servidor valida que todos os cues
    aparecem exatamente uma vez, em ordem, e respeita limites de duração/palavras.
    Se OpenRouter falhar ou devolver estrutura inválida, usa o agrupamento temporal
    tradicional; nunca inventa timestamps nem reescreve a legenda.
    """
    cues = parse_srt(str(srt_text or ""))
    language = idioma
    if language == "auto":
        language = _detect_lang(" ".join(c["text"] for c in cues[:80]))
    rule = PACING.get(ritmo, PACING.get("balanced", {"span": 15, "words": 35}))
    max_span = float(rule.get("span", 15))
    max_words = int(rule.get("words", 35))
    key = (os.getenv("OPENROUTER_API_KEY") or "").strip()
    if not key:
        scenes, capped = group_cues(cues, ritmo, language, extra, max_cenas)
        return scenes, capped, {"provider": "temporal_fallback", "reason": "OPENROUTER_API_KEY não configurada", "cues": len(cues)}

    all_groups: list[list[dict[str, Any]]] = []
    chunk_size = 60
    try:
        for offset in range(0, len(cues), chunk_size):
            chunk = cues[offset:offset + chunk_size]
            cue_rows = [
                {"indice": i, "inicio": round(float(c["start"]), 2), "fim": round(float(c["end"]), 2),
                 "fala": str(c["text"])[:260]}
                for i, c in enumerate(chunk)
            ]
            prompt = (
                "Você é editor de documentários faceless. Agrupe legendas consecutivas em CENAS VISUAIS coerentes. "
                "Uma cena deve cobrir uma única ação, situação, local ou ideia visual contínua. "
                "Mude de cena quando o assunto, a ação, o local ou o tempo mudar. "
                "Não crie uma cena para cada legenda curta; junte frases que descrevem a mesma ação. "
                "Nunca misture ações diferentes só para alongar uma cena. "
                f"Idioma do vídeo: {language}. Ritmo: {ritmo}. Duração desejada por cena: até {max_span:.1f} segundos; "
                f"alvo de até {max_words} palavras. Uma pequena exceção é aceitável para preservar uma frase completa. "
                "Responda APENAS JSON válido no formato {\"scene_ends\":[3,7,10]}. "
                "Cada número é o índice zero-based do ÚLTIMO cue de cada cena. "
                "Os limites devem ser crescentes, cobrir todos os cues e terminar exatamente no último índice. "
                "Não altere nem reescreva nenhuma legenda; você está escolhendo apenas os pontos de corte.\n\n"
                f"CUES DO SRT (índice, início/fim em segundos, fala):\n{json.dumps(cue_rows, ensure_ascii=False)}"
            )
            response = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                    "HTTP-Referer": "http://localhost:3000",
                    "X-OpenRouter-Title": "Faceless Studio - Semantic SRT Scenes",
                },
                json={
                    "model": "openrouter/free",
                    "messages": [
                        {"role": "system", "content": "Agrupe cues por continuidade visual. Responda somente JSON válido."},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.1,
                    "max_tokens": 1200,
                },
                timeout=(15, 60),
            )
            response.raise_for_status()
            payload = response.json()
            raw = (((payload.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
            if isinstance(raw, list):
                raw = " ".join(str(part.get("text") or "") for part in raw if isinstance(part, dict))
            data = _extract_json_object(str(raw))
            if data is None:
                raise ValueError("OpenRouter não devolveu JSON de agrupamento válido.")
            ends = data.get("scene_ends") or data.get("fim_cenas") or []
            if not isinstance(ends, list) or not ends:
                raise ValueError("OpenRouter não devolveu limites de cenas.")
            normalized = [int(value) for value in ends]
            if normalized != sorted(set(normalized)) or normalized[-1] != len(chunk) - 1:
                raise ValueError("Os limites não cobrem todos os cues em ordem.")
            start = 0
            chunk_groups: list[list[dict[str, Any]]] = []
            for end in normalized:
                if end < start or end >= len(chunk):
                    raise ValueError("Limite de cena fora do SRT.")
                group = chunk[start:end + 1]
                words = sum(len(str(c["text"]).split()) for c in group)
                span = float(group[-1]["end"]) - float(group[0]["start"])
                if span > max_span * 1.6 or words > max_words * 1.6:
                    raise ValueError("Agrupamento ultrapassou o limite de segurança do ritmo.")
                chunk_groups.append(group)
                start = end + 1
            if start != len(chunk):
                raise ValueError("Há legendas sem cena atribuída.")
            all_groups.extend(chunk_groups)
    except Exception as exc:
        scenes, capped = group_cues(cues, ritmo, language, extra, max_cenas)
        return scenes, capped, {
            "provider": "temporal_fallback",
            "reason": f"Agrupamento semântico indisponível: {str(exc)[:180]}",
            "cues": len(cues),
        }

    if len(all_groups) > max(1, int(max_cenas)):
        scenes, capped = group_cues(cues, ritmo, language, extra, max_cenas)
        return scenes, capped, {
            "provider": "temporal_fallback",
            "reason": "O agrupamento semântico excedeu o limite de cenas; aplicado agrupamento seguro.",
            "cues": len(cues),
        }
    scenes = [_scene(group, index + 1, language, extra) for index, group in enumerate(all_groups)]
    return scenes, False, {
        "provider": "openrouter",
        "model": "openrouter/free",
        "cues": len(cues),
        "scenes": len(scenes),
    }


def ritmo_para_duracao(ritmo: str) -> tuple[float, float]:
    """Devolve (min, max) segundos para cada ritmo de cena."""
    tabelas = {
        "ultra_rapido": (2, 4),
        "rapido": (3, 8),
        "normal": (8, 15),
        "lento": (15, 30),
        "muito_lento": (30, 60),
        "automatico": (5, 15),
    }
    return tabelas.get(ritmo, tabelas["rapido"])
