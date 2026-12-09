from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import requests
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

import ai_director
import ai_providers
import auto_queue
import channel_library
import credits
import doctor
import flow
import free_models
import groq_transcribe
import ia_scenes
import job_queue
import keys_mgr
import media_fetcher
import media_pipeline
import media_providers
import media_relevance
import motion_render
import skills
import skills_video
import storyblocks_mgr
import narration_engine as nar
import narration_proxy as nar_proxy
import providers
import project_config
import quota_tracker
import scene_planner
import styles
import useapi_client
import youtube_director
import youtube_mgr
from capcut import build_capcut_package
import capcut_draft
from capcut_draft import DRAFTS_DIR
from cost_ledger import register_cost, list_costs, total_costs
from render import build_mix_cmd, music_path, render_project
from scenes import auto_pick, group_cues, make_query, make_youtube_query, parse_srt, query_variants
from store import (
    ACTIVE_JOBS, BASE_DIR, DATA_DIR, MAX_MEDIA_MB, MUSIC_DIR, PREVIEW_DIR, Cancelled, Tracker, default_stages, ffmpeg_has_filter,
    ffmpeg_path, media_duration, now_iso, patch_state, probe_media, project_dir, read_state, run_ffmpeg, write_state,
)

APP_PASSWORD = os.getenv("APP_PASSWORD", "").strip()
try:
    MAX_SCENES = max(1, int(os.getenv("MAX_SCENES", "1000")))
except (TypeError, ValueError):
    MAX_SCENES = 1000
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "800"))
AUDIO_EXT = (".mp3", ".wav", ".m4a", ".aac", ".ogg")
MEDIA_IMG = (".jpg", ".jpeg", ".png", ".webp")
MEDIA_VID = (".mp4", ".mov", ".webm", ".m4v")

app = FastAPI(title="Faceless Cloud Studio", version="0.4.0")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


# ------------------------------------------------------------------ configurações do projeto

DEFAULT_AUDIO = {"music_id": None, "music_volume": 0.14, "narration_volume": 1.0, "ducking": True, "duck_level": "medium",
                 "fade_in": 2.0, "fade_out": 3.0, "loop": True, "normalize": False}


def _num(value: Any, lo: float, hi: float, default: float) -> float:
    try:
        return max(lo, min(hi, float(value)))
    except (TypeError, ValueError):
        return default


def normalize_settings(raw: dict[str, Any] | None, base: dict[str, Any] | None = None) -> dict[str, Any]:
    """Valida o que veio da tela e completa com os padrões."""
    raw = raw or {}
    cur = base or {}
    out: dict[str, Any] = {}
    out["ratio"] = raw.get("ratio", cur.get("ratio", "16:9"))
    if out["ratio"] not in ("16:9", "9:16", "1:1"):
        out["ratio"] = "16:9"
    out["quality"] = raw.get("quality", cur.get("quality", "720p"))
    if out["quality"] not in ("720p", "1080p"):
        out["quality"] = "720p"
    default_sources = [s["id"] for s in providers.public_sources() if s["kind"] in ("video", "image") and s["ready"] and s["id"] not in providers.OPT_IN_SOURCES]
    if "youtube_video" not in default_sources:
        default_sources.append("youtube_video")
    sources = raw.get("sources", cur.get("sources", default_sources))
    out["sources"] = [s for s in sources if s in providers.SOURCE_IDS] if isinstance(sources, list) else default_sources
    out["media_pref"] = raw.get("media_pref", cur.get("media_pref", "mixed"))
    if out["media_pref"] not in ("mixed", "video", "image"):
        out["media_pref"] = "mixed"
    out["video_percent"] = int(_num(raw.get("video_percent", cur.get("video_percent", 50)), 0, 100, 50))
    # O limite superior é fixo em 10 s; pode ser reduzido por projeto.
    out["max_video_seconds"] = int(_num(raw.get("max_video_seconds", cur.get("max_video_seconds", 10)), 1, 10, 10))
    # Força o roteador gratuito inclusive em projetos criados com configurações antigas.
    out["openrouter_model"] = "openrouter/free"
    out["openrouter_vision_model"] = "openrouter/free"
    out["semantic_scene_grouping"] = bool(raw.get("semantic_scene_grouping", cur.get("semantic_scene_grouping", True)))
    out["stock_only"] = bool(raw.get("stock_only", cur.get("stock_only", True)))
    # stock_only desativa geração artificial; fontes reais do YouTube continuam disponíveis
    # como prévias e só podem ser importadas após extração semântica e confirmação de direitos.
    # Diretor de IA: lê o roteiro, confere as prévias e decide o que fazer quando não acha.
    out["ai_director"] = bool(raw.get("ai_director", cur.get("ai_director", True)))
    out["ai_min_score"] = int(_num(raw.get("ai_min_score", cur.get("ai_min_score", 70)), 50, 95, 70))
    out["missing_action"] = raw.get("missing_action", cur.get("missing_action", "prompt"))
    if out["missing_action"] not in media_pipeline.MISSING_ACTIONS:
        out["missing_action"] = "prompt"
    out["max_generations"] = int(_num(raw.get("max_generations", cur.get("max_generations", 10)), 0, 200, 10))
    out["youtube_mode"] = raw.get("youtube_mode", cur.get("youtube_mode", "suggest"))
    if out["youtube_mode"] not in youtube_director.MODES:
        out["youtube_mode"] = "suggest"
    # Biblioteca do canal, anti-repetição, filtro de qualidade e identidade visual fixa.
    out["use_library"] = bool(raw.get("use_library", cur.get("use_library", True)))
    out["anti_repeat"] = bool(raw.get("anti_repeat", cur.get("anti_repeat", True)))
    out["anti_repeat_videos"] = int(_num(raw.get("anti_repeat_videos", cur.get("anti_repeat_videos", 5)), 1, 30, 5))
    out["quality_filter"] = bool(raw.get("quality_filter", cur.get("quality_filter", True)))
    out["visual_style"] = " ".join(str(raw.get("visual_style", cur.get("visual_style", ""))).split())[:200]
    out["visual_character"] = " ".join(str(raw.get("visual_character", cur.get("visual_character", ""))).split())[:260]
    out["per_source"] = int(_num(raw.get("per_source", cur.get("per_source", 3)), 1, 8, 3))
    # Limite global de consultas aos bancos por cena (cada fonte x consulta conta como uma).
    out["max_search_requests"] = int(_num(raw.get("max_search_requests", cur.get("max_search_requests", 12)), 1, 24, 12))
    out["pacing"] = raw.get("pacing", cur.get("pacing", "balanced"))
    if out["pacing"] not in styles.PACING:
        out["pacing"] = "balanced"
    out["search_lang"] = raw.get("search_lang", cur.get("search_lang", "auto"))
    if out["search_lang"] not in ("auto", "pt", "en"):
        out["search_lang"] = "auto"
    out["query_extra"] = " ".join(str(raw.get("query_extra", cur.get("query_extra", ""))).split())[:60]
    template = raw.get("template", cur.get("template", styles.DEFAULT_TEMPLATE))
    out["template"] = template if template in styles.TEMPLATE_INDEX else styles.DEFAULT_TEMPLATE
    out["style"] = styles.sanitize_overrides(raw["style"]) if "style" in raw else cur.get("style", {})
    audio = {**DEFAULT_AUDIO, **(cur.get("audio") or {})}
    for key, value in (raw.get("audio") or {}).items():
        if key in DEFAULT_AUDIO:
            audio[key] = value
    audio["music_volume"] = _num(audio["music_volume"], 0.0, 1.0, 0.14)
    audio["narration_volume"] = _num(audio["narration_volume"], 0.0, 2.0, 1.0)
    audio["fade_in"] = _num(audio["fade_in"], 0.0, 15.0, 2.0)
    audio["fade_out"] = _num(audio["fade_out"], 0.0, 15.0, 3.0)
    audio["ducking"] = bool(audio["ducking"])
    audio["loop"] = bool(audio["loop"])
    audio["normalize"] = bool(audio["normalize"])
    if audio["duck_level"] not in ("low", "medium", "high"):
        audio["duck_level"] = "medium"
    mid = audio.get("music_id")
    audio["music_id"] = mid if isinstance(mid, str) and mid.isalnum() else None
    out["audio"] = audio
    out["autopilot"] = bool(raw.get("autopilot", cur.get("autopilot", False)))
    out["auto_capcut"] = bool(raw.get("auto_capcut", cur.get("auto_capcut", False)))
    return out


# Rastreia URLs de mídia já usadas por projeto, para não repetir a mesma
# imagem/vídeo em múltiplas cenas.
_USED_MEDIA_URLS: dict[str, set[str]] = {}

# ------------------------------------------------------------------ busca de mídia (etapa "search")


def _scene_search_context(scenes: list[dict[str, Any]], index: int, script_context: str = "") -> str:
    """Contexto global + fala vizinha para desambiguar cada bloco do SRT."""
    parts = []
    if script_context:
        parts.append("CONTEXTO GERAL DO ROTEIRO: " + str(script_context)[:2600])
    if index > 0:
        previous = str(scenes[index - 1].get("text") or "").strip()
        if previous:
            parts.append("BLOCO IMEDIATAMENTE ANTERIOR: " + previous[:500])
    current = str(scenes[index].get("text") or "").strip()
    if current:
        parts.append("BLOCO ATUAL (prioridade máxima): " + current[:1200])
    if index + 1 < len(scenes):
        following = str(scenes[index + 1].get("text") or "").strip()
        if following:
            parts.append("BLOCO IMEDIATAMENTE SEGUINTE: " + following[:500])
    return "\n\n".join(parts)[:4200]


def _verify_scene_options(
    scene: dict[str, Any],
    options: list[dict[str, Any]],
    settings: dict[str, Any],
    context: str = "",
    disable_openrouter: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Filtra resultados por compatibilidade visual com a fala do bloco."""
    if not options:
        report = {"status": "empty", "checked": 0, "accepted": 0, "rejected": 0, "threshold": 68}
    else:
        # Miniatura não comprova o conteúdo de um vídeo. Candidatos do YouTube aguardam
        # análise temporal do vídeo inteiro e confirmação de direitos na ação de importação.
        manual_candidates = [item for item in options if item.get("preview_only")]
        verifiable_candidates = [item for item in options if not item.get("preview_only")]
        if verifiable_candidates:
            verified, report = media_relevance.verify_scene_candidates(
                scene_text=str(scene.get("text") or ""),
                visual_description=str(scene.get("visual_description") or ""),
                context=context,
                candidates=verifiable_candidates,
                model=settings.get("openrouter_vision_model") or settings.get("openrouter_model"),
                min_score=68,
                disable_openrouter=disable_openrouter,
            )
            options = verified + manual_candidates
        else:
            report = {
                "status": "manual_required" if manual_candidates else "empty",
                "checked": 0, "accepted": 0, "rejected": 0, "threshold": 68,
                "message": "O YouTube requer análise do vídeo e confirmação de direitos antes da importação." if manual_candidates else "",
            }
    scene["media_verification"] = report
    scene["rejected_media_count"] = int(report.get("rejected") or 0)
    return options, report


def _search_with_director(pid: str, T: Tracker, settings: dict[str, Any], only_ids: set[str] | None = None) -> None:
    """Busca assistida por IA; no fim monta sozinho (piloto automático) ou entrega para revisão."""
    totals = media_pipeline.run(pid, T, only_ids)

    def pick(s: dict[str, Any]) -> None:
        chosen = [sc for sc in s["scenes"] if (sc["id"] in only_ids if only_ids is not None else not sc.get("locked"))]
        auto_pick(chosen, settings["media_pref"], settings["ratio"], settings.get("video_percent", 50))
        s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
    patch_state(pid, pick)
    current = read_state(pid)["scenes"]
    gaps = sum(1 for sc in current if not media_pipeline.has_media(sc))
    waiting = sum(1 for sc in current if not media_pipeline.has_media(sc) and youtube_director.pending_suggestion(sc))
    T.update(stage="search", status="done", progress=100,
             detail=f"{totals['approved']} aprovadas pela IA · {totals['generated']} geradas · {gaps} faltando",
             log="Busca concluída.", level="warn" if gaps else "info")
    if settings["autopilot"] and not gaps:
        T.update(stage="review", status="done", detail="Escolha automática (piloto automático)", log="Piloto automático: todas as cenas têm mídia; enviando para a montagem.")
        ACTIVE_JOBS.discard(pid)
        _mark_queued_render(pid)
        enqueue_render(pid)
        return
    message = (f"{gaps} cenas sem mídia aprovada. Use o prompt de cada cena (ou Baixar prompts / Gerar faltantes), envie arquivos, ou monte assim mesmo."
               if gaps else "Cenas prontas. Revise e inicie a montagem.")
    if waiting:
        message = f"{waiting} cenas têm um trecho do YouTube esperando sua confirmação. {message}"
    T.update(stage="review", status="waiting", detail=message[:200], overall=100, message=message, log=message, level="warn" if gaps else "info")
    patch_state(pid, lambda s: s.update({"status": "ready"}))


def analyze_project(pid: str) -> None:
    """Busca opções de mídia para cada cena. No piloto automático, escolhe e já renderiza."""
    if pid in ACTIVE_JOBS:
        return
    ACTIVE_JOBS.add(pid)
    T = Tracker(pid)
    try:
        state = read_state(pid)
        settings = state["settings"]
        scenes = state["scenes"]
        # Uma cena corresponde a um único cue SRT. Não reagrupar por semântica,
        # pois isso quebraria a relação um-para-um entre fala, tempo e mídia.
        T.log(f"Sincronização individual: {len(scenes)} blocos SRT serão pesquisados nos próprios intervalos.", stage="parse")
        if not settings["sources"]:
            raise RuntimeError("Selecione pelo menos uma fonte de mídia na aba Mídia.")
        patch_state(pid, lambda s: s.update({"status": "searching", "error": None, "cancel_requested": False, "progress": 0, "message": "Buscando mídia nos bancos selecionados..."}))
        T.update(stage="search", status="running", detail=f"0 de {len(scenes)} blocos SRT", progress=0,
                 log=f"Buscando em {len(settings['sources'])} fontes para {len(scenes)} cenas.")
        if settings.get("ai_director", True):
            _search_with_director(pid, T, settings)
            return
        orientation = providers.orientation_for(settings["ratio"])
        counts: dict[str, int] = {}
        warnings: list[str] = []
        total_found = 0

        # HTTP 402 abre um disjuntor apenas durante este projeto, evitando repetir
        # chamadas sem crédito em centenas de cenas.
        openrouter_disabled = False
        # A IA recebe cada trecho junto de uma amostra do contexto geral do roteiro.
        # OpenRouter é prioritário; scene_planner usa Gemini e busca tradicional como fallback.
        script_context = ""
        if state.get("script_file"):
            try:
                script_path = project_dir(pid) / state["script_file"]
                if script_path.exists():
                    script_context = script_path.read_text(encoding="utf-8-sig", errors="replace")[:2600]
            except OSError:
                script_context = ""
        if not script_context:
            script_context = " ".join(str(sc.get("text") or "") for sc in scenes)[:2600]
        # Planejamento em lote: até 40 cenas por chamada (o planner divide em 3 chamadas paralelas), preservando cue_id e timestamps.
        if os.getenv("OPENROUTER_API_KEY", "").strip():
            batch_size = 40
            for batch_start in range(0, len(scenes), batch_size):
                T.check()
                batch = scenes[batch_start:batch_start + batch_size]
                batch_cues: list[dict[str, Any]] = []
                for local_index, scene in enumerate(batch):
                    scene_index = batch_start + local_index
                    source_cues = scene.get("source_cues") or [{
                        "id": str(scene.get("id") or f"cue-{scene_index + 1}"),
                        "start": scene.get("start", scene.get("inicio", 0)),
                        "end": scene.get("end", scene.get("fim", 0)),
                        "text": scene.get("text") or scene.get("query") or "",
                    }]
                    for cue_index, cue in enumerate(source_cues):
                        cue_id = str(cue.get("id") or f"{scene.get('id', scene_index)}-{cue_index}")
                        batch_cues.append({
                            "id": cue_id,
                            "start": cue.get("start", cue.get("inicio", 0)),
                            "end": cue.get("end", cue.get("fim", 0)),
                            "text": str(cue.get("text") or cue.get("fala") or scene.get("text") or "")[:500],
                        })
                if openrouter_disabled:
                    plan = {"provider": "fallback", "consultas": [], "motion_score": 50, "recommended_media": "video", "descricao_visual": "", "cue_plans": [], "openrouter_quota_exhausted": True, "fallback_reason": "Cota gratuita do OpenRouter esgotada nesta busca."}
                else:
                    try:
                        batch_text = " ".join(str(cue.get("text") or "") for cue in batch_cues)[:9000]
                        batch_context = _scene_search_context(scenes, batch_start, script_context)
                        plan = scene_planner.gerar_consultas_para_cena(
                            batch_text, idioma=settings.get("search_lang", "auto"), max_consultas=3,
                            contexto=batch_context, model="openrouter/free", cue_texts=batch_cues[:40],
                            usar_openrouter=True, usar_gemini=False,
                        )
                    except Exception as exc:
                        plan = {"provider": "fallback", "consultas": [], "motion_score": 50, "recommended_media": "video", "descricao_visual": "", "cue_plans": [], "fallback_reason": str(exc)[:180]}
                if plan.get("openrouter_quota_exhausted") and not openrouter_disabled:
                    openrouter_disabled = True
                    T.log("A cota gratuita do OpenRouter acabou ou a API retornou HTTP 402. Interrompi novas chamadas de IA nesta busca; as cenas restantes continuarão com consultas locais, sem trocar para provedores pagos.", "warn", stage="search")
                returned_plans = {str(item.get("cue_id") or ""): item for item in (plan.get("cue_plans") or []) if isinstance(item, dict) and str(item.get("cue_id") or "")}
                for local_index, scene in enumerate(batch):
                    scene_index = batch_start + local_index
                    source_cues = scene.get("source_cues") or [{"id": str(scene.get("id") or f"cue-{scene_index + 1}"), "text": scene.get("text") or scene.get("query") or ""}]
                    cue_plans = []
                    for cue_index, cue in enumerate(source_cues):
                        cue_id = str(cue.get("id") or f"{scene.get('id', scene_index)}-{cue_index}")
                        cue_plan = returned_plans.get(cue_id)
                        if cue_plan:
                            cue_plans.append(cue_plan)
                        else:
                            cue_text = str(cue.get("text") or cue.get("fala") or scene.get("text") or "")
                            cue_plans.append({"cue_id": cue_id, "consultas": [cue_text[:100]] if cue_text else [], "descricao_visual": cue_text[:240], "recommended_media": "video", "motion_score": 50, "fallback": True})
                    scene["cue_visual_plans"] = cue_plans
                    cue_queries = [str(query).strip() for cue_plan in cue_plans for query in (cue_plan.get("consultas") or []) if str(query).strip()]
                    queries = list(dict.fromkeys(cue_queries + [str(q).strip() for q in (plan.get("consultas") or []) if str(q).strip()]))
                    if queries:
                        scene["search_queries"] = queries[:12]
                        scene["query"] = queries[0]
                    first_plan = cue_plans[0] if cue_plans else {}
                    scene["motion_score"] = int(first_plan.get("motion_score", plan.get("motion_score", 50)))
                    scene["recommended_media"] = first_plan.get("recommended_media", plan.get("recommended_media", "video"))
                    scene["visual_description"] = first_plan.get("descricao_visual") or plan.get("descricao_visual", "")
                    scene["query_ai_provider"] = plan.get("provider", "fallback")
                if plan.get("provider") == "fallback" and not openrouter_disabled:
                    reason = str(plan.get("fallback_reason") or "modelo gratuito indisponível")[:140]
                    T.log(f"Planejamento em lote {batch_start // batch_size + 1}: {reason}. Usando termos locais.", "warn", stage="search")

        # Busca nos bancos em paralelo (antes era uma cena por vez). SEARCH_WORKERS=1 volta ao modo sequencial.
        stop_workers = threading.Event()

        def _buscar_cena(i: int, sc: dict[str, Any]):
            if stop_workers.is_set():
                return i, [], [], {}
            usage: dict[str, Any] = {}
            try:
                opts, msgs = providers.search_scene_assets(
                    sc["query"], settings["sources"], counts,
                    per=settings["per_source"], orientation=orientation,
                    pref=settings["media_pref"], project_id=pid,
                    queries=sc.get("search_queries"), smart=True,
                    max_requests=settings.get("max_search_requests", 12), usage=usage,
                )
            except Cancelled:
                raise
            except Exception as exc:  # uma cena com erro não derruba as outras 300+
                opts, msgs = [], [f"Cena {i + 1}: falha na busca ({str(exc)[:120]})."]
            return i, opts, msgs, usage

        try:
            search_workers = max(1, min(8, int(os.getenv("SEARCH_WORKERS", "4") or 4)))
        except ValueError:
            search_workers = 4
        pool = ThreadPoolExecutor(max_workers=search_workers)
        futures = [pool.submit(_buscar_cena, i, sc) for i, sc in enumerate(scenes)]
        done_count = 0
        try:
            for future in as_completed(futures):
                T.check()
                idx, options, messages, search_usage = future.result()
                scene = scenes[idx]
                done_count += 1
                keep = [o for o in scene.get("options", []) if o.get("local_file")]
                scene["search_usage"] = search_usage
                if search_usage.get("limit_reached"):
                    T.log(
                        f"Limite de buscas da cena {idx + 1} atingido: {search_usage.get('requests')}/"
                        f"{search_usage.get('limit')} consultas aos bancos.",
                        "warn", stage="search",
                    )
                local_context = _scene_search_context(scenes, idx, script_context)
                free_vision_enabled = os.getenv("OPENROUTER_FREE_VISION", "").strip().lower() in ("1", "true", "yes", "on")
                if free_vision_enabled:
                    options, media_report = _verify_scene_options(
                        scene, options, settings, local_context,
                        disable_openrouter=openrouter_disabled,
                    )
                else:
                    # Evita uma chamada multimodal por cena e reserva a cota free para planejamento em lote.
                    media_report = {
                        "status": "skipped", "checked": 0, "accepted": len(options),
                        "rejected": 0, "threshold": 68,
                        "message": "Verificação visual por IA desativada para economizar a cota gratuita.",
                    }
                if media_report.get("quota_exhausted") and not openrouter_disabled:
                    openrouter_disabled = True
                    T.log(
                        "OpenRouter retornou HTTP 402 durante a conferência visual. "
                        "Novas verificações por IA foram pausadas; as prévias restantes serão mantidas "
                        "como não verificadas, sem interromper a busca.",
                        "warn", stage="search",
                    )
                if media_report.get("status") == "verified":
                    T.log(
                        f"Conferência visual da cena {idx + 1}: {media_report.get('accepted', 0)} aprovadas; "
                        f"{media_report.get('rejected', 0)} descartadas pela IA.",
                        "info" if media_report.get("accepted") else "warn",
                        stage="search",
                    )
                elif media_report.get("status") == "unavailable" and media_report.get("message"):
                    warning = "Conferência visual não disponível: " + str(media_report["message"])[:180]
                    if warning not in warnings:
                        warnings.append(warning)
                        T.log(warning, "warn", stage="search")
                for m in messages:
                    if m not in warnings:
                        warnings.append(m)
                        T.log(m, "warn", stage="search")
                scene_options = keep + options
                # Evita reutilizar a mesma imagem/vídeo em múltiplas cenas do mesmo projeto
                seen_urls = _USED_MEDIA_URLS.setdefault(pid, set())
                unique_opts = []
                for o in scene_options:
                    u = o.get("download_url") or o.get("source_url") or ""
                    if u and u in seen_urls:
                        continue
                    seen_urls.add(u)
                    unique_opts.append(o)
                scene_options = unique_opts
                total_found += len(scene_options)

                plan_data = {
                    key: scene.get(key) for key in
                    ("query", "search_queries", "motion_score", "recommended_media", "visual_description", "query_ai_provider", "cue_visual_plans", "media_verification", "rejected_media_count", "search_usage")
                    if key in scene
                }

                def save(s: dict[str, Any], i=idx, opts=scene_options, plan=plan_data) -> None:
                    sc = s["scenes"][i]
                    sc.update(plan)
                    sc["options"] = opts
                    sc["selected"] = 0
                    sc["status"] = "found" if opts else "empty"
                    s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
                patch_state(pid, save)
                T.update(stage="search", detail=f"{done_count} de {len(scenes)} cenas", progress=int(100 * done_count / len(scenes)),
                         overall=int(100 * done_count / len(scenes)) if not settings["autopilot"] else int(30 * done_count / len(scenes)),
                         message=f"Buscando mídia: cena {done_count} de {len(scenes)}")
        finally:
            stop_workers.set()
            pool.shutdown(wait=False, cancel_futures=True)

        empty = sum(1 for s in read_state(pid)["scenes"] if not s.get("options"))
        T.update(stage="search", status="done", detail=f"{total_found} opções encontradas" + (f" · {empty} cenas sem resultado" if empty else ""),
                 log=f"Busca concluída: {total_found} opções" + (f"; {empty} cenas ficaram sem resultado" if empty else "") + ".", level="warn" if empty else "info")

        def pick(s: dict[str, Any]) -> None:
            auto_pick(s["scenes"], settings["media_pref"], settings["ratio"], settings.get("video_percent", 50))
            s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
        patch_state(pid, pick)
        if settings["autopilot"]:
            T.update(stage="review", status="done", detail="Escolha automática (piloto automático)", log="Piloto automático: escolhi a melhor opção de cada cena, sem repetir mídia.")
            ACTIVE_JOBS.discard(pid)
            # Entra na fila global em vez de renderizar aqui: com vários projetos em piloto automático,
            # todos montando ao mesmo tempo travariam o computador.
            _mark_queued_render(pid)
            enqueue_render(pid)
            return
        T.update(stage="review", status="waiting", detail="Aguardando você escolher as cenas e iniciar a montagem",
                 overall=100, message="Cenas prontas. Revise e inicie a montagem.", log="Pré-seleção feita. Revise as cenas e clique em Montar vídeo.")
        patch_state(pid, lambda s: s.update({"status": "ready"}))
    except Cancelled:
        patch_state(pid, lambda s: s.update({"status": "ready", "message": "Busca cancelada.", "cancel_requested": False}))
        T.log("Busca cancelada por você.", "warn")
    except Exception as exc:
        err = str(exc)  # copia: a variável `exc` some ao sair do except e a lambda a captura por referência
        patch_state(pid, lambda s: s.update({"status": "failed", "error": err, "message": err}))
        T.update(stage="search", status="failed", detail=err[:200], log=err[:500], level="error")
    finally:
        ACTIVE_JOBS.discard(pid)


def analyze_empty_scenes(pid: str, empty_ids: set[str]) -> None:
    """Busca mídia somente para cenas com options vazias, preservando as que já têm resultado."""
    if pid in ACTIVE_JOBS:
        return
    ACTIVE_JOBS.add(pid)
    T = Tracker(pid)
    try:
        state = read_state(pid)
        settings = state["settings"]
        scenes = [s for s in state["scenes"] if s["id"] in empty_ids]
        if not settings["sources"]:
            raise RuntimeError("Selecione pelo menos uma fonte de mídia na aba Mídia.")
        total = len(scenes)
        T.update(stage="search", status="running", detail=f"0 de {total} cenas sem mídia", progress=0,
                 log=f"Buscando apenas as {total} cenas que ficaram sem mídia.")
        if settings.get("ai_director", True):
            _search_with_director(pid, T, {**settings, "autopilot": False}, set(empty_ids))
            return
        orientation = providers.orientation_for(settings["ratio"])
        counts: dict[str, int] = {}
        total_found = 0
        for idx, scene in enumerate(scenes):
            T.check()
            search_usage: dict[str, Any] = {}
            options, messages = providers.search_scene_assets(
                scene["query"], settings["sources"], counts,
                per=settings["per_source"], orientation=orientation,
                pref=settings["media_pref"], project_id=pid,
                queries=scene.get("search_queries"), smart=True,
                max_requests=settings.get("max_search_requests", 12), usage=search_usage,
            )
            project_context = " ".join(str(item.get("text") or "") for item in state.get("scenes", []))[:2600]
            options, media_report = _verify_scene_options(scene, options, settings, project_context)
            if media_report.get("status") == "verified":
                T.log(
                    f"Conferência visual: {media_report.get('accepted', 0)} aprovadas; "
                    f"{media_report.get('rejected', 0)} descartadas.",
                    "info" if media_report.get("accepted") else "warn",
                    stage="search",
                )
            for m in messages:
                T.log(m, "warn", stage="search")
            total_found += len(options)

            def save(s: dict[str, Any], sid=scene["id"], opts=options) -> None:
                for sc in s["scenes"]:
                    if sc["id"] == sid:
                        sc["options"] = opts
                        sc["selected"] = 0
                        sc["status"] = "found" if opts else "empty"
                        sc["search_usage"] = search_usage
                        sc["media_verification"] = media_report
                        sc["rejected_media_count"] = int(media_report.get("rejected") or 0)
                        break
                s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
            patch_state(pid, save)
            T.update(stage="search", detail=f"{idx + 1} de {total} cenas", progress=int(100 * (idx + 1) / total),
                     overall=int(100 * (idx + 1) / total),
                     message=f"Buscando cenas sem mídia: {idx + 1} de {total}")
        still_empty = sum(1 for s in read_state(pid)["scenes"] if not s.get("options"))
        T.update(stage="search", status="done",
                 detail=f"{total_found} opções encontradas" + (f" · {still_empty} cenas ainda sem resultado" if still_empty else ""),
                 log=f"Busca de cenas vazias: {total_found} opções" + (f"; {still_empty} ainda sem resultado" if still_empty else " – todas preenchidas!") + ".",
                 level="warn" if still_empty else "info")
        def pick(s: dict[str, Any]) -> None:
            auto_pick(s["scenes"], settings["media_pref"], settings["ratio"], settings.get("video_percent", 50))
            s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
        patch_state(pid, pick)
        patch_state(pid, lambda s: s.update({"status": "ready"}))
    except Cancelled:
        patch_state(pid, lambda s: s.update({"status": "ready", "message": "Busca cancelada.", "cancel_requested": False}))
        T.log("Busca cancelada por você.", "warn")
    except Exception as exc:
        err = str(exc)  # copia: a variável `exc` some ao sair do except e a lambda a captura por referência
        patch_state(pid, lambda s: s.update({"status": "failed", "error": err, "message": err}))
        T.update(stage="search", status="failed", detail=err[:200], log=err[:500], level="error")
    finally:
        ACTIVE_JOBS.discard(pid)


# ------------------------------------------------------------------ fila global de render
# Render com FFmpeg é pesado: vários ao mesmo tempo travam um PC comum. Os projetos esperam numa fila
# (status "queued_render") e MAX_CONCURRENT_RENDERS trabalhadores (padrão 1) montam um de cada vez.
# Os trabalhadores são threads próprias, para não ocupar o pool que atende as rotas da API.
def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, "") or default))
    except ValueError:
        return default


MAX_CONCURRENT_RENDERS = _env_int("MAX_CONCURRENT_RENDERS", 1)
_RENDER_QUEUE: queue.Queue[str] = queue.Queue()
_RENDER_WAITING: list[str] = []
_RENDER_RUNNING: set[str] = set()
_RENDER_LOCK = threading.Lock()
_RENDER_WORKERS_STARTED = False


def run_render_job(pid: str) -> None:
    """Executado pelo trabalhador da fila quando chega a vez do projeto."""
    if pid in ACTIVE_JOBS:
        return
    ACTIVE_JOBS.add(pid)
    try:
        try:
            state = read_state(pid)
        except HTTPException:
            return  # o projeto foi apagado enquanto esperava na fila
        if state.get("cancel_requested"):
            patch_state(pid, lambda s: s.update({"status": "ready", "message": "Montagem cancelada na fila.", "cancel_requested": False}))
            Tracker(pid).log("Montagem cancelada enquanto esperava na fila.", "warn")
            return
        render_project(pid)
    finally:
        ACTIVE_JOBS.discard(pid)


def _render_worker() -> None:
    while True:
        pid = _RENDER_QUEUE.get()
        with _RENDER_LOCK:
            if pid in _RENDER_WAITING:
                _RENDER_WAITING.remove(pid)
            _RENDER_RUNNING.add(pid)
        try:
            run_render_job(pid)
        except Exception:  # um projeto com erro não pode derrubar o trabalhador e parar a fila
            logging.getLogger("uvicorn.error").exception("Falha inesperada na fila de render (projeto %s)", pid)
        finally:
            with _RENDER_LOCK:
                _RENDER_RUNNING.discard(pid)
            _RENDER_QUEUE.task_done()


def enqueue_render(pid: str) -> int:
    """Põe o projeto na fila de montagem e devolve a posição de espera (0 = já está montando)."""
    global _RENDER_WORKERS_STARTED
    with _RENDER_LOCK:
        if not _RENDER_WORKERS_STARTED:
            for n in range(MAX_CONCURRENT_RENDERS):
                threading.Thread(target=_render_worker, name=f"render-worker-{n + 1}", daemon=True).start()
            _RENDER_WORKERS_STARTED = True
        if pid in _RENDER_RUNNING:
            return 0
        if pid in _RENDER_WAITING:
            return _RENDER_WAITING.index(pid) + 1
        _RENDER_WAITING.append(pid)
        position = len(_RENDER_WAITING)
    _RENDER_QUEUE.put(pid)
    return position


def render_queue_snapshot() -> dict[str, Any]:
    with _RENDER_LOCK:
        running, waiting = sorted(_RENDER_RUNNING), list(_RENDER_WAITING)

    def describe(pid: str) -> dict[str, Any]:
        try:
            return {"id": pid, "title": read_state(pid).get("title")}
        except HTTPException:
            return {"id": pid, "title": None}
    return {"max_concurrent": MAX_CONCURRENT_RENDERS, "running": [describe(p) for p in running], "waiting": [describe(p) for p in waiting]}


def _mark_queued_render(pid: str) -> None:
    patch_state(pid, lambda s: s.update({"status": "queued_render", "progress": 0, "message": "Montagem na fila...", "error": None,
                                         "cancel_requested": False, "settings_changed_after_render": False}))


def queue_project_render(project_id: str) -> int:
    """Valida o projeto e o coloca na fila de montagem. Levanta HTTPException se não puder."""
    state = read_state(project_id)
    if project_id in ACTIVE_JOBS or state.get("status") in ("rendering", "queued_render"):
        raise HTTPException(status_code=409, detail="Este projeto já está sendo montado.")
    if state.get("status") == "searching":
        raise HTTPException(status_code=409, detail="A busca de mídia ainda está em andamento.")
    if not any(s.get("options") for s in state.get("scenes", [])):
        raise HTTPException(status_code=400, detail="Nenhuma cena tem mídia. Ajuste as fontes e busque de novo, ou envie seus próprios arquivos.")
    _mark_queued_render(project_id)
    return enqueue_render(project_id)


def recover_interrupted_projects() -> int:
    """No arranque do servidor nada está rodando. Projetos que ficaram presos em busca/montagem/CapCut
    (porque o servidor caiu ou foi reiniciado) voltam a "ready", com as escolhas mantidas, como no cancelamento."""
    busy = ("queued", "searching", "rendering", "queued_render")
    fixed = 0
    for folder in DATA_DIR.iterdir():
        if not (folder.is_dir() and re.fullmatch(r"[a-f0-9]{32}", folder.name)):
            continue
        try:
            state = read_state(folder.name)
        except Exception:
            continue
        if state.get("status") not in busy and (state.get("capcut") or {}).get("status") != "building":
            continue

        def fix(s: dict[str, Any]) -> None:
            if s.get("status") in busy:
                s["status"] = "ready"
                s["message"] = "Interrompido porque o servidor foi reiniciado. Suas escolhas foram mantidas; busque ou monte de novo."
                s["cancel_requested"] = False
                for st in s.get("stages", {}).values():
                    if st.get("status") == "running":
                        st["status"] = "pending"
            if (s.get("capcut") or {}).get("status") == "building":
                s["capcut"] = {"status": "none"}
            s["updated_at"] = now_iso()
        patch_state(folder.name, fix)
        Tracker(folder.name).log("O servidor foi reiniciado durante esta etapa; o projeto voltou ao estado anterior.", "warn")
        fixed += 1
    return fixed


def run_capcut_job(pid: str) -> None:
    if pid in ACTIVE_JOBS:
        return
    ACTIVE_JOBS.add(pid)
    T = Tracker(pid)
    try:
        build_capcut_package(pid, T)
    except Cancelled:
        patch_state(pid, lambda s: s.update({"capcut": {"status": "none"}, "cancel_requested": False}))
        T.update(stage="capcut", status="pending", log="Exportação para o CapCut cancelada.", level="warn")
    except Exception as exc:
        err = str(exc)
        patch_state(pid, lambda s: s.update({"capcut": {"status": "failed", "error": err[:300]}}))
        T.update(stage="capcut", status="failed", detail=err[:200], log=f"Falha ao montar o projeto do CapCut: {err}", level="error")
    finally:
        ACTIVE_JOBS.discard(pid)


# ------------------------------------------------------------------ modelos

class SceneUpdate(BaseModel):
    selected: int | None = None
    query: str | None = None
    locked: bool | None = None


class SceneSearchBody(BaseModel):
    query: str | None = None
    sources: list[str] | None = None


class GenerateBody(BaseModel):
    kind: str = "image"          # image | video
    prompt: str
    seconds: int = 6


class LoginBody(BaseModel):
    password: str


class FishPreviewBody(BaseModel):
    text: str
    reference_id: str | None = None
    model: str = "s2.1-pro-free"


class NarrationCreateBody(BaseModel):
    text: str
    reference_id: str | None = None
    model: str = "s2.1-pro-free"
    speed: float = 1.0
    stability: float = 0.5
    expressiveness: float = 0.5
    max_concurrent: int = 4


class KeysUpdateBody(BaseModel):
    keys: dict[str, str]


class KeyTestBody(BaseModel):
    key_id: str
    key_value: str | None = None


class YouTubeSearchBody(BaseModel):
    query: str
    per: int = 6
    orientation: str = "landscape"


class YouTubeDownloadBody(BaseModel):
    url: str
    project_id: str | None = None
    scene_id: str | None = None
    rights_confirmed: bool = False


class StoryblocksSearchBody(BaseModel):
    query: str
    media_type: str = "video"
    orientation: str = "landscape"
    per: int = 12
    project_id: str | None = None


class MediaLibrarySearchBody(BaseModel):
    query: str
    media_type: str = "image"
    sources: list[str] | None = None
    orientation: str = "landscape"
    per: int = 12
    project_id: str | None = None


class MediaYouTubeFrameBody(BaseModel):
    url: str
    script: str = ""
    query: str = ""
    rights_confirmed: bool = False
    max_seconds: int = 8
    project_id: str | None = None


class FlowGenerateBody(BaseModel):
    prompt: str
    kind: str = "image"
    ratio: str = "16:9"
    seconds: int = 6
    model: str | None = None
    reference_image: str | None = None


class FlowBatchBody(BaseModel):
    prompts: list[str]
    kind: str = "image"
    ratio: str = "16:9"
    seconds: int = 6
    model: str | None = None


# ------------------------------------------------------------------ Fila de geração do Flow

FLOW_QUEUE_DIR = DATA_DIR / "flow_queue"
FLOW_QUEUE_DIR.mkdir(parents=True, exist_ok=True)

# Quadros reais extraídos de vídeos do YouTube na Biblioteca de Mídia.
MEDIA_LIBRARY_DIR = DATA_DIR / "media_library"


def _queue_path(item_id: str) -> Path:
    return FLOW_QUEUE_DIR / f"{item_id}.json"


def _queue_list() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not FLOW_QUEUE_DIR.exists():
        return items
    for p in sorted(FLOW_QUEUE_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            items.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    return items


def _queue_save(item: dict[str, Any]) -> None:
    _queue_path(item["id"]).write_text(json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")


def _queue_remove(item_id: str) -> None:
    p = _queue_path(item_id)
    if p.exists():
        p.unlink()


@app.get("/api/flow/queue")
def flow_queue():
    return {"items": _queue_list()}


@app.post("/api/flow/queue/retry")
def flow_queue_retry(body: dict[str, Any], background_tasks: BackgroundTasks):
    """Reprocessa um item da fila que deu erro."""
    item_id = body.get("id")
    if not item_id:
        raise HTTPException(status_code=400, detail="Informe o id do item.")
    p = _queue_path(item_id)
    if not p.exists():
        raise HTTPException(status_code=404, detail="Item não encontrado na fila.")
    item = json.loads(p.read_text(encoding="utf-8"))
    if item.get("status") != "erro":
        raise HTTPException(status_code=400, detail="Somente itens com erro podem ser refeitos.")
    item["status"] = "processando"
    item["erro"] = None
    _queue_save(item)
    # BackgroundTasks tem de ser o parâmetro injetado pelo FastAPI: uma instância criada à mão
    # nunca é executada, e o item ficava preso em "processando" para sempre.
    background_tasks.add_task(_run_queue_item, item)
    return {"ok": True, "id": item_id}


def _run_queue_item(item: dict[str, Any]) -> None:
    """Executa um item da fila em background e atualiza o status."""
    try:
        prompt = item.get("prompt", "").strip()
        kind = item.get("kind", "image")
        ratio = item.get("ratio", "16:9")
        seconds = item.get("seconds", 6)
        model = item.get("model")
        reference_image = item.get("reference_image")
        if len(prompt) < 5:
            raise RuntimeError("Prompt muito curto.")
        name = f"flow_{uuid.uuid4().hex[:8]}"
        dest = flow.FLOW_GALLERY_DIR / name
        if kind == "video":
            out_file = flow.generate_video(prompt, ratio, seconds, dest, model=model)
        else:
            out_file = flow.generate_image(prompt, ratio, dest, model=model, reference_image=reference_image)
        meta_file = out_file.with_suffix(out_file.suffix + ".json")
        meta_file.write_text(json.dumps({"prompt": prompt, "kind": kind, "ratio": ratio, "model": model, "created_at": now_iso()}, ensure_ascii=False), encoding="utf-8")
        item["status"] = "concluido"
        item["filename"] = out_file.name
        item["url"] = f"/api/flow/gallery/{out_file.name}"
        item["size_mb"] = round(out_file.stat().st_size / (1024 * 1024), 2)
        item["erro"] = None
    except Exception as exc:
        item["status"] = "erro"
        item["erro"] = str(exc)[:300]
    finally:
        _queue_save(item)


# ------------------------------------------------------------------ Limpeza de fila e galeria

class QueueClearBody(BaseModel):
    status: str | None = None  # "concluido" | "erro" | None = ambos


@app.post("/api/flow/queue/clear")
def flow_queue_clear(body: QueueClearBody | None = None):
    """Remove itens da fila (concluídos, com erro ou ambos)."""
    target = (body.status or "").strip().lower() if body else ""
    removed = 0
    for p in list(FLOW_QUEUE_DIR.glob("*.json")):
        try:
            item = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            p.unlink(missing_ok=True)
            removed += 1
            continue
        if not target or item.get("status") == target:
            # Se concluiu e tem arquivo, deixa o arquivo na galeria (só remove da fila)
            p.unlink(missing_ok=True)
            removed += 1
    return {"ok": True, "removed": removed, "status": target or "todos"}


class MediaCacheClearBody(BaseModel):
    project_id: str | None = None


@app.post("/api/media/search/clear-cache")
def media_search_clear_cache(body: MediaCacheClearBody | None = None):
    """Limpa o cache de mídia já usada por projeto, permitindo reutilizar imagens em cenas diferentes."""
    pid = (body.project_id or "").strip() if body else ""
    if pid:
        removed = len(_USED_MEDIA_URLS.pop(pid, set()))
        return {"ok": True, "removed": removed, "project_id": pid}
    _USED_MEDIA_URLS.clear()
    return {"ok": True, "removed": "all", "message": "Cache de mídia usada limpo para todos os projetos"}


@app.post("/api/flow/gallery/clear")
def flow_gallery_clear():
    """Remove todos os arquivos da galeria de mídia gerada."""
    removed = 0
    for p in list(flow.FLOW_GALLERY_DIR.glob("*")):
        if p.is_file():
            p.unlink(missing_ok=True)
            removed += 1
    return {"ok": True, "removed": removed}


# ------------------------------------------------------------------ Conectar item da fila a um projeto (cena)

class QueueToProjectBody(BaseModel):
    project_id: str
    scene_id: str


@app.post("/api/flow/queue/item/{item_id}/to-project")
def flow_queue_item_to_project(item_id: str, body: QueueToProjectBody):
    """Adiciona um item concluído da fila como opção de mídia em uma cena do projeto."""
    p = _queue_path(item_id)
    if not p.exists():
        raise HTTPException(status_code=404, detail="Item não encontrado na fila.")
    item = json.loads(p.read_text(encoding="utf-8"))
    if item.get("status") != "concluido" or not item.get("filename"):
        raise HTTPException(status_code=400, detail="Somente itens concluídos podem ser adicionados ao projeto.")

    state = read_state(body.project_id)
    scene = _find_scene(state, body.scene_id)

    # Copia o arquivo da galeria para os uploads do projeto
    src = flow.FLOW_GALLERY_DIR / item["filename"]
    if not src.exists():
        raise HTTPException(status_code=404, detail="Arquivo da galeria não encontrado.")

    folder = project_dir(body.project_id)
    uploads = folder / "uploads"
    uploads.mkdir(exist_ok=True)
    dest_name = f"flow_{item['filename']}"
    dest = uploads / dest_name
    shutil.copyfile(src, dest)

    is_video = dest.suffix.lower() in (".mp4", ".mov")
    thumb_rel = f"uploads/{dest_name}"
    if is_video:
        thumb = uploads / f"{dest_name}.jpg"
        subprocess.run([ffmpeg_path(), "-y", "-ss", "0.3", "-i", str(dest), "-vf", "scale=480:-2", "-frames:v", "1", str(thumb)], capture_output=True, timeout=60)
        thumb_rel = f"uploads/{dest_name}.jpg" if thumb.exists() else thumb_rel

    info = probe_media(dest)
    option = {
        "id": dest_name, "provider": "Flow Agent", "media_type": "video" if is_video else "image",
        "download_url": "", "local_file": f"uploads/{dest_name}",
        "thumbnail": f"/api/projects/{body.project_id}/files/{thumb_rel.split('/', 1)[1]}",
        "source_url": "", "photographer": "Flow Agent",
        "license": "Gerado via Flow Agent", "width": info["width"], "height": info["height"],
        "duration": info["duration"] if is_video else None, "prompt": item.get("prompt", ""),
    }

    def fn(s: dict[str, Any]) -> None:
        sc = _find_scene(s, body.scene_id)
        sc.setdefault("options", []).insert(0, option)
        sc["selected"] = 0
        sc["status"] = "found"
        s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
    return {"scene": _find_scene(patch_state(body.project_id, fn), body.scene_id), "option": option}


@app.post("/api/flow/upload-txt-prompts")
async def flow_upload_txt_prompts(file: UploadFile = File(...)):
    """Recebe um arquivo TXT com prompts (um por linha) e devolve a lista."""
    content = await file.read()
    try:
        text = content.decode("utf-8")
    except Exception:
        raise HTTPException(status_code=400, detail="O arquivo deve ser um TXT válido (UTF-8).")
    prompts = [p.strip() for p in text.splitlines() if p.strip()]
    if not prompts:
        raise HTTPException(status_code=400, detail="O arquivo não contém prompts válidos.")
    if len(prompts) > 500:
        raise HTTPException(status_code=400, detail="Máximo de 500 prompts por arquivo.")
    return {"prompts": prompts, "total": len(prompts)}


def active_app_password() -> str:
    pwd = os.getenv("APP_PASSWORD", "").strip()
    return pwd if keys_mgr.is_active_key(pwd) else ""


def _safe_equals(a: str, b: str) -> bool:
    """Comparação em tempo constante. hmac.compare_digest com str só aceita ASCII e levanta TypeError
    (erro 500) com senha acentuada ou cookie malformado; comparar em bytes evita isso."""
    return hmac.compare_digest((a or "").encode("utf-8"), (b or "").encode("utf-8"))


def _session_token(pwd: str) -> str:
    """Valor do cookie de sessão: HMAC com segredo próprio (SESSION_SECRET, opcional) em vez do SHA-256
    puro da senha, que era o mesmo valor em qualquer instalação e permitia testar senhas offline."""
    secret = os.getenv("SESSION_SECRET", "").strip() or pwd
    return hmac.new(secret.encode("utf-8"), b"faceless-session-v1:" + pwd.encode("utf-8"), hashlib.sha256).hexdigest()


# Limite de tentativas de login por IP (em memória): MAX_LOGIN_FAILS erros em LOGIN_WINDOW_S segundos.
MAX_LOGIN_FAILS = 8
LOGIN_WINDOW_S = 300
_LOGIN_FAILS: dict[str, list[float]] = {}


def _login_blocked(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < LOGIN_WINDOW_S]
    if recent:
        _LOGIN_FAILS[ip] = recent
    else:
        _LOGIN_FAILS.pop(ip, None)
    return len(recent) >= MAX_LOGIN_FAILS


class PasswordMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        pwd = active_app_password()
        if not pwd:
            return await call_next(request)
        path = request.url.path
        if path in ("/", "/api/login", "/api/health", "/favicon.ico") or path.startswith("/static/"):
            return await call_next(request)
        token = request.cookies.get("faceless_session", "")
        expected = _session_token(pwd)
        if not _safe_equals(token, expected):
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Acesso protegido. Faça login."}, status_code=401)
            return HTMLResponse("Acesso protegido. Abra o app e faça login.", status_code=401)
        return await call_next(request)


app.add_middleware(PasswordMiddleware)


# ------------------------------------------------------------------ páginas e saúde

@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    return templates.TemplateResponse(request, "index.html", {})


@app.get("/api/health")
def health():
    flow_ready = flow.is_ready()
    return {
        "ok": True, "app": "Faceless Cloud Studio", "version": app.version, "password_enabled": bool(active_app_password()),
        "fish_audio": keys_mgr.is_active_key(os.getenv("FISH_API_KEY", "")), "flow_ai": flow_ready,
        "flow_error": None if flow_ready else flow.readiness_error(),
        "groq": groq_transcribe.has_key(),
        "ffmpeg_available": bool(shutil.which("ffmpeg")), "subtitles_available": shutil.which("ffmpeg") is not None and ffmpeg_has_filter("ass"),
        "providers": {s["id"]: s["ready"] for s in providers.public_sources()},
    }


# ------------------------------------------------------------------ chaves de API
@app.get("/api/doctor")
def system_diagnostics():
    """Verifica dependências locais sem mostrar ou transmitir segredos."""
    return doctor.run_diagnostics()


@app.get("/api/keys")
def get_keys():
    return {"keys": keys_mgr.get_all_keys_status()}


@app.post("/api/keys")
def save_keys(body: KeysUpdateBody):
    keys_mgr.save_env_keys(body.keys)
    return {"ok": True, "keys": keys_mgr.get_all_keys_status()}


@app.post("/api/keys/test")
def test_key(body: KeyTestBody):
    return keys_mgr.test_provider_key(body.key_id, body.key_value)


@app.post("/api/storyblocks/search")
def storyblocks_search_route(body: StoryblocksSearchBody):
    """Busca prévias Storyblocks sem enviar a chave secreta ao navegador."""
    query = " ".join((body.query or "").split())[:180]
    if len(query) < 2:
        raise HTTPException(status_code=400, detail="Digite pelo menos dois caracteres.")
    api_key = os.getenv("STORYBLOCKS_API_KEY", "").strip()
    api_secret = os.getenv("STORYBLOCKS_API_SECRET", "").strip()
    if not keys_mgr.is_active_key(api_key) or not keys_mgr.is_active_key(api_secret):
        raise HTTPException(status_code=400, detail="Configure API Key e Secret Key do Storyblocks em Chaves de API.")
    media_type = "image" if body.media_type == "image" else "video"
    orientation = body.orientation if body.orientation in ("landscape", "portrait", "square") else "landscape"
    per = max(1, min(24, int(body.per or 12)))
    try:
        results = storyblocks_mgr.storyblocks_search(
            query, api_key, media_type, per, orientation,
            api_secret=api_secret,
            project_id=body.project_id or "faceless-media-library",
            user_id="faceless-local-user",
        )
        return {"results": results, "total": len(results), "query": query, "media_type": media_type}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Falha na busca Storyblocks: {str(exc)[:220]}")


@app.post("/api/media/search")
def media_library_search_route(body: MediaLibrarySearchBody):
    """Busca imagens/vídeos em vários bancos de uma vez (Biblioteca de Mídia).

    O YouTube entra como fonte de vídeos candidatos; os quadros reais são
    extraídos sob demanda por ``/api/media/youtube/frame``.
    """
    query = " ".join((body.query or "").split())[:180]
    if len(query) < 2:
        raise HTTPException(status_code=400, detail="Digite pelo menos dois caracteres para pesquisar.")
    media_type = body.media_type if body.media_type in ("image", "video", "mixed") else "image"
    orientation = body.orientation if body.orientation in ("landscape", "portrait", "square") else "landscape"
    try:
        per = max(1, min(24, int(body.per or 12)))
    except (TypeError, ValueError):
        per = 12
    sources = [s for s in (body.sources or []) if s in providers.SOURCE_IDS] if body.sources else None
    if sources is not None and not sources:
        raise HTTPException(status_code=400, detail="Selecione pelo menos uma fonte de mídia.")
    try:
        results, report, search_meta = providers.search_library(
            query, sources=sources, media_type=media_type, orientation=orientation,
            per=per, project_id=body.project_id or "faceless-media-library",
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Falha na busca de mídia: {str(exc)[:240]}")
    return {
        "results": results,
        "total": len(results),
        "query": query,
        "search_query": search_meta.get("search_query") or query,
        "media_type": media_type,
        "sources": report,
        "available": [
            {"id": s["id"], "provider": s["provider"], "kind": s["kind"],
             "ready": s["ready"], "needs_key": s["needs_key"], "env": s.get("env")}
            for s in providers.public_sources()
        ],
    }


@app.post("/api/media/youtube/frame")
def media_youtube_frame_route(body: MediaYouTubeFrameBody):
    """Extrai um quadro real de um vídeo do YouTube para a Biblioteca de Mídia.

    A capa do vídeo não serve como quadro: uma IA gratuita localiza o momento que
    corresponde ao trecho do roteiro, o yt-dlp baixa apenas esse trecho e o
    FFmpeg retira um quadro do próprio material filmado. Se o OpenRouter não
    estiver disponível (sem crédito na cota gratuita), extrai um quadro real
    do meio do vídeo como fallback — ainda assim um print de filmagem, nunca miniatura.
    """
    url = (body.url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="Informe a URL do vídeo do YouTube.")
    if not body.rights_confirmed:
        raise HTTPException(status_code=403, detail="Confirme que você tem licença, permissão ou direitos para reutilizar este vídeo.")
    script = " ".join(str(body.script or body.query or "").split())[:1600]
    if len(script) < 4:
        raise HTTPException(status_code=400, detail="Descreva o trecho do roteiro que o quadro precisa representar.")

    settings: dict[str, Any] = {}
    if body.project_id:
        try:
            settings = read_state(body.project_id).get("settings") or {}
        except Exception:
            settings = {}
    model = settings.get("openrouter_vision_model") or settings.get("openrouter_model") or "openrouter/free"
    try:
        max_seconds = max(2, min(10, int(body.max_seconds or settings.get("max_video_seconds", 8))))
    except (TypeError, ValueError):
        max_seconds = 8

    openrouter_error = ""
    match = None
    try:
        match = youtube_mgr.locate_youtube_moment(url, script, model=model, max_seconds=max_seconds)
    except Exception as exc:
        openrouter_error = str(exc)[:220]

    # Se o OpenRouter não encontrou o trecho (ex.: 402 sem crédito), usa um
    # timestamp razoável do próprio vídeo: ainda um quadro real de filmagem.
    if match is None:
        source_duration = None
        try:
            source_duration = youtube_mgr._youtube_video_duration(url)
        except Exception:
            source_duration = None
        if not source_duration or source_duration <= 0:
            raise HTTPException(
                status_code=502,
                detail="A IA não conseguiu localizar o trecho no vídeo (" + openrouter_error + ") e não foi possível ler a duração do vídeo para extrair um quadro de fallback.",
            )
        # Fallback: quadro em ~30% do vídeo (evita início com logos/títulos).
        start_seconds = max(0.0, min(source_duration * 0.30, source_duration - 1.0))
        duration = min(float(max_seconds), source_duration - start_seconds, 5.0)
        if duration < 0.8:
            duration = min(5.0, source_duration - start_seconds)
            if duration < 0.8:
                start_seconds = 0.0
                duration = min(5.0, source_duration)
        match = {
            "video_id": youtube_mgr.extract_video_id(url) or "",
            "url": url,
            "video_duration": source_duration,
            "start_seconds": round(start_seconds, 3),
            "end_seconds": round(start_seconds + duration, 3),
            "duration": round(duration, 3),
            "frame_seconds": round(start_seconds + duration / 2, 3),
            "frame_offset_seconds": round(duration / 2, 3),
            "confidence": 0.0,
            "reason": "IA indisponível (" + openrouter_error + "); quadro extraído do meio do trecho como fallback.",
            "visual_summary": "Quadro de fallback extraído do próprio vídeo.",
            "model": "fallback",
            "fallback": True,
        }

    MEDIA_LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex[:12]
    clip = MEDIA_LIBRARY_DIR / f"yt_clip_{token}.mp4"
    frame = MEDIA_LIBRARY_DIR / f"yt_frame_{token}.jpg"
    ffmpeg = ffmpeg_path()
    try:
        youtube_mgr.download_youtube_clip(
            url, clip, match["start_seconds"], match["duration"], max_duration=max_seconds,
        )
        if not ffmpeg or not Path(ffmpeg).exists():
            raise RuntimeError("FFmpeg não está disponível para extrair o quadro do trecho.")
        info = probe_media(clip)
        clip_duration = float(info.get("duration") or 0)
        try:
            requested_frame_time = float(match.get("frame_offset_seconds", clip_duration / 2))
        except (TypeError, ValueError):
            requested_frame_time = clip_duration / 2
        frame_time = max(0.0, min(max(0.0, clip_duration - 0.05), requested_frame_time))
        subprocess.run(
            [str(ffmpeg), "-y", "-ss", f"{frame_time:.3f}", "-i", str(clip),
             "-vf", "scale=1280:-2", "-frames:v", "1", "-q:v", "2", str(frame)],
            capture_output=True, text=True, timeout=120, check=True,
        )
        if not frame.exists() or frame.stat().st_size < 1024:
            raise RuntimeError("O FFmpeg não conseguiu salvar o quadro do trecho escolhido.")
        return {
            "frame_url": f"/api/media/files/{frame.name}",
            "frame_file": f"media_library/{frame.name}",
            "video_url": match.get("url") or url,
            "match": match,
            "width": info.get("width"),
            "height": info.get("height"),
            "license": "Quadro extraído do vídeo; reutilize somente com autorização do detentor dos direitos.",
        }
    except HTTPException:
        raise
    except Exception as exc:
        frame.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"Falha ao extrair o quadro do vídeo: {str(exc)[:220]}")
    finally:
        clip.unlink(missing_ok=True)


@app.get("/api/media/files/{name}")
def get_media_library_file(name: str):
    p = _safe_child(MEDIA_LIBRARY_DIR, name)
    if p is None:
        raise HTTPException(status_code=404, detail="Quadro não encontrado.")
    media_type = "image/jpeg" if p.suffix.lower() in (".jpg", ".jpeg") else "image/png"
    return FileResponse(p, media_type=media_type)


@app.get("/api/openrouter/models")
def openrouter_models_route():
    """Lista modelos de texto disponíveis para a chave OpenRouter configurada."""
    key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not keys_mgr.is_active_key(key):
        raise HTTPException(status_code=400, detail="Configure OPENROUTER_API_KEY em Chaves de API.")
    try:
        response = requests.get(
            "https://openrouter.ai/api/v1/models",
            params={"output_modalities": "text", "sort": "pricing-low-to-high", "limit": 100},
            headers={"Authorization": f"Bearer {key}"},
            timeout=20,
        )
        response.raise_for_status()
        entries = response.json().get("data") or []
        models = []
        for item in entries:
            model_id = str(item.get("id") or "")
            name = str(item.get("name") or model_id)
            architecture = item.get("architecture") or {}
            modalities = architecture.get("output_modalities") or ["text"]
            if not model_id or "text" not in modalities:
                continue
            models.append({"id": model_id, "name": name, "context_length": item.get("context_length")})
        return {"models": models[:100]}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Não foi possível carregar os modelos OpenRouter: {str(exc)[:180]}")


@app.get("/api/openrouter/free-status")
def openrouter_free_status_route(force: bool = False):
    """Lista somente modelos gratuitos e o uso local por modelo/dia."""
    if not keys_mgr.is_active_key(os.getenv("OPENROUTER_API_KEY", "")):
        return {"ok": False, "models": [], "recommended": {"text": "openrouter/free", "vision": "openrouter/free"},
                "quota": {"known": False, "message": "Configure OPENROUTER_API_KEY para consultar os modelos gratuitos."}}
    try:
        return free_models.public_status(force=force)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Não foi possível consultar os modelos gratuitos: {str(exc)[:180]}")


# ------------------------------------------------------------------ YouTube
@app.post("/api/youtube/search")
def youtube_search_route(body: YouTubeSearchBody):
    results = youtube_mgr.youtube_search(body.query, per=body.per, orientation=body.orientation)
    return {"results": results}


@app.post("/api/youtube/download")
def youtube_download_route(body: YouTubeDownloadBody):
    url = body.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="Informe a URL ou link do vídeo do YouTube.")
    if not body.rights_confirmed:
        raise HTTPException(status_code=403, detail="Confirme que você tem licença, permissão ou direitos para reutilizar este vídeo.")
    if not body.project_id or not body.scene_id:
        raise HTTPException(status_code=400, detail="A extração sincronizada precisa ser iniciada dentro de uma cena do projeto.")

    state = read_state(body.project_id)
    scene = _find_scene(state, body.scene_id)
    settings = state.get("settings") or {}
    max_seconds = max(1, min(10, int(settings.get("max_video_seconds", 10))))
    video_id = youtube_mgr.extract_video_id(url)
    found = next((o for o in scene.get("options", [])
                  if o.get("yt_match") and o["yt_match"].get("video_id") == video_id), None)
    channel, cc = "YouTube", False
    if found:  # o Diretor de IA já assistiu a este vídeo: não gasta cota de novo
        match = dict(found["yt_match"])
        match["duration"] = min(float(match["duration"]), max_seconds)
        channel, cc = found.get("photographer") or channel, bool(found.get("youtube_cc"))
    else:
        scene_index = next((i for i, item in enumerate(state.get("scenes", [])) if item.get("id") == body.scene_id), 0)
        context = _scene_search_context(state.get("scenes", []), scene_index, state.get("script_text", ""))
        try:
            match = youtube_mgr.locate_youtube_moment(
                url, str(scene.get("text") or ""), model=settings.get("openrouter_vision_model"),
                max_seconds=max_seconds, context=context, visual=str(scene.get("visual_description") or ""),
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"A IA não conseguiu localizar a cena: {str(exc)[:220]}")
        try:
            info = youtube_mgr.youtube_video_info(url)
            channel, cc = info["channel"], info["cc"]
        except Exception:
            pass  # sem metadados, o crédito fica genérico

    license_text = "Importado após confirmação de autorização pelo usuário; " + (
        youtube_director.LICENSE_CC if cc else "confira os termos da fonte.")
    try:
        return youtube_director.import_clip(body.project_id, body.scene_id, match["url"], match, license_text, channel)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Falha ao recortar/importar o trecho autorizado: {str(exc)[:220]}")


def _safe_child(folder: Path, name: str) -> Path | None:
    """Resolve `name` dentro de `folder` e devolve o arquivo, ou None se escapar da pasta (path traversal).

    Em Windows (o app roda lá via INICIAR_WINDOWS.bat) um nome como "..\\..\\x" atravessa pastas,
    então não basta confiar que o roteador não aceita "/" no parâmetro.
    """
    base = folder.resolve()
    try:
        p = (base / name).resolve()
    except (OSError, ValueError):
        return None
    if base not in p.parents or not p.is_file():
        return None
    return p


@app.get("/api/youtube/file/{name}")
def get_youtube_downloaded_file(name: str):
    p = _safe_child(DATA_DIR / "youtube_downloads", name)
    if p is None:
        raise HTTPException(status_code=404, detail="Arquivo não encontrado.")
    return FileResponse(p, media_type="video/mp4")


# ------------------------------------------------------------------ Flow AI & Galeria
@app.get("/api/flow/gallery")
def get_flow_gallery():
    return {"items": flow.list_gallery_items(), "mcp_config": flow.get_mcp_config()}


@app.get("/api/flow/gallery/{name}")
def get_flow_gallery_file(name: str):
    for folder in (flow.FLOW_GALLERY_DIR, flow.MCP_OUT_DIR):
        p = _safe_child(folder, name)
        if p is not None:
            is_video = p.suffix.lower() in (".mp4", ".mov")
            return FileResponse(p, media_type="video/mp4" if is_video else "image/png")
    raise HTTPException(status_code=404, detail="Arquivo da galeria não encontrado.")


@app.post("/api/flow/generate")
def flow_generate_route(body: FlowGenerateBody, background_tasks: BackgroundTasks):
    if not flow.is_ready():
        raise HTTPException(status_code=400, detail=flow.readiness_error())
    prompt = body.prompt.strip()
    if len(prompt) < 5:
        raise HTTPException(status_code=400, detail="Digite uma descrição para a mídia.")
    kind = "video" if body.kind == "video" else "image"
    ratio = body.ratio if body.ratio in ("16:9", "9:16", "1:1") else "16:9"
    item = {
        "id": f"q_{uuid.uuid4().hex[:8]}",
        "prompt": prompt,
        "kind": kind,
        "ratio": ratio,
        "seconds": body.seconds,
        "model": body.model,
        "reference_image": body.reference_image,
        "status": "processando",
        "erro": None,
        "filename": None,
        "url": None,
        "size_mb": None,
        "created_at": now_iso(),
    }
    _queue_save(item)
    background_tasks.add_task(_run_queue_item, item)
    return {"ok": True, "id": item["id"], "status": "processando"}


# ------------------------------------------------------------------ Flow geração em lote (prompts infinitos)

class FlowBatchGenerateBody(BaseModel):
    prompts: list[str]
    kind: str = "image"
    ratio: str = "16:9"
    seconds: int = 6
    model: str | None = None


@app.post("/api/flow/batch-generate")
def flow_batch_generate_route(body: FlowBatchGenerateBody, background_tasks: BackgroundTasks):
    """Gera múltiplas imagens/vídeos em sequência. Usa a Gemini API oficial (Nano Banana/Veo),
    não automação de navegador. O Google Flow não tem API oficial pública."""
    try:
        if not flow.is_ready():
            raise HTTPException(status_code=400, detail=flow.readiness_error())
        prompts = [p.strip() for p in (body.prompts or []) if p.strip()]
        if not prompts:
            raise HTTPException(status_code=400, detail="Informe pelo menos um prompt.")
        if len(prompts) > 100:
            raise HTTPException(status_code=400, detail="Máximo de 100 prompts por lote.")
        kind = "video" if body.kind == "video" else "image"
        ratio = body.ratio if body.ratio in ("16:9", "9:16", "1:1") else "16:9"
        ids = []
        for i, prompt in enumerate(prompts):
            item = {
                "id": f"q_{uuid.uuid4().hex[:8]}",
                "prompt": prompt,
                "kind": kind,
                "ratio": ratio,
                "seconds": body.seconds,
                "model": body.model or flow.IMAGE_MODEL if kind == "image" else flow.VIDEO_MODEL,
                "reference_image": None,
                "status": "processando",
                "erro": None,
                "filename": None,
                "url": None,
                "size_mb": None,
                "created_at": now_iso(),
                "batch_index": i,
            }
            _queue_save(item)
            ids.append(item["id"])
            background_tasks.add_task(_run_queue_item, item)
        return {"ok": True, "total": len(prompts), "ids": ids, "status": "processando"}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Falha na geração em lote: {str(exc)[:220]}")


# ------------------------------------------------------------------ Flow Blocos (animação 2D por cena)

class FlowBlocksBody(BaseModel):
    script: str
    max_blocks: int = 20
    ratio: str = "16:9"
    project_id: str | None = None
    use_srt: bool = False


class FlowBlockImageBody(BaseModel):
    block_id: str
    prompt: str
    ratio: str = "16:9"
    project_id: str | None = None
    reference_image: str | None = None


FLOW_BLOCKS_DIR = DATA_DIR / "flow_blocks"
FLOW_BLOCKS_DIR.mkdir(parents=True, exist_ok=True)

FLOW_REF_DIR = DATA_DIR / "flow_references"
FLOW_REF_DIR.mkdir(parents=True, exist_ok=True)


def _blocks_dir(project_id: str | None) -> Path:
    d = FLOW_BLOCKS_DIR / (project_id or "sem_projeto")
    d.mkdir(parents=True, exist_ok=True)
    return d


@app.post("/api/flow/blocks-from-script")
def flow_blocks_from_script(body: FlowBlocksBody):
    """Divide um roteiro em blocos e sugere um prompt de imagem para cada um.
    
    Se use_srt for true e houver project_id, lê o SRT do projeto para gerar blocos
    com timestamps de timeline. Caso contrário, divide o texto do roteiro direto.
    """
    if not body.script or not body.script.strip():
        # Tenta pegar o SRT do projeto se use_srt estiver ativo
        if body.use_srt and body.project_id:
            try:
                state = read_state(body.project_id)
                srt_name = state.get("srt_file")
                if srt_name:
                    srt_path = project_dir(body.project_id) / srt_name
                    if srt_path.exists():
                        srt_text = srt_path.read_text(encoding="utf-8-sig", errors="replace")
                        blocos = flow.blocks_from_srt(srt_text, max_blocks=body.max_blocks)
                        d = _blocks_dir(body.project_id)
                        estado = {
                            "ratio": body.ratio,
                            "script": body.script,
                            "source": "srt",
                            "srt_file": srt_name,
                            "blocos": [{"id": b["id"], "texto": b["texto"], "prompt": b["prompt"],
                                        "start": b.get("start", 0), "end": b.get("end", 0),
                                        "imagem": None, "status": "pendente"} for b in blocos],
                            "criado_em": now_iso(),
                        }
                        (d / "blocos.json").write_text(json.dumps(estado, ensure_ascii=False, indent=2), encoding="utf-8")
                        return {"blocos": blocos, "total": len(blocos), "source": "srt"}
            except Exception as exc:
                raise HTTPException(status_code=500, detail=f"Não consegui ler o SRT do projeto: {exc}")
        raise HTTPException(status_code=400, detail="Cole o roteiro antes de gerar os blocos.")
    try:
        blocos = flow.generate_prompts_from_script(body.script, max_blocks=body.max_blocks)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Não consegui dividir o roteiro: {exc}")
    if body.project_id:
        d = _blocks_dir(body.project_id)
        estado = {
            "ratio": body.ratio,
            "script": body.script,
            "source": "texto",
            "blocos": [{"id": b["id"], "texto": b["texto"], "prompt": b["prompt"], "imagem": None, "status": "pendente"} for b in blocos],
            "criado_em": now_iso(),
        }
        (d / "blocos.json").write_text(json.dumps(estado, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"blocos": blocos, "total": len(blocos), "source": "texto"}


@app.post("/api/flow/generate-block-image")
def flow_generate_block_image(body: FlowBlockImageBody):
    """Gera a imagem de um bloco específico via Nano Banana (Flow AI)."""
    if not flow.is_ready():
        raise HTTPException(status_code=400, detail=flow.readiness_error())
    prompt = body.prompt.strip()
    if len(prompt) < 5:
        raise HTTPException(status_code=400, detail="O prompt do bloco está vazio.")
    ratio = body.ratio if body.ratio in ("16:9", "9:16", "1:1") else "16:9"
    name = f"block_{uuid.uuid4().hex[:8]}"
    dest = flow.FLOW_GALLERY_DIR / name
    try:
        if body.reference_image:
            out_file = flow.generate_image_with_ref(prompt, ratio, dest, body.reference_image)
        else:
            out_file = flow.generate_image(prompt, ratio, dest)
        meta_file = out_file.with_suffix(out_file.suffix + ".json")
        meta_file.write_text(json.dumps({"prompt": prompt, "kind": "image", "ratio": ratio, "block_id": body.block_id, "project_id": body.project_id, "created_at": now_iso()}, ensure_ascii=False), encoding="utf-8")
        item = {
            "filename": out_file.name,
            "url": f"/api/flow/gallery/{out_file.name}",
            "kind": "image",
            "size_mb": round(out_file.stat().st_size / (1024 * 1024), 2),
            "created_at": now_iso(),
            "prompt": prompt,
        }
        # Atualiza o estado salvo do bloco, se houver projeto
        if body.project_id:
            d = _blocks_dir(body.project_id)
            estado_path = d / "blocos.json"
            if estado_path.exists():
                try:
                    estado = json.loads(estado_path.read_text(encoding="utf-8"))
                    for b in estado.get("blocos", []):
                        if b.get("id") == body.block_id:
                            b["imagem"] = item
                            b["status"] = "concluido"
                            break
                    estado_path.write_text(json.dumps(estado, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass
        return {"ok": True, "item": item}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/flow/upload-reference")
async def flow_upload_reference(reference: UploadFile = File(...)):
    """Recebe uma imagem de referência para usar na geração de blocos (Nano Banana)."""
    suffix = Path(reference.filename or "ref.png").suffix.lower()
    if suffix not in (".png", ".jpg", ".jpeg", ".webp"):
        raise HTTPException(status_code=400, detail="Envie uma imagem PNG, JPG ou WebP como referência.")
    name = f"ref_{uuid.uuid4().hex[:8]}{suffix}"
    dest = FLOW_REF_DIR / name
    size = 0
    try:
        with dest.open("wb") as handle:
            while chunk := await reference.read(1024 * 1024):
                size += len(chunk)
                handle.write(chunk)
    finally:
        await reference.close()
    return {"ok": True, "filename": name, "path": str(dest), "url": f"/api/flow/reference/{name}", "size_mb": round(size / (1024 * 1024), 2)}


@app.get("/api/flow/reference/{name}")
def flow_get_reference(name: str):
    p = _safe_child(FLOW_REF_DIR, name)
    if p is not None:
        return FileResponse(p)
    raise HTTPException(status_code=404, detail="Imagem de referência não encontrada.")


@app.get("/api/flow/blocks/{project_id}")
def flow_get_blocks(project_id: str):
    """Devolve os blocos salvos de um projeto (com imagens geradas)."""
    d = _blocks_dir(project_id)
    estado_path = d / "blocos.json"
    if not estado_path.exists():
        return {"blocos": [], "total": 0, "ratio": "16:9"}
    try:
        estado = json.loads(estado_path.read_text(encoding="utf-8"))
        return estado
    except Exception:
        return {"blocos": [], "total": 0, "ratio": "16:9"}


@app.get("/api/flow/projects")
def flow_projects():
    """Lista projetos disponíveis para importar cenas como prompts do Flow."""
    try:
        result = []
        for folder in DATA_DIR.iterdir():
            state_file = folder / "project.json"
            if folder.is_dir() and state_file.exists():
                try:
                    d = json.loads(state_file.read_text(encoding="utf-8"))
                    scenes = d.get("scenes", [])
                    result.append({
                        "id": d.get("id"),
                        "title": d.get("title") or "Sem título",
                        "scenes": len(scenes),
                        "status": d.get("status"),
                        "created_at": d.get("created_at"),
                    })
                except Exception:
                    continue
        result.sort(key=lambda x: x.get("created_at") or "", reverse=True)
        return {"projects": result[:40]}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/flow/project/{project_id}/scenes")
def flow_project_scenes(project_id: str):
    """Devolve as cenas de um projeto para usar como prompts no Flow."""
    try:
        state = read_state(project_id)
        scenes = state.get("scenes", [])
        out = []
        for i, s in enumerate(scenes):
            out.append({
                "index": i,
                "id": s.get("id") or f"cena_{i}",
                "title": s.get("title") or f"Cena {i + 1}",
                "text": s.get("text") or "",
                "query": s.get("query") or "",
                "status": s.get("status"),
            })
        return {"scenes": out, "total": len(out)}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


class FlowBlocksSaveBody(BaseModel):
    project_id: str
    ratio: str = "16:9"
    blocos: list[dict[str, Any]]


@app.post("/api/flow/blocks/save")
def flow_blocks_save(body: FlowBlocksSaveBody):
    """Salva blocos com prompts editados para um projeto."""
    try:
        d = _blocks_dir(body.project_id)
        estado = {
            "ratio": body.ratio,
            "source": "projeto",
            "project_id": body.project_id,
            "blocos": body.blocos,
            "criado_em": now_iso(),
        }
        (d / "blocos.json").write_text(json.dumps(estado, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "total": len(body.blocos)}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/flow/mcp-config")
def get_flow_mcp_config():
    return flow.get_mcp_config()


# ------------------------------------------------------------------ Jobs (fila assíncrona)

class JobCreateBody(BaseModel):
    etapa: str
    project_id: str | None = None
    payload: dict[str, Any] | None = None


@app.post("/api/jobs")
def create_job_route(body: JobCreateBody):
    job_id = job_queue.create_job(body.etapa, project_id=body.project_id, payload=body.payload)
    return {"id": job_id, "status": "queued"}


@app.get("/api/jobs")
def list_jobs_route(project_id: str | None = None, etapa: str | None = None,
                    status: str | None = None, limit: int = 50):
    return {"jobs": job_queue.list_jobs(project_id=project_id, etapa=etapa, status=status, limit=limit)}


@app.get("/api/jobs/{job_id}")
def get_job_route(job_id: str):
    job = job_queue.read_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job não encontrado.")
    return job


# ------------------------------------------------------------------ Custos (ledger)

class CostRegisterBody(BaseModel):
    project_id: str | None = None
    etapa: str
    provedor: str
    modelo: str
    unidades: float
    custo_estimado: float
    moeda: str = "USD"
    metadata: dict[str, Any] | None = None


@app.post("/api/costs")
def register_cost_route(body: CostRegisterBody):
    record_id = register_cost(
        project_id=body.project_id, etapa=body.etapa, provedor=body.provedor,
        modelo=body.modelo, unidades=body.unidades, custo_estimado=body.custo_estimado,
        moeda=body.moeda, metadata=body.metadata,
    )
    return {"id": record_id}


@app.get("/api/costs")
def list_costs_route(project_id: str | None = None, etapa: str | None = None,
                     provedor: str | None = None, limit: int = 200):
    return {"costs": list_costs(project_id=project_id, etapa=etapa,
                                provedor=provedor, limit=limit)}


@app.get("/api/costs/total")
def total_costs_route(project_id: str | None = None):
    return total_costs(project_id=project_id)


# ------------------------------------------------------------------ Configuração do projeto (JSON)

class ConfigSaveBody(BaseModel):
    config: dict[str, Any]


@app.get("/api/config/{project_id}")
def get_config_route(project_id: str):
    return project_config.load_config(project_id)


@app.post("/api/config/{project_id}")
def save_config_route(project_id: str, body: ConfigSaveBody):
    return project_config.save_config(project_id, body.config)


@app.patch("/api/config/{project_id}")
def patch_config_route(project_id: str, patches: dict[str, Any]):
    return project_config.update_config(project_id, patches)


# ------------------------------------------------------------------ Montagem e Acabamento

class MontagemConfigBody(BaseModel):
    modo: str = "parar_se_faltar"          # parar_se_faltar | direto
    cortar_silencios: bool = True
    movimento_imagens: bool = True
    transicao: str = "fade"                # fade | cut | xfade | ...
    fade_inicio_fim: bool = True
    silencia_limiar: str = "-50dB"
    silencia_pausa_maxima: float = 0.25
    transicao_duracao: float = 0.5


@app.get("/api/montagem/{project_id}")
def get_montagem_route(project_id: str):
    """Devolve a configuração de montagem do projeto."""
    cfg = project_config.load_config(project_id)
    return {"montagem": cfg.get("montagem", project_config.DEFAULT_CONFIG["montagem"])}


@app.post("/api/montagem/{project_id}")
def save_montagem_route(project_id: str, body: MontagemConfigBody):
    """Salva a configuração de montagem do projeto."""
    return project_config.update_config(project_id, {"montagem": body.model_dump()})


@app.post("/api/projects/{project_id}/montagem/preview")
def montagem_preview(project_id: str):
    """Simula o que seria renderizado: lista cenas, silêncios detectados, tempo estimado."""
    state = read_state(project_id)
    montagem = state.get("config", {}).get("montagem", {}) if isinstance(state.get("config"), dict) else {}
    montagem = montagem or project_config.load_config(project_id).get("montagem", {})

    scenes = state.get("scenes", [])
    audio_file = state.get("audio_file")
    audio_len = 0.0
    if audio_file:
        try:
            audio_len = media_duration(project_dir(project_id) / audio_file)
        except Exception:
            audio_len = 0.0

    cortar = montagem.get("cortar_silencios", True)
    modo = montagem.get("modo", "parar_se_faltar")

    cenas_sem_media = [s for s in scenes if not s.get("options")]
    pode_render = len(cenas_sem_media) == 0 or modo == "direto"

    return {
        "project_id": project_id,
        "modo": modo,
        "cortar_silencios": cortar,
        "audio_duracao": round(audio_len, 2),
        "cenas_total": len(scenes),
        "cenas_sem_media": len(cenas_sem_media),
        "pode_render": pode_render,
        "transicao": montagem.get("transicao", "fade"),
        "fade_inicio_fim": montagem.get("fade_inicio_fim", True),
        "mensagem": "Pronto para renderizar" if pode_render else f"{len(cenas_sem_media)} cenas sem mídia. Use 'parar_se_faltar' para revisar ou 'direto' para renderizar com fallback.",
    }


# ------------------------------------------------------------------ Provedores (status)

@app.get("/api/providers")
def list_providers_route():
    """Devolve o status de cada provedor configurado."""
    return {
        "media": [p.public_meta() for p in media_providers.PROVIDERS],
        "image_gen": [p.public_meta() for p in ia_scenes.IMAGE_GEN_PROVIDERS],
        "video_gen": [p.public_meta() for p in ia_scenes.VIDEO_GEN_PROVIDERS],
        "avatar": [p.public_meta() for p in []],
        "media_fetcher": [p.public_meta() for p in media_fetcher.FETCHERS],
        "flow_agent": {
            "id": "flow_agent",
            "name": "Google Flow Agent (extensão Chrome)",
            "needs_key": False,
            "ready": bool(project_config.load_system_config().get("flow_agent", {}).get("ativo", False)),
            "url": project_config.load_system_config().get("flow_agent", {}).get("url", ""),
        },
    }


# ------------------------------------------------------------------ Flow Agent (extensão Chrome)

class FlowAgentConfigBody(BaseModel):
    ativo: bool = False
    url: str = "http://localhost:8001"


class FlowAgentImageBody(BaseModel):
    prompt: str
    aspect: str = "16:9"  # 1:1 | 16:9 | 9:16 | 4:3 | 3:4
    count: int = 1


class FlowAgentVideoBody(BaseModel):
    prompt: str
    aspect: str = "landscape"  # landscape | portrait | 16:9 | 9:16
    duration: str = "8s"  # 4s | 6s | 8s | 10s
    quality: str = "720p"  # 360p | 720p
    start_image: str | None = None


def _flow_agent_config() -> dict[str, Any]:
    """Lê a configuração do flow_agent do armazenamento do sistema."""
    try:
        return project_config.load_system_config().get("flow_agent", {
            "ativo": False, "url": "http://localhost:8001", "contas_conectadas": 0, "ultimo_status": "desconhecido"
        })
    except Exception:
        return {"ativo": False, "url": "http://localhost:8001", "contas_conectadas": 0, "ultimo_status": "desconhecido"}


@app.get("/api/flow-agent/config")
def get_flow_agent_config_route():
    """Devolve a configuração do Flow Agent."""
    return _flow_agent_config()


@app.post("/api/flow-agent/config")
def save_flow_agent_config_route(body: FlowAgentConfigBody):
    """Salva a configuração do Flow Agent (URL do servidor local)."""
    return project_config.update_system_config({"flow_agent": body.model_dump()})


@app.get("/api/flow-agent/status")
def flow_agent_status_route():
    """Diagnóstico em etapas: servidor local, sessão do Google (extensão) e créditos."""
    cfg = _flow_agent_config()
    url = cfg.get("url", "http://localhost:8001").rstrip("/")
    steps: list[dict[str, Any]] = []
    out: dict[str, Any] = {"online": False, "url": url, "contas_conectadas": 0, "creditos": None,
                           "ultimo_status": "", "detalhe": None, "etapas": steps}

    def step(ok: bool, title: str, help_text: str = "") -> bool:
        steps.append({"ok": ok, "titulo": title, "ajuda": "" if ok else help_text})
        return ok

    step(bool(cfg.get("ativo")), "Flow Agent ativado no app", "Ligue a opção 'Ativar Flow Agent' e salve.")
    try:
        r = requests.get(f"{url}/health", timeout=5)
        out["ultimo_status"] = "online" if r.ok else f"erro_http_{r.status_code}"
        if r.ok:
            out["online"] = True
            out["detalhe"] = r.json() if r.headers.get("content-type", "").startswith("application/json") else None
    except Exception as exc:
        out["ultimo_status"] = f"offline: {str(exc)[:200]}"
    if not step(out["online"], f"Servidor local respondendo em {url}",
                "Rode iniciar_flow_agent.bat e mantenha as duas janelas pretas abertas. Se ainda não instalou, rode INSTALAR_FLOW_AGENT_WINDOWS.bat."):
        return out

    detail = out["detalhe"] if isinstance(out["detalhe"], dict) else {}
    if not step(detail.get("engine", True) is not False, "Motor do Flow Agent encontrado",
                "O arquivo bin\\flow-windows.exe não foi encontrado (o antivírus pode tê-lo removido). Rode o instalador de novo."):
        return out

    accounts, credits, reason = 0, None, ""
    try:
        b = requests.get(f"{url}/api/v1/balance", timeout=25)
        if b.ok:
            data = b.json() if isinstance(b.json(), dict) else {}
            accounts = len(data.get("accounts") or [])
            credits = data.get("total_credits")
        else:
            reason = (b.text or "")[:160]
    except Exception as exc:
        reason = str(exc)[:160]
    out["contas_conectadas"], out["creditos"] = accounts, credits
    step(accounts > 0, "Conta Google do Flow conectada pela extensão" + (f" ({accounts})" if accounts else ""),
         "No Chrome, instale a extensão (pasta flow-agent-main\\flow-extension), abra https://labs.google/fx/tools/flow "
         "logado e deixe a janela 'bridge' aberta." + (f" Detalhe: {reason}" if reason else ""))
    if accounts:
        out["ultimo_status"] = "pronto"
    try:
        project_config.update_system_config({"flow_agent": {"contas_conectadas": accounts, "ultimo_status": out["ultimo_status"]}})
    except Exception:
        pass
    return out


@app.post("/api/flow-agent/image")
def flow_agent_image_route(body: FlowAgentImageBody):
    """Gera imagem via Flow Agent (servidor local com extensão Chrome)."""
    cfg = _flow_agent_config()
    if not cfg.get("ativo"):
        raise HTTPException(status_code=400, detail="Flow Agent não está ativado. Configure em Chaves de API.")
    url = cfg.get("url", "http://localhost:8001").rstrip("/")
    try:
        r = requests.post(f"{url}/api/v1/image", json={
            "prompt": body.prompt,
            "aspect": body.aspect,
            "count": body.count,
        }, timeout=300)
        if not r.ok:
            raise HTTPException(status_code=r.status_code, detail=f"Flow Agent erro {r.status_code}: {r.text[:200]}")
        return r.json()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Falha ao gerar imagem pelo Flow Agent: {str(exc)[:200]}")


@app.post("/api/flow-agent/video")
def flow_agent_video_route(body: FlowAgentVideoBody):
    """Gera vídeo via Flow Agent (servidor local com extensão Chrome)."""
    cfg = _flow_agent_config()
    if not cfg.get("ativo"):
        raise HTTPException(status_code=400, detail="Flow Agent não está ativado. Configure em Chaves de API.")
    url = cfg.get("url", "http://localhost:8001").rstrip("/")
    try:
        payload = {
            "prompt": body.prompt,
            "aspect": body.aspect,
            "duration": body.duration,
            "quality": body.quality,
        }
        if body.start_image:
            payload["start_image"] = body.start_image
        r = requests.post(f"{url}/api/v1/video", json=payload, timeout=1800)
        if not r.ok:
            raise HTTPException(status_code=r.status_code, detail=f"Flow Agent erro {r.status_code}: {r.text[:200]}")
        return r.json()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Falha ao gerar vídeo pelo Flow Agent: {str(exc)[:200]}")


# ------------------------------------------------------------------ vozes salvas
@app.get("/api/fish/saved-voices")
def get_saved_voices():
    return {"voices": nar.saved_fish_voices()}


@app.post("/api/login")
def login(body: LoginBody, request: Request):
    pwd = active_app_password()
    if not pwd:
        return {"ok": True, "message": "Proteção por senha não está ativada."}
    ip = request.client.host if request.client else "?"
    if _login_blocked(ip):
        raise HTTPException(status_code=429, detail="Muitas tentativas. Aguarde alguns minutos e tente de novo.")
    if not _safe_equals(body.password, pwd):
        _LOGIN_FAILS.setdefault(ip, []).append(time.time())
        raise HTTPException(status_code=401, detail="Senha incorreta.")
    _LOGIN_FAILS.pop(ip, None)
    token = _session_token(pwd)
    # Atrás de proxy (Replit, nginx) o esquema visto pelo app é http; o proxy informa o original.
    https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"
    response = JSONResponse({"ok": True})
    response.set_cookie("faceless_session", token, httponly=True, secure=https, samesite="lax", max_age=60 * 60 * 24 * 14)
    return response


@app.post("/api/logout")
def logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie("faceless_session")
    return response


@app.get("/api/catalog")
def catalog():
    return {
        "sources": providers.public_sources(), "external_sources": providers.public_external_sources(), "templates": styles.public_templates(), "fonts": styles.FONT_CHOICES,
        "pacing": {k: v["label"] for k, v in styles.PACING.items()},
        "motions": {k: {"label": v["label"], "hint": v.get("hint", "")} for k, v in styles.MOTIONS.items()},
        "transitions": {k: {"label": v["label"], "mode": v.get("mode", "cut")} for k, v in styles.TRANSITIONS.items()},
        "effects": {k: {"label": v["label"], "hint": v.get("hint", "")} for k, v in styles.EFFECTS.items()},
        "cta_styles": {k: {"label": v.get("label", k.title()), "palette": v} for k, v in styles.CTA_STYLES.items()},
        "cta_texts": {k: {"main": v[0], "sub": v[1]} for k, v in styles.CTA_TEXTS.items()},
        "stages": [{"key": k, "label": label} for k, label in __import__("store").STAGES],
        "flow": {"ready": flow.is_ready(), "image_model": flow.IMAGE_MODEL, "video_model": flow.VIDEO_MODEL},
        "ai": ai_providers.status(),
        "groq": {
            "ready": groq_transcribe.has_key(), "models": groq_transcribe.MODELS,
            "languages": groq_transcribe.LANGUAGES, "guidance": groq_transcribe.guidance(),
            "max_upload_mb": round(groq_transcribe.MAX_UPLOAD / 1024 / 1024, 1),
            "max_active": groq_transcribe.MAX_ACTIVE_JOBS,
        },
    }


@app.get("/api/flow/models")
def flow_models():
    try:
        return {"models": flow.list_models(), "image_model": flow.IMAGE_MODEL, "video_model": flow.VIDEO_MODEL}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# =========================================================================
# Funções do Flow-MCP (Cast, Frames, Shots, Voz, Estilo, Corte, Legendas)
# =========================================================================

class FlowCharacterBody(BaseModel):
    description: str
    image_file: str | None = None
    voice: str | None = None


class FlowCharacterEditBody(BaseModel):
    name: str
    look: str | None = None


class FlowTechniqueApplyBody(BaseModel):
    subject: str = ""


class FlowFramesBody(BaseModel):
    scenes: list[dict[str, Any]]
    ratio: str = "16:9"
    match_previous: bool = False
    model: str | None = None


class FlowNarrateBody(BaseModel):
    text: str
    voice: str = "kokoro_heart"
    speed: float = 1.0
    style: str | None = None


class FlowRestyleBody(BaseModel):
    video_file: str
    edit_prompt: str


class FlowContinueBody(BaseModel):
    video_file: str
    continue_prompt: str
    seconds: int = 6


class FlowAssembleBody(BaseModel):
    files: list[str]
    music_file: str | None = None
    voiceover_file: str | None = None
    clips_volume: float = 0.3


class FlowCaptionsBody(BaseModel):
    video_file: str
    srt_file: str | None = None
    language: str = "pt-BR"
    style: str = "Bold pop"
    position: str = "bottom"
    size: int = 4
    highlight_color: str = "#ffff00"


class FlowTranscribeBody(BaseModel):
    file_path: str


class FlowMCPGenerateBody(BaseModel):
    prompt: str
    kind: str = "image"
    model: str | None = None
    aspect: str = "16:9"
    duration: int = 6
    resolution: str = "720p"
    variants: int = 1
    first_frame: str | None = None
    last_frame: str | None = None
    reference_images: list[str] | None = None
    max_credits: int = 25
    chain_previous: bool = False


@app.get("/api/flow/characters")
def flow_characters():
    try:
        return {"characters": flow.list_characters()}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/flow/character")
def flow_create_character(body: FlowCharacterBody):
    try:
        return flow.create_character(body.description, body.image_file, body.voice)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/flow/character/{name}/edit")
def flow_edit_character(name: str, body: FlowCharacterEditBody):
    try:
        return flow.edit_character(name, body.look)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/flow/character/{name}")
def flow_delete_character(name: str):
    try:
        return flow.delete_character(name)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/flow/techniques")
def flow_techniques():
    return {"techniques": flow.list_techniques()}


@app.post("/api/flow/technique/{technique_id}/apply")
def flow_apply_technique(technique_id: str, body: FlowTechniqueApplyBody):
    try:
        return flow.apply_technique(technique_id, body.subject)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/flow/frames")
def flow_frames(body: FlowFramesBody, background_tasks: BackgroundTasks):
    try:
        results = flow.generate_frames(body.scenes, body.ratio, body.match_previous, body.model)
        return {"results": results}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/flow/voices")
def flow_voices():
    try:
        return {"voices": flow.list_voices()}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/flow/narrate")
def flow_narrate(body: FlowNarrateBody):
    try:
        dest = DATA_DIR / "flow_narrations" / f"narration_{uuid.uuid4().hex[:8]}.mp3"
        out = flow.narrate(body.text, body.voice, body.speed, body.style, dest)
        return {
            "ok": True,
            "filename": out.name,
            "url": f"/api/flow/narration/{out.name}",
            "size_mb": round(out.stat().st_size / (1024 * 1024), 2),
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/flow/restyle")
def flow_restyle_route(body: FlowRestyleBody):
    try:
        out = flow.restyle_video(body.video_file, body.edit_prompt)
        return {
            "ok": True,
            "filename": out.name,
            "url": f"/api/flow/gallery/{out.name}",
            "size_mb": round(out.stat().st_size / (1024 * 1024), 2),
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/flow/continue")
def flow_continue_route(body: FlowContinueBody):
    try:
        out = flow.continue_video(body.video_file, body.continue_prompt, body.seconds)
        return {
            "ok": True,
            "filename": out.name,
            "url": f"/api/flow/gallery/{out.name}",
            "size_mb": round(out.stat().st_size / (1024 * 1024), 2),
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/flow/assemble")
def flow_assemble_route(body: FlowAssembleBody):
    try:
        out = flow.assemble_video(body.files, body.music_file, body.voiceover_file, body.clips_volume)
        return {
            "ok": True,
            "filename": out.name,
            "url": f"/api/flow/gallery/{out.name}",
            "size_mb": round(out.stat().st_size / (1024 * 1024), 2),
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/flow/captions")
def flow_captions_route(body: FlowCaptionsBody):
    try:
        out = flow.burn_captions(
            body.video_file, body.srt_file, body.language, body.style,
            body.position, body.size, body.highlight_color,
        )
        return {
            "ok": True,
            "filename": out.name,
            "url": f"/api/flow/gallery/{out.name}",
            "size_mb": round(out.stat().st_size / (1024 * 1024), 2),
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/flow/transcribe")
def flow_transcribe_route(body: FlowTranscribeBody):
    try:
        return flow.transcribe_file(body.file_path)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/flow/mcp/status")
def flow_mcp_status():
    try:
        return {"available": flow.mcp_available(), "status": flow.mcp_status() if flow.mcp_available() else None}
    except Exception as exc:
        return {"available": False, "error": str(exc)[:220]}


@app.post("/api/flow/mcp/generate")
def flow_mcp_generate(body: FlowMCPGenerateBody):
    if not flow.mcp_available():
        raise HTTPException(status_code=400, detail="O servidor flow-mcp não está rodando localmente (npm run studio).")
    try:
        return flow_mcp_client.mcp_generate(
            body.prompt, body.kind, body.model, body.aspect, body.duration,
            body.resolution, body.variants, body.first_frame, body.last_frame,
            body.reference_images, body.max_credits, body.chain_previous,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/flow/narration/{name}")
def flow_get_narration(name: str):
    from starlette.responses import FileResponse
    p = DATA_DIR / "flow_narrations" / name
    if not p.is_file():
        raise HTTPException(status_code=404, detail="Narração não encontrada.")
    return FileResponse(p, media_type="audio/mpeg")


# ------------------------------------------------------------------ Skills de Roteiro

class SkillGenerateBody(BaseModel):
    skill_id: str
    topic: str
    language: str = "pt-BR"
    char_count: int | None = None


@app.get("/api/skills")
def list_skills():
    """Lista todas as skills de roteiro disponíveis."""
    try:
        skills_list = skills.load_skills()
        return {
            "skills": [
                {
                    "id": s["id"],
                    "name": s["name"],
                    "description": s["description"],
                    "category": s["category"],
                    "has_method": s["has_method"],
                    "script_template": s["script_template"],
                }
                for s in skills_list
            ],
            "total": len(skills_list),
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/skills/{skill_id}")
def get_skill(skill_id: str):
    """Devolve os detalhes de uma skill específica."""
    skill = skills.get_skill(skill_id)
    if not skill:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' não encontrada.")
    return skill


@app.post("/api/skills/generate")
def generate_skill_script(body: SkillGenerateBody):
    """Gera um roteiro usando uma skill selecionada."""
    try:
        result = skills.generate_narration_from_skill(
            skill_id=body.skill_id,
            topic=body.topic,
            language=body.language,
            char_count=body.char_count,
        )
        if "error" in result:
            raise HTTPException(status_code=400, detail=result["error"])
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ------------------------------------------------------------------ Skills de Roteiro como Estilos de Vídeo

class SkillStyleBody(BaseModel):
    skill_id: str


@app.get("/api/skills-video")
def list_skills_video():
    """Lista todas as skills disponíveis como estilos de vídeo para edição."""
    try:
        estilos_list = skills_video.load_skills_estilo()
        return {
            "skills": [
                {
                    "id": s["id"],
                    "name": s["name"],
                    "descricao": s["descricao"],
                    "categoria": s["categoria"],
                    "pasta": s["pasta"],
                    "estilo": s["estilo"],
                    "tem_metodo": s["tem_metodo"],
                    "tem_roteiro": s["tem_roteiro"],
                }
                for s in estilos_list
            ],
            "total": len(estilos_list),
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/skills-video/{skill_id}")
def get_skill_video(skill_id: str):
    """Devolve o estilo de vídeo de uma skill específica."""
    estilo = skills_video.get_estilo_skill(skill_id)
    if not estilo:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' não encontrada.")
    return estilo


class ApplySkillStyleBody(BaseModel):
    skill_id: str
    project_id: str | None = None


@app.post("/api/skills-video/apply")
def apply_skill_style(body: ApplySkillStyleBody):
    """Aplica o estilo de vídeo de uma skill no projeto aberto.

    Sem projeto aberto, salva o estilo como padrão do estúdio, para que os
    próximos projetos já comecem com ele.
    """
    estilo = skills_video.get_estilo_skill(body.skill_id)
    if not estilo:
        raise HTTPException(status_code=404, detail=f"Skill '{body.skill_id}' não encontrada.")
    overrides = styles.sanitize_overrides(estilo.get("estilo") or {})
    nome = estilo.get("name") or body.skill_id

    project_id = (body.project_id or "").strip()
    if project_id:
        state = read_state(project_id)
        if project_id in ACTIVE_JOBS or state.get("status") in ("rendering", "searching", "queued_render"):
            raise HTTPException(status_code=409, detail="Aguarde o robô terminar para mudar o estilo.")

        def fn(s: dict[str, Any]) -> None:
            settings = s.setdefault("settings", {})
            settings["style"] = {**(settings.get("style") or {}), **overrides}

        patch_state(project_id, fn)
        return {
            "ok": True, "skill_id": body.skill_id, "skill_name": nome,
            "estilo": overrides, "applied_to": "project", "project_id": project_id,
        }

    project_config.update_system_config({"estilo_video_padrao": overrides})
    return {
        "ok": True, "skill_id": body.skill_id, "skill_name": nome,
        "estilo": overrides, "applied_to": "default",
    }


# ------------------------------------------------------------------ narração (Fish Audio)

@app.get("/api/fish/voices")
def list_fish_voices():
    if not os.getenv("FISH_API_KEY", "").strip():
        raise HTTPException(status_code=400, detail="Configure FISH_API_KEY no arquivo .env (aba Chaves de API).")
    try:
        return {"voices": nar.fish_voice_models(providers.provider_key("FISH_API_KEY", "Fish Audio"))}
    except requests.HTTPError as exc:
        detail = exc.response.text[:500] if exc.response is not None else str(exc)
        raise HTTPException(status_code=502, detail=f"Não foi possível listar suas vozes Fish Audio: {detail}")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Falha ao consultar vozes Fish Audio: {exc}")


@app.post("/api/fish/preview")
def fish_voice_preview(body: FishPreviewBody):
    if not os.getenv("FISH_API_KEY", "").strip():
        raise HTTPException(status_code=400, detail="Configure FISH_API_KEY no arquivo .env (aba Chaves de API).")
    text = body.text.strip()[:900]
    if not text:
        raise HTTPException(status_code=400, detail="Digite uma frase curta para testar a voz.")
    try:
        content = nar.fish_tts_bytes(text, body.reference_id.strip() if body.reference_id else None, body.model, providers.provider_key("FISH_API_KEY", "Fish Audio"))
        return Response(content=content, media_type="audio/mpeg", headers={"Cache-Control": "no-store", "Content-Disposition": 'inline; filename="fish-preview.mp3"'})
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@app.post("/api/narrations")
def create_narration(body: NarrationCreateBody, background_tasks: BackgroundTasks):
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Cole o roteiro antes de gerar a narração.")
    if len(text) > 100000:
        raise HTTPException(status_code=413, detail="O roteiro excede 100.000 caracteres nesta versão.")
    if not os.getenv("FISH_API_KEY", "").strip():
        raise HTTPException(status_code=400, detail="Configure FISH_API_KEY no arquivo .env (aba Chaves de API).")
    model = body.model if body.model in {"s2.1-pro-free", "s2.1-pro", "s2-pro"} else "s2.1-pro-free"
    speed = max(0.5, min(2.0, body.speed))
    stability = max(0.0, min(1.0, body.stability))
    expressiveness = max(0.0, min(1.0, body.expressiveness))
    max_concurrent = max(1, min(8, body.max_concurrent))
    result = nar.create_job(
        text=text,
        reference_id=body.reference_id,
        model=model,
        speed=speed,
        stability=stability,
        expressiveness=expressiveness,
        max_concurrent=max_concurrent,
    )
    background_tasks.add_task(nar._run_generation, result["id"])
    return result


@app.get("/api/narrations/{job_id}")
def get_narration(job_id: str):
    return nar.get_job(job_id)


@app.get("/api/narrations/{job_id}/blocks")
def get_narration_blocks(job_id: str):
    """Retorna o status detalhado de cada bloco de narração."""
    return {"blocks": nar.get_block_status(job_id)}


@app.post("/api/narrations/{job_id}/pause")
def pause_narration(job_id: str):
    nar.pause(job_id)
    return {"ok": True, "paused": True}


@app.post("/api/narrations/{job_id}/resume")
def resume_narration(job_id: str, background_tasks: BackgroundTasks):
    nar.resume(job_id, background_tasks)
    return {"ok": True, "paused": False}


@app.post("/api/narrations/{job_id}/redo")
def redo_narration(job_id: str, background_tasks: BackgroundTasks):
    nar.redo(job_id, background_tasks)
    return {"ok": True, "status": "queued"}


@app.post("/api/narrations/{job_id}/cancel")
def cancel_narration(job_id: str):
    """Cancela a geração de narração em andamento."""
    nar.cancel(job_id)
    return {"ok": True, "cancelled": True}


@app.post("/api/narrations/{job_id}/preview-block/{block_index}")
def preview_narration_block(job_id: str, block_index: int):
    """Retorna o áudio de um bloco específico para pré-visualização."""
    state = nar._read_job(job_id)
    blocks = state.get("blocks", [])
    if block_index < 0 or block_index >= len(blocks):
        raise HTTPException(status_code=404, detail="Bloco não encontrado.")
    block = blocks[block_index]
    if block.get("status") != "complete":
        raise HTTPException(status_code=409, detail="Bloco ainda não foi gerado.")
    chunk_file = nar._job_dir(job_id) / f"chunk_{block_index:03d}.mp3"
    if not chunk_file.exists():
        raise HTTPException(status_code=404, detail="Áudio do bloco não encontrado no disco.")
    return FileResponse(chunk_file, media_type="audio/mpeg", filename=f"bloco_{block_index:03d}.mp3")


@app.get("/api/narrations/{job_id}/audio")
def stream_narration_audio(job_id: str):
    """Serve o MP3 em linha para o player HTML5 do navegador."""
    file_path = nar.get_audio_file(job_id)
    return FileResponse(
        file_path,
        media_type="audio/mpeg",
        filename="narracao_fish_audio.mp3",
        content_disposition_type="inline",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/narrations/{job_id}/download")
def download_narration(job_id: str):
    """Entrega o mesmo MP3 como download explícito."""
    file_path = nar.get_audio_file(job_id)
    return FileResponse(file_path, media_type="audio/mpeg", filename="narracao_fish_audio.mp3")


@app.get("/api/narrations/{job_id}/subtitles")
def download_narration_srt(job_id: str):
    file_path = nar.get_srt_file(job_id)
    return FileResponse(file_path, media_type="application/x-subrip", filename="narracao_estimada.srt")


@app.get("/api/narrations/cache")
def list_narration_cache():
    """Lista blocos de narração em cache (para reaproveitamento)."""
    return {"cache": nar.cache.list_cached()}


@app.delete("/api/narrations/{job_id}/cache")
def clear_narration_cache(job_id: str):
    """Remove o cache de um job específico."""
    folder = nar._job_dir(job_id)
    for f in folder.glob("chunk_*.mp3"):
        f.unlink(missing_ok=True)
    return {"ok": True, "message": "Cache do job limpo."}


# ------------------------------------------------------------------ proxy narração (Node.js DarkCut)
# Estas rotas encaminham para o servidor Node.js (server-narration.js, porta 3115)
# Use-as se preferir o motor Node.js em vez do motor Python (narration_engine.py).

class NarrationProxyCreateBody(BaseModel):
    text: str
    reference_id: str | None = None
    model: str = "s2.1-pro-free"
    speed: float = 1.0
    stability: float = 0.5
    expressiveness: float = 0.5
    max_concurrent: int = 4


@app.post("/api/narrations-proxy")
async def create_narration_proxy_route(body: NarrationProxyCreateBody):
    """Cria narração via servidor Node.js (DarkCut)."""
    return await nar_proxy.create_narration_proxy(
        text=body.text,
        reference_id=body.reference_id,
        model=body.model,
        speed=body.speed,
        stability=body.stability,
        expressiveness=body.expressiveness,
        max_concurrent=body.max_concurrent,
    )


@app.get("/api/narrations-proxy/{job_id}")
async def get_narration_proxy_route(job_id: str):
    """Consulta status de narração via Node.js."""
    return await nar_proxy.get_narration_status_proxy(job_id)


@app.delete("/api/narrations-proxy/{job_id}")
async def cancel_narration_proxy_route(job_id: str):
    """Cancela narração via Node.js."""
    return await nar_proxy.cancel_narration_proxy(job_id)


@app.get("/api/narrations-proxy/{job_id}/download")
async def download_narration_proxy_route(job_id: str):
    """Baixa áudio via Node.js."""
    return await nar_proxy.download_narration_proxy(job_id)


@app.get("/api/narrations-proxy/health")
async def health_narration_proxy():
    """Saúde do servidor Node.js de narração."""
    return await nar_proxy.get_narration_health_proxy()


@app.on_event("startup")
def _recover_on_startup() -> None:
    try:
        n = recover_interrupted_projects()
        if n:
            logging.getLogger("uvicorn.error").warning("%d projeto(s) interrompido(s) por reinício foram recuperados.", n)
    except Exception:  # a recuperação nunca pode impedir o servidor de subir
        logging.getLogger("uvicorn.error").exception("Falha ao recuperar projetos interrompidos")


@app.on_event("shutdown")
async def shutdown_narration_proxy():
    await nar_proxy.close_client()


# ------------------------------------------------------------------ motion graphics (Remotion)
# Usa o mesmo diretório configurado pelo store/DATA_DIR no renderizador.
MOTION_DIR = motion_render.MOTION_DIR
MOTION_DIR.mkdir(parents=True, exist_ok=True)


class MotionRenderBody(BaseModel):
    text: str
    duration: float = 5.0
    width: int = 1280
    height: int = 720
    cor_primaria: str = "#2F6FED"
    estilo: str = "documentario"


@app.post("/api/motion/render")
def render_motion_scene(body: MotionRenderBody):
    """Renderiza uma cena real com Remotion e devolve a URL do MP4."""
    text = body.text.strip()
    if not text or len(text) > 2000:
        raise HTTPException(status_code=400, detail="O texto da cena deve ter entre 1 e 2.000 caracteres.")
    if not 1 <= body.duration <= 30:
        raise HTTPException(status_code=400, detail="A duração deve ficar entre 1 e 30 segundos.")
    if not 240 <= body.width <= 1920 or not 240 <= body.height <= 1920:
        raise HTTPException(status_code=400, detail="A resolução deve ficar entre 240 e 1.920 pixels por dimensão.")
    if body.width * body.height > 2_073_600:
        raise HTTPException(status_code=400, detail="A resolução máxima permitida é equivalente a Full HD.")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", body.cor_primaria):
        raise HTTPException(status_code=400, detail="A cor primária deve estar no formato hexadecimal #RRGGBB.")
    try:
        return motion_render.render_scene(
            text=text,
            duration=body.duration,
            width=body.width,
            height=body.height,
            cor_primaria=body.cor_primaria,
            estilo=body.estilo,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/motion/{filename}")
def get_motion_video(filename: str):
    """Serve somente arquivos MP4 gerados pelo renderizador."""
    if not re.fullmatch(r"[a-f0-9]{16}\.mp4", filename):
        raise HTTPException(status_code=404, detail="Vídeo não encontrado.")
    file_path = MOTION_DIR / filename
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Vídeo não encontrado.")
    return FileResponse(file_path, media_type="video/mp4", filename=filename)


# ------------------------------------------------------------------ transcrição Groq (Whisper)

def _transcribe_language(value: str) -> str:
    allowed = {item["id"] for item in groq_transcribe.LANGUAGES}
    return value if value in allowed else "auto"


def _transcribe_mode(value: str) -> str:
    return value if value in groq_transcribe.ALLOWED_MODES else "auto"


async def _script_text_from_upload(upload: UploadFile | None) -> str:
    if not upload or not upload.filename:
        return ""
    suffix = Path(upload.filename).suffix.lower()
    if suffix not in (".txt", ".md", ".srt"):
        raise HTTPException(status_code=400, detail="O roteiro deve ser um arquivo TXT, Markdown ou SRT.")
    raw = await upload.read(400_000)
    return groq_transcribe._clean_script(raw.decode("utf-8-sig", errors="replace"))[:200000]


@app.post("/api/transcribe")
async def start_transcription(
    background_tasks: BackgroundTasks,
    audio: UploadFile = File(...),
    script: UploadFile | None = File(None),
    script_text: str = Form(""),
    model: str = Form(groq_transcribe.DEFAULT_MODEL),
    language: str = Form("auto"),
    mode: str = Form("auto"),
):
    """Transcreve uma narração avulsa e devolve SRT/TXT/JSON sincronizados."""
    if not groq_transcribe.has_key():
        raise HTTPException(status_code=400, detail="Configure GROQ_API_KEY na tela de Chaves para transcrever.")
    if groq_transcribe.active_count() >= groq_transcribe.MAX_ACTIVE_JOBS:
        raise HTTPException(status_code=429, detail="Já existem duas transcrições em andamento. Aguarde a conclusão.")
    suffix = Path(audio.filename or "narracao.mp3").suffix.lower()
    if suffix not in groq_transcribe.AUDIO_SUFFIXES:
        raise HTTPException(status_code=400, detail="Formato não suportado. Envie MP3, WAV, M4A, OGG, FLAC ou WebM.")
    text = (await _script_text_from_upload(script) or groq_transcribe._clean_script(script_text))[:200000]

    uploads = groq_transcribe.JOBS_DIR / "_uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    temp = uploads / f"{uuid.uuid4().hex}{suffix}"
    size = 0
    try:
        with temp.open("wb") as handle:
            while chunk := await audio.read(1024 * 1024):
                size += len(chunk)
                if size > groq_transcribe.MAX_UPLOAD:
                    raise HTTPException(status_code=413, detail=f"Áudio acima de {groq_transcribe.MAX_UPLOAD // (1024 * 1024)} MB.")
                handle.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="O arquivo de áudio está vazio.")
        job_id = groq_transcribe.create_job(
            temp, model=model, language=_transcribe_language(language), script_text=text,
            mode=_transcribe_mode(mode), origin="upload", name=audio.filename or temp.name,
        )
    finally:
        temp.unlink(missing_ok=True)
    background_tasks.add_task(groq_transcribe.run_job, job_id)
    return {"id": job_id, "status": "queued", "message": "Áudio recebido. A transcrição roda em segundo plano."}


@app.get("/api/transcribe")
def list_transcriptions(limit: int = 12):
    return {
        "jobs": groq_transcribe.list_jobs(limit),
        "ready": groq_transcribe.has_key(),
        "guidance": groq_transcribe.guidance(),
    }


@app.get("/api/transcribe/{job_id}")
def transcription_status(job_id: str):
    try:
        state = groq_transcribe.read_job(job_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception:
        raise HTTPException(status_code=404, detail="Tarefa de transcrição não encontrada.")
    return groq_transcribe.public_job(state)


@app.get("/api/transcribe/{job_id}/download/{kind}")
def transcription_download(job_id: str, kind: str):
    if kind not in ("srt", "script_srt", "txt", "json"):
        raise HTTPException(status_code=404, detail="Formato de download não encontrado.")
    try:
        state = groq_transcribe.read_job(job_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Tarefa de transcrição não encontrada.")
    if state.get("status") != "complete":
        raise HTTPException(status_code=409, detail="A transcrição ainda não está pronta.")
    files = {"srt": "legendas.srt", "script_srt": "roteiro.srt", "txt": "transcricao.txt", "json": "transcricao.json"}
    path = groq_transcribe.job_dir(job_id) / files[kind]
    if not path.exists():
        raise HTTPException(status_code=404, detail="Este arquivo não foi gerado para esta transcrição.")
    media = {"srt": "application/x-subrip", "script_srt": "application/x-subrip", "txt": "text/plain; charset=utf-8", "json": "application/json"}[kind]
    filename = f"legendas_groq.{ 'srt' if kind in ('srt', 'script_srt') else kind }"
    return FileResponse(path, media_type=media, filename=filename, headers={"Cache-Control": "no-store"})


@app.post("/api/projects/{project_id}/transcribe")
async def transcribe_project(
    project_id: str,
    background_tasks: BackgroundTasks,
    model: str = Form(groq_transcribe.DEFAULT_MODEL),
    language: str = Form("auto"),
    mode: str = Form("auto"),
    use_script: str = Form("true"),
):
    """Melhora as legendas de um projeto já criado usando a narração real."""
    if not groq_transcribe.has_key():
        raise HTTPException(status_code=400, detail="Configure GROQ_API_KEY na tela de Chaves para transcrever.")
    state = read_state(project_id)
    if project_id in ACTIVE_JOBS or state.get("status") in ("searching", "rendering", "queued_render"):
        raise HTTPException(status_code=409, detail="Aguarde o robô terminar a etapa atual antes de transcrever.")
    if groq_transcribe.active_count() >= groq_transcribe.MAX_ACTIVE_JOBS:
        raise HTTPException(status_code=429, detail="Já existem duas transcrições em andamento. Aguarde a conclusão.")
    audio = project_dir(project_id) / (state.get("audio_file") or "narration.mp3")
    if not audio.exists():
        raise HTTPException(status_code=404, detail="O áudio da narração não foi encontrado no projeto.")

    text = ""
    if use_script.strip().lower() not in ("0", "false", "no", "off") and state.get("script_file"):
        script_path = project_dir(project_id) / state["script_file"]
        if script_path.exists():
            text = groq_transcribe._clean_script(script_path.read_text(encoding="utf-8-sig", errors="replace"))[:200000]

    job_id = groq_transcribe.create_job(
        audio, model=model, language=_transcribe_language(language), script_text=text,
        mode=_transcribe_mode(mode), origin="project", project_id=project_id,
        name=state.get("title") or "projeto", seconds=float(state.get("audio_duration") or 0),
    )
    background_tasks.add_task(groq_transcribe.run_job, job_id)
    return {"id": job_id, "status": "queued", "project_id": project_id,
            "message": "Transcrição iniciada. As legendas do projeto serão atualizadas quando terminar."}


# ------------------------------------------------------------------ biblioteca de música

def _music_meta(music_id: str) -> dict[str, Any]:
    meta = MUSIC_DIR / f"{music_id}.json"
    try:
        return json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise HTTPException(status_code=404, detail="Música não encontrada na biblioteca.")


@app.get("/api/music")
def list_music():
    items = []
    for meta in MUSIC_DIR.glob("*.json"):
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
            if music_path({"music_id": data["id"]}):
                items.append(data)
        except Exception:
            continue
    items.sort(key=lambda m: m.get("created_at", ""), reverse=True)
    return items


@app.post("/api/music")
async def upload_music(file: UploadFile = File(...)):
    suffix = Path(file.filename or "musica.mp3").suffix.lower()
    if suffix not in AUDIO_EXT:
        raise HTTPException(status_code=400, detail=f"Formato não suportado ({suffix or 'sem extensão'}). Envie MP3, WAV, M4A, AAC ou OGG.")
    music_id = uuid.uuid4().hex[:12]
    dest = MUSIC_DIR / f"{music_id}{suffix}"
    size = 0
    with dest.open("wb") as handle:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > 120 * 1024 * 1024:
                dest.unlink(missing_ok=True)
                raise HTTPException(status_code=413, detail="Música acima de 120 MB.")
            handle.write(chunk)
    try:
        duration = media_duration(dest)
    except Exception as exc:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc))
    meta = {"id": music_id, "name": Path(file.filename or "musica").stem[:80], "duration": round(duration, 1), "size_mb": round(size / 1024 / 1024, 1), "created_at": now_iso(), "url": f"/api/music/{music_id}/file"}
    (MUSIC_DIR / f"{music_id}.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return meta


@app.get("/api/music/{music_id}/file")
def music_file(music_id: str):
    path = music_path({"music_id": music_id})
    if not path:
        raise HTTPException(status_code=404, detail="Música não encontrada na biblioteca.")
    return FileResponse(path)


@app.delete("/api/music/{music_id}")
def delete_music(music_id: str):
    path = music_path({"music_id": music_id})
    _music_meta(music_id)
    if path:
        path.unlink(missing_ok=True)
    (MUSIC_DIR / f"{music_id}.json").unlink(missing_ok=True)
    return {"ok": True}


@app.post("/api/mix-preview")
async def mix_preview(settings: str = Form("{}"), project_id: str | None = Form(None), narration: UploadFile | None = File(None)):
    """Gera 20 s do mix (narração + música) com o mesmo filtro do render, para ajustar o volume de ouvido."""
    try:
        raw = json.loads(settings or "{}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Configuração inválida.")
    audio = normalize_settings({"audio": raw.get("audio", raw)})["audio"]
    tmp = Path(tempfile.mkdtemp(prefix="mix_", dir=PREVIEW_DIR))
    try:
        if narration and narration.filename:
            src = tmp / ("narr" + (Path(narration.filename).suffix.lower() or ".mp3"))
            with src.open("wb") as handle:
                while chunk := await narration.read(1024 * 1024):
                    handle.write(chunk)
        elif project_id:
            state = read_state(project_id)
            src = project_dir(project_id) / state["audio_file"]
        else:
            raise HTTPException(status_code=400, detail="Escolha o arquivo de narração para testar o mix.")
        music = music_path(audio)
        if not music:
            raise HTTPException(status_code=400, detail="Escolha uma música da biblioteca para testar o mix.")
        total = media_duration(src)
        seconds = min(20.0, total)
        out = tmp / "preview.mp3"
        run_ffmpeg(build_mix_cmd(src, music, audio, out, seconds, fmt="mp3"), timeout=120)
        return Response(content=out.read_bytes(), media_type="audio/mpeg", headers={"Cache-Control": "no-store"})
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:400])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ prévia real do estilo

def _preview_image(project_id: str | None, scene_id: str | None) -> Path:
    sample = BASE_DIR / "static" / "sample" / "frame.jpg"
    if not project_id:
        return sample
    try:
        state = read_state(project_id)
        folder = project_dir(project_id)
        scenes = state.get("scenes", [])
        scene = next((s for s in scenes if s["id"] == scene_id), None) or next((s for s in scenes if s.get("options")), None)
        if not scene:
            return sample
        option = scene["options"][min(int(scene.get("selected", 0)), len(scene["options"]) - 1)]
        if option.get("local_file") and (folder / option["local_file"]).exists():
            return folder / option["local_file"]
        if scene.get("media_file") and (folder / scene["media_file"]).exists():
            return folder / scene["media_file"]
        thumb = option.get("thumbnail", "")
        if thumb.startswith("http"):
            cache = PREVIEW_DIR / f"thumb_{hashlib.sha1(thumb.encode()).hexdigest()[:16]}.jpg"
            if not cache.exists():
                r = requests.get(thumb, timeout=20, headers={"User-Agent": "FacelessCloudStudio/0.4"})
                r.raise_for_status()
                cache.write_bytes(r.content)
            return cache
    except Exception:
        pass
    return sample


@app.get("/api/styles/preview")
def style_preview(template: str = styles.DEFAULT_TEMPLATE, ratio: str = "16:9", text: str = "A cidade que o mercado esqueceu",
                  overrides: str = "{}", project_id: str | None = None, scene_id: str | None = None):
    try:
        ov = json.loads(overrides or "{}")
    except json.JSONDecodeError:
        ov = {}
    if ratio not in ("16:9", "9:16", "1:1"):
        ratio = "16:9"
    try:
        image = _preview_image(project_id, scene_id)
        path = styles.render_preview(image, styles.resolve_style(template, ov), ratio, text[:140] or "Legenda de exemplo")
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Não consegui gerar a prévia: {str(exc)[:200]}")


# ------------------------------------------------------------------ projetos

def _public_project(state: dict[str, Any]) -> dict[str, Any]:
    return state


def _status_payload(state: dict[str, Any], since: int) -> dict[str, Any]:
    return {
        "id": state.get("id"), "status": state.get("status"), "progress": state.get("progress", 0), "message": state.get("message", ""),
        "error": state.get("error"), "stages": state.get("stages", {}), "current_stage": state.get("current_stage"),
        "log": [e for e in state.get("log", []) if e["n"] > since], "log_seq": state.get("log_seq", 0),
        "scenes_rev": state.get("scenes_rev", 0), "capcut": state.get("capcut", {"status": "none"}),
        "output_file": state.get("output_file"), "updated_at": state.get("updated_at"), "render_started": state.get("render_started"),
        "generating": any((s.get("gen") or {}).get("status") == "running" for s in state.get("scenes", [])),
    }


async def _save_upload(upload: UploadFile, folder: Path, base: str, allowed: tuple[str, ...]) -> str:
    suffix = Path(upload.filename or base).suffix.lower()
    if suffix not in allowed:
        raise HTTPException(status_code=400, detail=f"Formato não suportado: {suffix or 'sem extensão'}.")
    filename = base + suffix
    dest = folder / filename
    size = 0
    with dest.open("wb") as handle:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_UPLOAD_MB * 1024 * 1024:
                dest.unlink(missing_ok=True)
                raise HTTPException(status_code=413, detail=f"Arquivo acima do limite de {MAX_UPLOAD_MB} MB.")
            handle.write(chunk)
    return filename


@app.post("/api/projects")
async def create_project(
    background_tasks: BackgroundTasks,
    title: str = Form(...),
    settings: str = Form("{}"),
    script: UploadFile | None = File(None),
    narration: UploadFile = File(...),
    subtitles: UploadFile = File(...),
):
    title = title.strip()[:100]
    if not title:
        raise HTTPException(status_code=400, detail="Informe um nome para o projeto.")
    try:
        cfg = normalize_settings(json.loads(settings or "{}"))
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Configurações inválidas.")
    if not cfg.get("style"):
        try:
            padrao = project_config.load_system_config().get("estilo_video_padrao") or {}
        except Exception:
            padrao = {}
        if isinstance(padrao, dict) and padrao:
            cfg["style"] = styles.sanitize_overrides(padrao)
    if not cfg["sources"]:
        raise HTTPException(status_code=400, detail="Selecione pelo menos uma fonte de mídia na aba Mídia.")
    if cfg["audio"]["music_id"] and not music_path(cfg["audio"]):
        cfg["audio"]["music_id"] = None

    pid = uuid.uuid4().hex
    folder = DATA_DIR / pid
    folder.mkdir(parents=True, exist_ok=True)
    try:
        audio_name = await _save_upload(narration, folder, "narration", AUDIO_EXT)
        srt_name = await _save_upload(subtitles, folder, "subtitles", (".srt",))
        script_name = await _save_upload(script, folder, "script", (".txt", ".md")) if script and script.filename else None
        srt_content = (folder / srt_name).read_text(encoding="utf-8-sig", errors="replace")
        cues = parse_srt(srt_content)
        (folder / srt_name).write_text(srt_content, encoding="utf-8")
        lang = cfg["search_lang"]
        if lang == "auto":
            from scenes import detect_lang
            lang = detect_lang(" ".join(c["text"] for c in cues[:60]))
        scenes, capped = group_cues(cues, cfg["pacing"], lang, cfg["query_extra"], MAX_SCENES)
        audio_len = media_duration(folder / audio_name)
        stages = default_stages()
        stages["input"].update({"status": "done", "detail": f"Narração de {int(audio_len // 60)}:{int(audio_len % 60):02d}", "progress": 100, "ended": now_iso()})
        stages["parse"].update({"status": "done", "detail": f"{len(cues)} legendas em {len(scenes)} cenas", "progress": 100, "ended": now_iso()})
        log = [
            {"n": 1, "t": now_iso(), "stage": "input", "level": "info", "msg": f"Arquivos recebidos: narração de {audio_len:.0f} s e {len(cues)} legendas."},
            {"n": 2, "t": now_iso(), "stage": "parse", "level": "info", "msg": f"Dividi em {len(scenes)} cenas (ritmo {styles.PACING[cfg['pacing']]['label'].lower()}, busca em {'inglês' if lang == 'en' else 'português'})."},
        ]
        if capped:
            log.append({"n": 3, "t": now_iso(), "stage": "parse", "level": "warn", "msg": f"A divisão ultrapassou o limite de {MAX_SCENES} cenas; combinei somente o necessário e distribuí as junções ao longo do vídeo."})
        state = {
            "id": pid, "title": title, "created_at": now_iso(), "updated_at": now_iso(), "status": "queued", "progress": 0,
            "message": "Projeto recebido. Preparando a busca de cenas...", "settings": cfg, "ratio": cfg["ratio"], "quality": cfg["quality"],
            "audio_file": audio_name, "srt_file": srt_name, "script_file": script_name, "cue_count": len(cues), "audio_duration": round(audio_len, 2),
            "scenes": scenes, "scenes_rev": 0, "stages": stages, "log": log, "log_seq": len(log), "capcut": {"status": "none"}, "error": None,
        }
        write_state(pid, state)
        background_tasks.add_task(analyze_project, pid)
        return {"id": pid, "title": title, "status": "queued", "scene_count": len(scenes)}
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise


@app.get("/api/projects")
def list_projects():
    result = []
    for folder in DATA_DIR.iterdir():
        state_file = folder / "project.json"
        if folder.is_dir() and state_file.exists():
            try:
                d = json.loads(state_file.read_text(encoding="utf-8"))
                st = d.get("settings", {})
                result.append({"id": d.get("id"), "title": d.get("title"), "status": d.get("status"), "progress": d.get("progress", 0), "message": d.get("message"),
                               "created_at": d.get("created_at"), "ratio": st.get("ratio", d.get("ratio")), "template": st.get("template"),
                               "scenes": len(d.get("scenes", [])), "duration": d.get("audio_duration")})
            except Exception:
                continue
    result.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    return result[:40]


@app.get("/api/projects/{project_id}")
def get_project(project_id: str):
    return _public_project(read_state(project_id))


@app.get("/api/projects/{project_id}/status")
def get_status(project_id: str, since: int = 0):
    return _status_payload(read_state(project_id), since)


# ------------------------------------------------------------------ MCP interno (chat da interface)

class McpCallBody(BaseModel):
    tool: str
    arguments: dict[str, Any] = {}


@app.post("/api/mcp/call")
def mcp_call_route(body: McpCallBody):
    """Executa as ferramentas usadas pelo chat MCP embutido na interface do Flow."""
    tool = (body.tool or "").strip()
    args = body.arguments or {}

    if tool in ("list_projects", "list_studio_projects"):
        rows = list_projects()
        projects = [
            {
                "id": p.get("id"),
                "title": p.get("title"),
                "status": p.get("status"),
                "scenes": p.get("scenes", 0),
                "progress": p.get("progress", 0),
            }
            for p in rows
        ]
        return {"total": len(projects), "projects": projects}

    if tool == "suggest_media_for_script":
        project_id = str(args.get("project_id") or "").strip()
        if not project_id:
            raise HTTPException(status_code=400, detail="Informe o project_id.")
        try:
            max_blocks = max(1, min(int(args.get("max_blocks") or 60), 200))
        except (TypeError, ValueError):
            max_blocks = 60
        state = read_state(project_id)
        sugestoes = []
        for idx, scene in enumerate((state.get("scenes") or [])[:max_blocks]):
            texto = str(scene.get("text") or "").strip()
            if not texto:
                continue
            sugestoes.append({
                "index": idx,
                "texto": texto[:400],
                "has_options": bool(scene.get("options")),
                "image_query": scene.get("query") or make_query(texto),
                "video_query": make_youtube_query(texto),
            })
        return {
            "title": state.get("title") or "sem título",
            "project_id": project_id,
            "total_scenes": len(sugestoes),
            "sugestoes": sugestoes,
        }

    if tool in ("generate_image_prompt", "generate_video_prompt"):
        scene_text = str(args.get("scene_text") or "").strip()
        if not scene_text:
            raise HTTPException(status_code=400, detail="Informe o texto da cena.")
        plano = scene_planner.gerar_consultas_para_cena(scene_text)
        consultas = [c for c in (plano.get("consultas") or []) if c]
        descricao = plano.get("descricao_visual") or scene_text[:160]
        base = consultas[0] if consultas else descricao
        if tool == "generate_image_prompt":
            style = str(args.get("style") or "cinematic")
            estilo_txt = {
                "cinematic": "cinematic lighting, dramatic composition, film still, ultra detailed, 4k",
                "realistic": "photorealistic, natural light, sharp focus, high detail, 4k",
                "anime": "anime style, 2D illustration, clean line art, vibrant colors",
                "minimal": "minimalist composition, negative space, soft light, clean background",
            }.get(style, "cinematic lighting, ultra detailed, 4k")
            return {
                "style": style,
                "prompt": f"{base}, {estilo_txt}",
                "descricao_visual": descricao,
                "consultas": consultas,
            }
        duration = args.get("duration") or 6
        return {
            "prompt": f"{base} — moving camera, natural motion, {duration}s, cinematic 4k",
            "descricao_visual": descricao,
            "consultas": consultas,
            "duration": duration,
        }

    raise HTTPException(status_code=404, detail=f"Ferramenta MCP '{tool}' não encontrada.")


@app.patch("/api/projects/{project_id}/settings")
def update_settings(project_id: str, body: dict[str, Any]):
    state = read_state(project_id)
    if project_id in ACTIVE_JOBS or state.get("status") in ("rendering", "searching", "queued_render"):
        raise HTTPException(status_code=409, detail="Aguarde o robô terminar para mudar as configurações.")
    merged = normalize_settings(body, state.get("settings"))
    if merged["audio"]["music_id"] and not music_path(merged["audio"]):
        merged["audio"]["music_id"] = None

    def fn(s: dict[str, Any]) -> None:
        s["settings"] = merged
        s["ratio"], s["quality"] = merged["ratio"], merged["quality"]
        if s.get("status") == "complete":
            s["settings_changed_after_render"] = True
    return {"settings": patch_state(project_id, fn)["settings"]}


def _find_scene(state: dict[str, Any], scene_id: str) -> dict[str, Any]:
    for scene in state.get("scenes", []):
        if scene.get("id") == scene_id:
            return scene
    raise HTTPException(status_code=404, detail="Cena não encontrada.")


@app.patch("/api/projects/{project_id}/scenes/{scene_id}")
def update_scene(project_id: str, scene_id: str, body: SceneUpdate):
    state = read_state(project_id)
    if state.get("status") in ("searching", "rendering", "queued_render"):
        raise HTTPException(status_code=409, detail="Aguarde o robô terminar a etapa atual.")
    scene = _find_scene(state, scene_id)
    if body.selected is not None and not (0 <= body.selected < len(scene.get("options", []))):
        raise HTTPException(status_code=400, detail="Opção de mídia inválida.")

    def fn(s: dict[str, Any]) -> None:
        sc = _find_scene(s, scene_id)
        if body.selected is not None:
            sc["selected"] = body.selected
            sc.pop("media_option", None)  # o crédito passa a seguir a nova escolha
            sc.pop("media_focus", None)
        if body.locked is not None:
            sc["locked"] = bool(body.locked)
        if body.query is not None and body.query.strip():
            sc["query"] = body.query.strip()[:160]
        s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
        if s.get("status") == "complete":
            s["settings_changed_after_render"] = True
    return {"ok": True, "scene": _find_scene(patch_state(project_id, fn), scene_id)}


@app.post("/api/projects/{project_id}/scenes/{scene_id}/search")
def research_scene(project_id: str, scene_id: str, body: SceneSearchBody):
    """Busca de novo uma cena, com texto e fontes escolhidos na hora."""
    state = read_state(project_id)
    if state.get("status") in ("searching", "rendering", "queued_render"):
        raise HTTPException(status_code=409, detail="Aguarde o robô terminar a etapa atual.")
    scene = _find_scene(state, scene_id)
    settings = state["settings"]
    query = (body.query or scene["query"]).strip()[:160]
    sources = [s for s in (body.sources or settings["sources"]) if s in providers.SOURCE_IDS]
    if not sources:
        raise HTTPException(status_code=400, detail="Selecione pelo menos uma fonte.")
    if settings.get("ai_director", True):
        return _research_scene_with_director(project_id, state, scene, query, sources)
    search_usage: dict[str, Any] = {}
    options, messages = providers.search_scene_assets(
        query, sources, {}, per=settings["per_source"],
        orientation=providers.orientation_for(settings["ratio"]), pref=settings["media_pref"],
        queries=query_variants(query, settings.get("search_lang", "auto"), settings.get("query_extra", ""), 3)[1:],
        smart=True, max_requests=settings.get("max_search_requests", 12), usage=search_usage,
    )
    project_context = " ".join(str(item.get("text") or "") for item in state.get("scenes", []))[:2600]
    options, media_report = _verify_scene_options(scene, options, settings, project_context)
    keep = [o for o in scene.get("options", []) if o.get("local_file")]

    def fn(s: dict[str, Any]) -> None:
        sc = _find_scene(s, scene_id)
        sc["query"] = query
        sc["options"] = keep + options
        sc["search_usage"] = search_usage
        sc["selected"] = 0
        sc["status"] = "found" if (keep or options) else "empty"
        sc["media_verification"] = media_report
        sc["rejected_media_count"] = int(media_report.get("rejected") or 0)
        s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
    result = _find_scene(patch_state(project_id, fn), scene_id)
    return {"scene": result, "messages": messages}


def _research_scene_with_director(project_id: str, state: dict[str, Any], scene: dict[str, Any], query: str, sources: list[str]) -> dict[str, Any]:
    settings = {**state["settings"], "sources": sources}
    plan = dict(scene.get("ai_plan") or ai_director.local_plan(scene.get("text", ""), settings.get("search_lang", "auto")))
    if query != scene.get("query"):  # o usuário digitou outra busca: ela manda
        plan.update({"consultas": [query], "consulta_arquivo": "", "descricao": f"{query}. {plan.get('descricao', '')}"[:300], "obrigatorio": []})
    used = {(str(o.get("provider")), str(o.get("id"))) for s in state["scenes"] if s["id"] != scene["id"]
            for i, o in enumerate(s.get("options") or []) if i == s.get("selected", 0)}
    result = media_pipeline.curate([{**scene, "ai_plan": plan}], settings, state.get("ai_bible") or {}, project_id, {}, used)[0]
    messages = result.pop("messages")

    def fn(s: dict[str, Any]) -> None:
        sc = _find_scene(s, scene["id"])
        sc.update({k: v for k, v in result.items() if k != "id"})
        sc.update({"query": query, "ai_plan": plan})
        sc.setdefault("prompt_image", plan.get("prompt_imagem", ""))
        sc.setdefault("prompt_video", plan.get("prompt_video", ""))
        s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
    return {"scene": _find_scene(patch_state(project_id, fn), scene["id"]), "messages": messages}


@app.get("/api/ai/status")
def ai_status_route():
    engine_ok, engine = media_pipeline.auto_engine()
    return {**ai_providers.status(), "auto_generation": {"ready": engine_ok, "detail": engine}}


@app.get("/api/projects/{project_id}/prompts.txt")
def project_prompts(project_id: str, kind: str = "image", all: bool = False, numbered: bool = False):
    """Um prompt por linha (por padrão só das cenas sem mídia), pronto para colar no Flow."""
    state = read_state(project_id)
    field = "prompt_video" if kind == "video" else "prompt_image"
    lines = []
    for index, scene in enumerate(state.get("scenes", []), 1):
        if not all and media_pipeline.has_media(scene):
            continue
        prompt = scene.get(field)
        if not prompt:
            plan = ai_director.local_plan(scene.get("text", ""), state["settings"].get("search_lang", "auto"))
            prompt = plan["prompt_video" if kind == "video" else "prompt_imagem"]
        prompt = " ".join(str(prompt).split())
        lines.append(f"cena_{index:03d} | {prompt}" if numbered else prompt)
    name = f"prompts_{'video' if kind == 'video' else 'imagem'}.txt"
    return PlainTextResponse("\n".join(lines) + ("\n" if lines else ""),
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


class GenerateMissingBody(BaseModel):
    kind: str = "image"


def _generate_missing_task(pid: str, kind: str) -> None:
    T = Tracker(pid)
    try:
        settings = read_state(pid)["settings"]
        result = media_pipeline.generate_missing(pid, kind, T, int(settings.get("max_generations", 10)))
        message = f"{result['generated']} cenas geradas; {result['remaining']} ainda sem mídia."
        T.update(stage="search", status="done", detail=message, log=message)
        patch_state(pid, lambda s: s.update({"status": "ready", "message": message}))
    except Cancelled:
        patch_state(pid, lambda s: s.update({"status": "ready", "message": "Geração cancelada.", "cancel_requested": False}))
    except Exception as exc:
        message = f"Geração interrompida: {str(exc)[:200]}"
        patch_state(pid, lambda s: s.update({"status": "ready", "message": message}))
        T.log(message, "error", stage="search")
    finally:
        ACTIVE_JOBS.discard(pid)


@app.post("/api/projects/{project_id}/generate-missing")
def generate_missing_route(project_id: str, body: GenerateMissingBody, background_tasks: BackgroundTasks):
    state = read_state(project_id)
    if project_id in ACTIVE_JOBS or state.get("status") in ("searching", "rendering", "queued_render"):
        raise HTTPException(status_code=409, detail="O robô já está trabalhando neste projeto.")
    if all(media_pipeline.has_media(s) for s in state.get("scenes", [])):
        raise HTTPException(status_code=400, detail="Todas as cenas já têm mídia.")
    ok, reason = media_pipeline.auto_engine()
    if not ok:
        raise HTTPException(status_code=400, detail=reason)
    if int(state["settings"].get("max_generations", 10)) <= 0:
        raise HTTPException(status_code=400, detail="O limite de gerações por execução está em zero (aba Mídia).")
    ACTIVE_JOBS.add(project_id)
    patch_state(project_id, lambda s: s.update({"status": "searching", "message": "Gerando a mídia que faltou...", "cancel_requested": False}))
    background_tasks.add_task(_generate_missing_task, project_id, "video" if body.kind == "video" else "image")
    return {"ok": True, "engine": reason}


@app.post("/api/projects/{project_id}/bulk-upload")
async def bulk_upload_media(project_id: str, files: list[UploadFile] = File(...)):
    """Vários arquivos de uma vez: o número no nome (cena_007.mp4, 7.png) indica a cena."""
    state = read_state(project_id)
    if state.get("status") in ("searching", "rendering", "queued_render"):
        raise HTTPException(status_code=409, detail="Aguarde o robô terminar a etapa atual.")
    scenes = state.get("scenes", [])
    added, skipped = [], []
    for file in files:
        stem = Path(file.filename or "").stem
        match = re.search(r"(?:cena|scene)[ _-]*(\d+)", stem, re.I) or re.match(r"\s*(\d+)(?!\d)", stem)
        number = int(match.group(1)) if match else 0
        if not 1 <= number <= len(scenes):
            skipped.append({"file": file.filename, "reason": "O nome não indica uma cena válida (use cena_001, cena_002...)."})
            continue
        try:
            await upload_scene_media(project_id, scenes[number - 1]["id"], file)
            added.append({"file": file.filename, "scene": number})
        except HTTPException as exc:
            skipped.append({"file": file.filename, "reason": str(exc.detail)})
    return {"added": added, "skipped": skipped}


@app.post("/api/projects/{project_id}/scenes/{scene_id}/upload")
async def upload_scene_media(project_id: str, scene_id: str, file: UploadFile = File(...)):
    state = read_state(project_id)
    folder = project_dir(project_id)
    _find_scene(state, scene_id)
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in MEDIA_IMG + MEDIA_VID:
        raise HTTPException(status_code=400, detail="Envie uma imagem (JPG, PNG, WEBP) ou um vídeo (MP4, MOV, WEBM).")
    uploads = folder / "uploads"
    uploads.mkdir(exist_ok=True)
    name = f"{uuid.uuid4().hex[:10]}{suffix}"
    dest = uploads / name
    size = 0
    with dest.open("wb") as handle:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_MEDIA_MB * 1024 * 1024:
                dest.unlink(missing_ok=True)
                raise HTTPException(status_code=413, detail=f"Arquivo acima do limite de {MAX_MEDIA_MB} MB.")
            handle.write(chunk)
    try:
        info = probe_media(dest)
        if not info["has_video"]:
            raise RuntimeError("O arquivo não tem imagem. Envie uma foto ou um vídeo válido.")
    except Exception as exc:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc))
    is_video = suffix in MEDIA_VID
    thumb_rel = f"uploads/{name}"
    if is_video:
        thumb = uploads / f"{name}.jpg"
        subprocess.run([ffmpeg_path(), "-y", "-ss", "0.3", "-i", str(dest), "-vf", "scale=480:-2", "-frames:v", "1", str(thumb)], capture_output=True, timeout=60)
        thumb_rel = f"uploads/{name}.jpg" if thumb.exists() else thumb_rel
    option = {
        "id": name, "provider": "Meu arquivo", "media_type": "video" if is_video else "image", "download_url": "", "local_file": f"uploads/{name}",
        "thumbnail": f"/api/projects/{project_id}/files/{thumb_rel.split('/', 1)[1]}", "source_url": "", "photographer": "Você",
        "license": "Arquivo enviado por você", "width": info["width"], "height": info["height"], "duration": info["duration"] if is_video else None,
    }

    def fn(s: dict[str, Any]) -> None:
        sc = _find_scene(s, scene_id)
        sc.setdefault("options", []).insert(0, option)
        sc["selected"] = 0
        sc["status"] = "found"
        s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
    return {"scene": _find_scene(patch_state(project_id, fn), scene_id)}


@app.get("/api/projects/{project_id}/files/{name}")
def project_file(project_id: str, name: str):
    folder = project_dir(project_id) / "uploads"
    path = (folder / name).resolve()
    if folder.resolve() not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="Arquivo não encontrado.")
    return FileResponse(path)


@app.post("/api/projects/{project_id}/scenes/{scene_id}/generate")
def generate_scene_media(project_id: str, scene_id: str, body: GenerateBody, background_tasks: BackgroundTasks):
    """Gera uma imagem (Nano Banana) ou um clipe (Veo) com IA para a cena. Cobrado na sua chave da Gemini API."""
    if not flow.is_ready():
        raise HTTPException(status_code=400, detail=flow.readiness_error())
    state = read_state(project_id)
    scene = _find_scene(state, scene_id)
    if (scene.get("gen") or {}).get("status") == "running":
        raise HTTPException(status_code=409, detail="Esta cena já está gerando mídia.")
    prompt = body.prompt.strip()
    if len(prompt) < 8:
        raise HTTPException(status_code=400, detail="Descreva a cena com pelo menos uma frase.")
    kind = "video" if body.kind == "video" else "image"
    seconds = body.seconds if body.seconds in (4, 6, 8) else 6

    def mark(s: dict[str, Any]) -> None:
        sc = _find_scene(s, scene_id)
        sc["gen"] = {"status": "running", "kind": kind, "message": "Enviando o pedido ao Google...", "started": now_iso()}
        s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
    patch_state(project_id, mark)
    background_tasks.add_task(_run_generation, project_id, scene_id, kind, prompt[:900], seconds)
    return {"ok": True, "status": "running"}


def _run_generation(pid: str, scene_id: str, kind: str, prompt: str, seconds: int) -> None:
    T = Tracker(pid)
    label = "Veo" if kind == "video" else "Nano Banana"
    try:
        state = read_state(pid)
        folder = project_dir(pid)
        ratio = state["settings"]["ratio"]
        uploads = folder / "uploads"
        uploads.mkdir(exist_ok=True)
        name = f"ia_{uuid.uuid4().hex[:8]}"
        T.log(f"Gerando {'vídeo' if kind == 'video' else 'imagem'} com {label} para a cena...", stage="search")

        def status(msg: str) -> None:
            patch_state(pid, lambda s: _find_scene(s, scene_id).setdefault("gen", {}).update({"message": msg}))
        if kind == "video":
            path = flow.generate_video(prompt, ratio, seconds, uploads / name, on_status=status)
        else:
            path = flow.generate_image(prompt, ratio, uploads / name)
        info = probe_media(path)
        thumb_rel = path.name
        if kind == "video":
            thumb = uploads / f"{path.name}.jpg"
            subprocess.run([ffmpeg_path(), "-y", "-ss", "0.3", "-i", str(path), "-vf", "scale=480:-2", "-frames:v", "1", str(thumb)], capture_output=True, timeout=60)
            thumb_rel = thumb.name if thumb.exists() else path.name
        option = {
            "id": path.name, "provider": f"Google Flow ({label})", "media_type": kind, "download_url": "", "local_file": f"uploads/{path.name}",
            "thumbnail": f"/api/projects/{pid}/files/{thumb_rel}", "source_url": "", "photographer": f"IA · {label}",
            "license": "Gerado por IA (marca SynthID)", "width": info["width"], "height": info["height"],
            "duration": info["duration"] if kind == "video" else None, "prompt": prompt,
        }

        def done(s: dict[str, Any]) -> None:
            sc = _find_scene(s, scene_id)
            sc.setdefault("options", []).insert(0, option)
            sc["selected"] = 0
            sc["status"] = "found"
            sc["gen"] = {"status": "done", "kind": kind, "message": f"{label} concluído."}
            s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
        patch_state(pid, done)
        T.log(f"{label}: mídia gerada e adicionada às opções da cena.", stage="search")
    except Exception as exc:
        msg = str(exc)[:400]

        def fail(s: dict[str, Any]) -> None:
            _find_scene(s, scene_id)["gen"] = {"status": "failed", "kind": kind, "message": msg}
            s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
        try:
            patch_state(pid, fail)
            T.log(f"{label} falhou: {msg}", "error", stage="search")
        except Exception:
            pass


@app.post("/api/projects/{project_id}/auto-pick")
def auto_pick_route(project_id: str):
    state = read_state(project_id)
    if state.get("status") in ("searching", "rendering", "queued_render"):
        raise HTTPException(status_code=409, detail="Aguarde o robô terminar a etapa atual.")

    def fn(s: dict[str, Any]) -> None:
        auto_pick(s["scenes"], s["settings"]["media_pref"], s["settings"]["ratio"], s["settings"].get("video_percent", 50))
        s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
    patch_state(project_id, fn)
    return {"ok": True}


@app.post("/api/projects/{project_id}/research")
def research_all(project_id: str, background_tasks: BackgroundTasks):
    state = read_state(project_id)
    if project_id in ACTIVE_JOBS or state.get("status") in ("searching", "rendering", "queued_render"):
        raise HTTPException(status_code=409, detail="O robô já está trabalhando neste projeto.")
    patch_state(project_id, lambda s: s.update({"status": "searching", "message": "Preparando nova busca..."}))
    background_tasks.add_task(analyze_project, project_id)
    return {"ok": True}


@app.post("/api/projects/{project_id}/research-empty")
def research_empty(project_id: str, background_tasks: BackgroundTasks):
    """Busca mídia apenas nas cenas que ainda não têm nenhuma opção (status='empty' ou options=[])."""
    state = read_state(project_id)
    if project_id in ACTIVE_JOBS or state.get("status") in ("searching", "rendering", "queued_render"):
        raise HTTPException(status_code=409, detail="O robô já está trabalhando neste projeto.")
    # Marca apenas as cenas vazias como 'pending' para a busca
    empty_ids = {s["id"] for s in state.get("scenes", []) if not media_pipeline.has_media(s)}
    if not empty_ids:
        raise HTTPException(status_code=400, detail="Todas as cenas já têm mídia. Use 'Buscar tudo de novo' para refazer a busca completa.")
    patch_state(project_id, lambda s: s.update({"status": "searching", "message": f"Buscando mídia apenas nas {len(empty_ids)} cenas sem resultado..."}))
    background_tasks.add_task(analyze_empty_scenes, project_id, empty_ids)
    return {"ok": True, "empty_count": len(empty_ids)}


def _yt_only_candidates(options: list[dict[str, Any]]) -> bool:
    """True se todas as opções são do YouTube e preview_only (sem imagem real ainda)."""
    if not options:
        return False
    return all(
        str(o.get("provider", "")).startswith("YouTube") and o.get("preview_only")
        for o in options
    )


def robust_auto_media_task(pid: str) -> None:
    """Task em background: busca agressiva em todas as cenas, recupera cenas vazias
    com variações de consulta, extrai quadros do YouTube automaticamente quando for a
    única opção, escolhe a melhor mídia de cada cena e enfileira a montagem."""
    T = Tracker(pid)
    try:
        state = read_state(pid)
        settings = state["settings"]
        scenes = state["scenes"]

        # ------------------------------------------------------------------ Fase 1: busca inicial paralela
        def set_autopilot(s: dict[str, Any]) -> None:
            s["settings"] = dict(s.get("settings") or {})
            s["settings"]["autopilot"] = True
            s["status"] = "searching"
            s["error"] = None
            s["cancel_requested"] = False
            s["message"] = "Fase 1/4: Buscando mídia em todas as fontes para todas as cenas..."
        patch_state(pid, set_autopilot)
        T.update(stage="search", status="running", detail="Fase 1/4: busca paralela em todas as cenas", progress=5,
                 message="Buscando mídia em todas as fontes...")

        # Executa a busca completa (analyze_project já faz auto_pick + enfileira render por causa do autopilot)
        analyze_project(pid)
        if read_state(pid)["settings"].get("ai_director", True):
            return  # o Diretor de IA já refaz buscas, trata o que faltar e enfileira a montagem

        # ------------------------------------------------------------------ Fase 2: recuperar cenas vazias com query variants
        state2 = read_state(pid)
        scenes2 = state2["scenes"]
        empty_scenes = [s for s in scenes2 if not s.get("options")]

        if empty_scenes:
            T.update(stage="search", status="running",
                     detail=f"Fase 2/4: recuperando {len(empty_scenes)} cenas sem resultado", progress=45,
                     message=f"Tentando variações de consulta para {len(empty_scenes)} cenas vazias...")
            for scene in empty_scenes:
                T.check()
                queries = scene.get("search_queries") or [scene.get("query", "")]
                extra_variants = query_variants(
                    scene.get("text", ""), settings.get("search_lang", "auto"),
                    settings.get("query_extra", ""), limit=6,
                )
                all_queries = list(dict.fromkeys(queries + extra_variants))

                orientation = providers.orientation_for(settings["ratio"])
                found = False
                for q in all_queries:
                    if found:
                        break
                    try:
                        opts, msgs = providers.search_scene_assets(
                            q, settings["sources"], {},
                            per=settings["per_source"], orientation=orientation,
                            pref=settings["media_pref"], project_id=pid,
                            queries=[q], smart=False,
                            max_requests=settings.get("max_search_requests", 12), usage={},
                        )
                        if opts:
                            project_context = " ".join(str(item.get("text") or "") for item in state2.get("scenes", []))[:2600]
                            opts, media_report = _verify_scene_options(scene, opts, settings, project_context)

                            def save(s, sid=scene["id"], o=opts, mr=media_report):
                                for sc in s["scenes"]:
                                    if sc["id"] == sid:
                                        sc["options"] = o
                                        sc["selected"] = 0
                                        sc["status"] = "found" if o else "empty"
                                        sc["media_verification"] = mr
                                        sc["rejected_media_count"] = int(mr.get("rejected") or 0)
                                        break
                                s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
                            patch_state(pid, save)
                            found = True
                            T.log(f"Cena {scene.get('id')}: recuperada com query '{q}' ({len(o)} opções).", "info")
                    except Exception as exc:
                        T.log(f"Cena {scene.get('id')}: retry falhou para '{q}': {str(exc)[:120]}", "warn")

        # ------------------------------------------------------------------ Fase 3: extração automática de quadros do YouTube
        state3 = read_state(pid)
        scenes3 = state3["scenes"]
        yt_only = [s for s in scenes3 if s.get("options") and _yt_only_candidates(s["options"])]

        if yt_only and os.getenv("OPENROUTER_API_KEY", "").strip():
            T.update(stage="search", status="running",
                     detail=f"Fase 3/4: extraindo quadros do YouTube para {len(yt_only)} cenas", progress=70,
                     message=f"Extraindo quadros reais do YouTube para {len(yt_only)} cenas...")
            for scene in yt_only:
                T.check()
                yt_candidate = scene["options"][0]
                yt_url = (yt_candidate.get("video_url") or yt_candidate.get("source_url")
                          or yt_candidate.get("download_url") or "")
                if not yt_url:
                    continue
                script_text = scene.get("text", "")
                if len(script_text) < 4:
                    continue

                try:
                    match = youtube_mgr.locate_youtube_moment(
                        yt_url, script_text,
                        model=settings.get("openrouter_vision_model") or "openrouter/free",
                        max_seconds=settings.get("max_video_seconds", 8),
                    )

                    MEDIA_LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
                    token = uuid.uuid4().hex[:12]
                    clip = MEDIA_LIBRARY_DIR / f"yt_clip_{token}.mp4"
                    frame = MEDIA_LIBRARY_DIR / f"yt_frame_{token}.jpg"
                    ffmpeg = ffmpeg_path()

                    youtube_mgr.download_youtube_clip(
                        yt_url, clip, match["start_seconds"], match["duration"],
                        max_duration=settings.get("max_video_seconds", 8),
                    )
                    info = probe_media(clip)
                    clip_duration = float(info.get("duration") or 0)
                    frame_time = max(0.0, min(max(0.0, clip_duration - 0.05),
                                              float(match.get("frame_offset_seconds", clip_duration / 2))))
                    subprocess.run(
                        [str(ffmpeg), "-y", "-ss", f"{frame_time:.3f}", "-i", str(clip),
                         "-vf", "scale=1280:-2", "-frames:v", "1", "-q:v", "2", str(frame)],
                        capture_output=True, text=True, timeout=120, check=True,
                    )

                    if frame.exists() and frame.stat().st_size >= 1024:
                        frame_option = {
                            "id": frame.name,
                            "provider": "YouTube · quadro extraído (auto)",
                            "media_type": "image",
                            "download_url": f"/api/media/files/{frame.name}",
                            "thumbnail": f"/api/media/files/{frame.name}",
                            "source_url": yt_url,
                            "photographer": "YouTube",
                            "license": "Quadro extraído do vídeo · autorização do usuário",
                            "width": info.get("width"),
                            "height": info.get("height"),
                            "duration": None,
                            "frame_from_video": True,
                            "auto_extracted": True,
                            "match_reason": match.get("reason") or match.get("visual_summary") or "",
                        }

                        def save(s, sid=scene["id"], fo=frame_option):
                            for sc in s["scenes"]:
                                if sc["id"] == sid:
                                    sc.setdefault("options", []).insert(0, fo)
                                    if sc.get("selected", 0) == 0:
                                        sc["selected"] = 0
                                    sc["status"] = "found"
                                    break
                            s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
                        patch_state(pid, save)
                        T.log(f"Cena {scene.get('id')}: quadro do YouTube extraído automaticamente.", "info")

                    clip.unlink(missing_ok=True)
                    frame.unlink(missing_ok=True)

                except Exception as exc:
                    clip.unlink(missing_ok=True)
                    try:
                        frame.unlink(missing_ok=True)
                    except Exception:
                        pass
                    T.log(f"Cena {scene.get('id')}: falha na extração automática do YouTube: {str(exc)[:160]}", "warn")

        # ------------------------------------------------------------------ Fase 4: escolha automática + fila de render
        state4 = read_state(pid)

        def pick_and_queue(s: dict[str, Any]) -> None:
            auto_pick(s["scenes"], s["settings"]["media_pref"], s["settings"]["ratio"],
                      s["settings"].get("video_percent", 50))
            s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
            s["status"] = "queued_render"
            s["progress"] = 0
            s["message"] = "Mídia selecionada automaticamente. Vídeo na fila de montagem..."
        patch_state(pid, pick_and_queue)

        _mark_queued_render(pid)
        enqueue_render(pid)

        T.update(stage="review", status="done",
                 detail="Robô terminou: mídia buscada, selecionada e montagem na fila.",
                 message="Robô concluído: todas as cenas têm mídia e o vídeo está na fila de montagem.")

    except Cancelled:
        patch_state(pid, lambda s: s.update({"status": "ready", "message": "Robô cancelado.", "cancel_requested": False}))
        T.log("Robô cancelado por você.", "warn")
    except Exception as exc:
        err = str(exc)
        patch_state(pid, lambda s: s.update({"status": "failed", "error": err, "message": err}))
        T.update(stage="search", status="failed", detail=err[:200], log=err[:500], level="error")
    finally:
        ACTIVE_JOBS.discard(pid)


@app.post("/api/projects/{project_id}/auto-media")
def auto_media_all(project_id: str, background_tasks: BackgroundTasks):
    """Modo robô PODEROSO: busca mídia em TODAS as cenas (multi-fonte paralela),
    recupera cenas vazias com variações de consulta, extrai quadros do YouTube
    automaticamente quando for a única opção, escolhe a melhor mídia de cada cena
    e já coloca o vídeo na fila de montagem. Sem necessidade de revisão manual."""
    state = read_state(project_id)
    if project_id in ACTIVE_JOBS or state.get("status") in ("searching", "rendering", "queued_render"):
        raise HTTPException(status_code=409, detail="O robô já está trabalhando neste projeto.")
    if not state.get("scenes"):
        raise HTTPException(status_code=400, detail="O projeto não tem cenas para buscar mídia.")
    if not settings_sources(state):
        raise HTTPException(status_code=400, detail="Configure pelo menos uma fonte de mídia na aba Mídia antes de ativar o robô.")

    background_tasks.add_task(robust_auto_media_task, project_id)
    return {"ok": True, "message": "Robô PODEROSO ativado: busca agressiva, seleção automática e montagem em andamento."}


def settings_sources(state: dict[str, Any]) -> bool:
    """Verifica se o projeto tem pelo menos uma fonte de mídia configurada."""
    settings = state.get("settings") or {}
    sources = settings.get("sources") or []
    return bool(sources)


# ------------------------------------------------------------------ Módulo CENAS (filmagem real - cadeia de prioridade)

class ScenePlanBody(BaseModel):
    srt_text: str | None = None
    texto: str | None = None
    idioma: str = "auto"
    max_cenas: int = 60
    usar_llm: bool = True


class ScenePlanSearchBody(BaseModel):
    scene_id: str
    query: str | None = None
    provedor: str | None = None
    modo_busca: str = "padrao"  # padrao | moderado | severo


class ScenePickBody(BaseModel):
    scene_id: str
    provedor: str
    asset_id: str
    opcao_idx: int = 0


@app.post("/api/scenes/plan")
def scenes_plan(body: ScenePlanBody):
    """Divide um SRT/roteiro em cenas e gera consultas de busca para cada uma."""
    texto = body.srt_text or body.texto or ""
    if not texto.strip():
        raise HTTPException(status_code=400, detail="Informe um SRT ou roteiro.")
    cenas = scene_planner.planejar_cenas(
        texto, idioma=body.idioma, max_cenas=body.max_cenas, usar_llm=body.usar_llm
    )
    return {"cenas": cenas, "total": len(cenas)}


@app.post("/api/scenes/search")
async def scenes_search(body: ScenePlanSearchBody):
    """Busca mídia para uma cena específica usando cadeia de prioridade."""
    query = body.query or ""
    if not query:
        raise HTTPException(status_code=400, detail="Informe um termo de busca.")

    provedores_ordem = ["wikimedia", "nasa", "nara", "openverse", "pexels", "pixabay", "youtube"]
    if body.provedor:
        provedores_ordem = [body.provedor] + [p for p in provedores_ordem if p != body.provedor]

    resultados = []
    for nome in provedores_ordem:
        prov = media_providers.get_provider(nome)
        if not prov or not prov.is_ready():
            continue
        try:
            lista = await prov.search(query, per=6, media_type="video")
            for item in lista:
                resultados.append(item)
            if resultados:
                break  # para no primeiro provedor que atender (modo padrao)
        except Exception:
            continue

    if body.modo_busca == "severo" and not resultados:
        return {"resultados": [], "total": 0, "para_conferir": True, "mensagem": "Nenhum resultado aceitável em modo severo."}

    return {"resultados": resultados, "total": len(resultados)}


@app.post("/api/projects/{project_id}/scenes/plan-from-srt")
def scenes_plan_from_srt(project_id: str, body: ScenePlanBody):
    """Planeja cenas a partir do SRT de um projeto e salva no estado."""
    state = read_state(project_id)
    srt_name = state.get("srt_file")
    if not srt_name:
        raise HTTPException(status_code=400, detail="O projeto não tem SRT associado.")
    srt_path = project_dir(project_id) / srt_name
    if not srt_path.exists():
        raise HTTPException(status_code=404, detail="Arquivo SRT não encontrado no projeto.")
    srt_text = srt_path.read_text(encoding="utf-8-sig", errors="replace")
    cenas = scene_planner.planejar_cenas(
        srt_text, idioma=body.idioma, max_cenas=body.max_cenas, usar_llm=body.usar_llm
    )
    def fn(s: dict[str, Any]) -> None:
        s.setdefault("cenas_planejadas", cenas)
        s["cenas_planejadas_total"] = len(cenas)
        s["cenas_planejadas_idioma"] = body.idioma
        s["updated_at"] = now_iso()
    patch_state(project_id, fn)
    return {"cenas": cenas, "total": len(cenas)}


@app.get("/api/projects/{project_id}/scenes/plan")
def scenes_get_plan(project_id: str):
    """Devolve as cenas planejadas de um projeto."""
    state = read_state(project_id)
    return {"cenas": state.get("cenas_planejadas", []), "total": state.get("cenas_planejadas_total", 0)}


@app.post("/api/projects/{project_id}/scenes/pick-from-provider")
def scenes_pick_from_provider(project_id: str, body: ScenePickBody):
    """Escolhe um asset de um provedor para uma cena (registra licença para créditos)."""
    state = read_state(project_id)

    def fn(s: dict[str, Any]) -> None:
        cenas = s.setdefault("cenas_escolhidas", [])
        for c in cenas:
            if c.get("scene_id") == body.scene_id:
                c.update({"provedor": body.provedor, "asset_id": body.asset_id, "opcao_idx": body.opcao_idx, "status": "selecionado"})
                break
        else:
            cenas.append({"scene_id": body.scene_id, "provedor": body.provedor, "asset_id": body.asset_id, "opcao_idx": body.opcao_idx, "status": "selecionado"})
        s["updated_at"] = now_iso()
    patch_state(project_id, fn)
    return {"ok": True}


@app.get("/api/providers/media")
def list_media_providers_route():
    """Devolve o status de cada provedor de mídia."""
    return {"providers": [p.public_meta() for p in media_providers.PROVIDERS]}


@app.post("/api/projects/{project_id}/scenes/buscar-cadeia")
async def scenes_buscar_cadeia(project_id: str, body: SceneSearchBody):
    """Busca mídia para uma cena usando a cadeia de prioridade configurada no projeto."""
    state = read_state(project_id)
    cfg = state.get("settings", {})
    cenas_config = cfg.get("cenas", {}) if isinstance(cfg, dict) else {}
    prioridade = cenas_config.get("prioridade", ["youtube_video", "youtube_clipe", "bancos", "ia"])
    bancos = cenas_config.get("bancos", ["wikimedia", "nasa", "nara", "openverse", "pexels", "pixabay"])
    somente_cc = cenas_config.get("youtube", {}).get("somente_creative_commons", True)
    modo_busca = cenas_config.get("modo_busca", "padrao")

    mapa_provedores = {
        "wikimedia": "wikimedia", "nasa": "nasa", "nara": "nara",
        "openverse": "openverse", "pexels": "pexels", "pixabay": "pixabay", "youtube": "youtube",
    }
    ordem = [mapa_provedores[b] for b in bancos if b in mapa_provedores and media_providers.get_provider(b).is_ready()]

    query = body.query or ""
    if not query:
        raise HTTPException(status_code=400, detail="Informe um termo de busca.")

    resultados = []
    for nome in ordem:
        prov = media_providers.get_provider(nome)
        if not prov:
            continue
        try:
            kwargs = {}
            if nome == "youtube":
                kwargs["somente_creative_commons"] = somente_cc
            lista = await prov.search(query, per=6, media_type="video", **kwargs)
            for item in lista:
                resultados.append(item)
            if modo_busca == "padrao" and resultados:
                break
        except Exception:
            continue

    severo = modo_busca == "severo"
    return {
        "resultados": resultados,
        "total": len(resultados),
        "para_conferir": severo and not resultados,
        "provedores_tentados": ordem,
    }


@app.post("/api/projects/{project_id}/render")
def start_render(project_id: str):
    position = queue_project_render(project_id)
    return {"ok": True, "status": "queued_render", "queue_position": position}


class RenderBatchBody(BaseModel):
    ids: list[str] | None = None  # vazio = todos os projetos prontos para montar


@app.post("/api/projects/render-batch")
def render_batch(body: RenderBatchBody | None = None):
    """Coloca vários projetos na fila de montagem de uma vez (a fila roda um por vez, do mais antigo ao mais novo).

    Sem `ids`, enfileira todos os projetos com status "ready" que já têm mídia nas cenas.
    """
    ids = list(dict.fromkeys(body.ids)) if body and body.ids else None
    if ids is None:
        ready: list[tuple[str, str]] = []
        for folder in DATA_DIR.iterdir():
            if folder.is_dir() and re.fullmatch(r"[a-f0-9]{32}", folder.name):
                try:
                    st = read_state(folder.name)
                except Exception:
                    continue
                if st.get("status") == "ready":
                    ready.append((st.get("created_at") or "", folder.name))
        ids = [pid for _, pid in sorted(ready)]
    queued: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for pid in ids:
        try:
            queued.append({"id": pid, "queue_position": queue_project_render(pid)})
        except HTTPException as exc:
            skipped.append({"id": pid, "reason": exc.detail})
    return {"ok": True, "queued": queued, "skipped": skipped}


@app.get("/api/render-queue")
def render_queue():
    """O que está montando agora e o que espera na fila."""
    return render_queue_snapshot()


@app.post("/api/projects/{project_id}/cancel")
def cancel_job(project_id: str):
    state = read_state(project_id)
    if state.get("status") not in ("rendering", "queued_render", "searching") and project_id not in ACTIVE_JOBS:
        raise HTTPException(status_code=409, detail="Nada em andamento para cancelar.")
    patch_state(project_id, lambda s: s.update({"cancel_requested": True}))
    return {"ok": True}


@app.post("/api/projects/{project_id}/capcut")
def start_capcut(project_id: str, background_tasks: BackgroundTasks):
    state = read_state(project_id)
    if project_id in ACTIVE_JOBS or state.get("status") in ("rendering", "queued_render", "searching"):
        raise HTTPException(status_code=409, detail="Aguarde o robô terminar para exportar o projeto do CapCut.")
    if not any(s.get("options") for s in state.get("scenes", [])):
        raise HTTPException(status_code=400, detail="Nenhuma cena tem mídia para exportar.")
    patch_state(project_id, lambda s: s.update({"capcut": {"status": "building"}, "cancel_requested": False}))
    background_tasks.add_task(run_capcut_job, project_id)
    return {"ok": True}


@app.get("/api/projects/{project_id}/capcut/download")
def download_capcut(project_id: str):
    state = read_state(project_id)
    cap = state.get("capcut", {})
    if cap.get("status") != "ready" or not cap.get("file"):
        raise HTTPException(status_code=409, detail="O projeto do CapCut ainda não está pronto.")
    path = project_dir(project_id) / cap["file"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="Pacote do CapCut não encontrado no armazenamento.")
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", state.get("title", "projeto"))[:50]
    return FileResponse(path, media_type="application/zip", filename=f"capcut_{safe}.zip")


@app.post("/api/projects/{project_id}/capcut-draft")
def generate_capcut_draft(project_id: str):
    """Gera um arquivo .js de rascunho do CapCut (Jianying) para importação direta."""
    state = read_state(project_id)
    if project_id in ACTIVE_JOBS or state.get("status") in ("rendering", "queued_render", "searching"):
        raise HTTPException(status_code=409, detail="Aguarde o robô terminar antes de exportar o draft.")
    if not any(s.get("options") for s in state.get("scenes", [])):
        raise HTTPException(status_code=400, detail="Nenhuma cena tem mídia para exportar.")
    try:
        result = capcut_draft.build_capcut_draft_js(project_id)
        return {"ok": True, "file": result["name"], "size_bytes": result["size_bytes"],
                "draft_name": result["draft_name"], "duration_us": result["duration_us"]}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Não consegui gerar o draft: {str(exc)[:200]}")


@app.get("/api/projects/{project_id}/capcut-draft/download")
def download_capcut_draft(project_id: str):
    """Baixa o arquivo .js do draft do CapCut."""
    state = read_state(project_id)
    files = sorted(DRAFTS_DIR.glob("*.js"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        raise HTTPException(status_code=404, detail="Nenhum draft do CapCut encontrado. Gere primeiro.")
    path = files[0]
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", state.get("title", "projeto"))[:50]
    return FileResponse(path, media_type="application/javascript", filename=f"capcut_draft_{safe}.js")


@app.get("/api/projects/{project_id}/download")
def download_final(project_id: str):
    state = read_state(project_id)
    output_name = state.get("output_file")
    if state.get("status") != "complete" or not output_name:
        raise HTTPException(status_code=409, detail="O vídeo ainda não está pronto.")
    path = project_dir(project_id) / output_name
    if not path.exists():
        raise HTTPException(status_code=404, detail="Arquivo final não encontrado no armazenamento.")
    safe_title = re.sub(r"[^A-Za-z0-9_-]+", "_", state.get("title", "video"))[:50]
    return FileResponse(path, media_type="video/mp4", filename=f"{safe_title}.mp4")


@app.get("/api/projects/{project_id}/video")
def stream_final(project_id: str):
    """Mesmo arquivo do download, mas para tocar no player da página."""
    state = read_state(project_id)
    path = project_dir(project_id) / (state.get("output_file") or "video_final.mp4")
    if not path.exists():
        raise HTTPException(status_code=404, detail="Vídeo ainda não gerado.")
    return FileResponse(path, media_type="video/mp4")


@app.delete("/api/projects/{project_id}")
def delete_project(project_id: str):
    if project_id in ACTIVE_JOBS:
        raise HTTPException(status_code=409, detail="Cancele o que está em andamento antes de apagar.")
    shutil.rmtree(project_dir(project_id), ignore_errors=True)
    return {"ok": True}


# ------------------------------------------------------------------ créditos, biblioteca do canal, cotas, storyboard, fila e useapi.net

@app.get("/api/ai/quota")
def ai_quota_route():
    """Quanto cada IA e cada banco de mídia foi usado hoje, e o que está pausado por limite."""
    return quota_tracker.snapshot(ai_providers.blocked_snapshot())


@app.get("/api/projects/{project_id}/credits")
def project_credits_route(project_id: str):
    """Créditos e licenças da mídia que o vídeo usa, com o texto pronto para a descrição do YouTube."""
    report = credits.build(project_id)
    return {**report, "text": credits.to_text(report)}


@app.get("/api/projects/{project_id}/credits.txt")
def project_credits_txt_route(project_id: str):
    report = credits.build(project_id)
    text = credits.to_text(report)
    if report["warnings"]:
        text += "\n\n--- Conferir antes de publicar ---\n" + "\n".join(f"- {w}" for w in report["warnings"])
    return PlainTextResponse(text + "\n", headers={"Content-Disposition": 'attachment; filename="creditos.txt"'})


# ----- biblioteca do canal

class LibraryKeywordsBody(BaseModel):
    keywords: list[str]


@app.get("/api/channel-library")
def channel_library_list(q: str = "", type: str = ""):
    return channel_library.list_items(q, type)


@app.delete("/api/channel-library/{item_id}")
def channel_library_delete(item_id: str):
    if not channel_library.delete(item_id):
        raise HTTPException(status_code=404, detail="Item não encontrado na biblioteca.")
    return {"ok": True}


@app.patch("/api/channel-library/{item_id}")
def channel_library_keywords(item_id: str, body: LibraryKeywordsBody):
    entry = channel_library.update_keywords(item_id, body.keywords)
    if not entry:
        raise HTTPException(status_code=404, detail="Item não encontrado na biblioteca.")
    return entry


@app.get("/api/channel-library/{item_id}/file")
def channel_library_file(item_id: str):
    path = channel_library.file_path(item_id)
    if not path:
        raise HTTPException(status_code=404, detail="Arquivo não encontrado.")
    return FileResponse(path)


@app.get("/api/channel-library/{item_id}/thumb")
def channel_library_thumb(item_id: str):
    path = channel_library.file_path(item_id, thumb=True) or channel_library.file_path(item_id)
    if not path:
        raise HTTPException(status_code=404, detail="Miniatura não encontrada.")
    return FileResponse(path)


@app.post("/api/projects/{project_id}/library-save")
def project_library_save(project_id: str):
    """Guarda na biblioteca do canal a mídia de todas as cenas já montadas."""
    state = read_state(project_id)
    saved = channel_library.save_project(project_id, state)
    if not saved:
        raise HTTPException(status_code=400, detail="Nenhuma cena tem arquivo montado ainda. Monte o vídeo primeiro.")
    return {"ok": True, "saved": saved}


# ----- storyboard

class LockBody(BaseModel):
    locked: bool


class RedoWeakBody(BaseModel):
    threshold: int | None = None


def _option_summary(index: int, option: dict[str, Any]) -> dict[str, Any]:
    return {
        "index": index, "thumbnail": option.get("thumbnail"), "provider": option.get("provider"), "media_type": option.get("media_type"),
        "score": option.get("media_match_score"), "reason": option.get("media_match_reason") or "",
        "status": option.get("media_match_status"), "defect": option.get("media_defect"), "preview_only": bool(option.get("preview_only")),
        "from_library": bool(option.get("from_library")), "license": credits.classify(option),
        "title": option.get("title") or "", "source_url": option.get("source_url") or "",
    }


@app.get("/api/projects/{project_id}/storyboard")
def project_storyboard(project_id: str, threshold: int | None = None):
    state = read_state(project_id)
    limit = int(threshold if threshold is not None else state["settings"].get("ai_min_score", 70))
    rows, weak = [], 0
    for number, scene in enumerate(sorted(state.get("scenes", []), key=lambda s: float(s.get("start") or 0)), 1):
        options = scene.get("options") or []
        try:
            selected = int(scene.get("selected", 0))
        except (TypeError, ValueError):
            selected = 0
        chosen = options[selected] if 0 <= selected < len(options) and not options[selected].get("preview_only") else None
        score = chosen.get("media_match_score") if chosen else None
        if chosen is None:
            level = "sem_midia"
        elif score is not None and score < limit and not chosen.get("from_library"):
            level = "fraca"
        else:
            level = "ok"
        if level != "ok" and not scene.get("locked"):
            weak += 1
        rows.append({
            "id": scene["id"], "number": number, "start": scene.get("start"), "end": scene.get("end"), "text": scene.get("text", ""),
            "locked": bool(scene.get("locked")), "level": level, "selected": selected if chosen else -1,
            "score": score, "reason": (chosen or {}).get("media_match_reason") or "", "plan": (scene.get("ai_plan") or {}).get("descricao", ""),
            "prompt_image": scene.get("prompt_image", ""), "options": [_option_summary(i, o) for i, o in enumerate(options[:10])],
            "youtube_pending": bool(youtube_director.pending_suggestion(scene)),
        })
    return {"scenes": rows, "threshold": limit, "weak": weak, "status": state.get("status")}


@app.post("/api/projects/{project_id}/scenes/{scene_id}/lock")
def lock_scene(project_id: str, scene_id: str, body: LockBody):
    def fn(s: dict[str, Any]) -> None:
        _find_scene(s, scene_id)["locked"] = bool(body.locked)
        s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
    patch_state(project_id, fn)
    return {"ok": True, "locked": body.locked}


@app.post("/api/projects/{project_id}/redo-weak")
def redo_weak_scenes(project_id: str, body: RedoWeakBody, background_tasks: BackgroundTasks):
    """Refaz a busca só das cenas sem mídia ou com nota baixa. Cenas travadas ficam como estão."""
    state = read_state(project_id)
    if project_id in ACTIVE_JOBS or state.get("status") in ("searching", "rendering", "queued_render"):
        raise HTTPException(status_code=409, detail="O robô já está trabalhando neste projeto.")
    board = project_storyboard(project_id, body.threshold)
    ids = {r["id"] for r in board["scenes"] if r["level"] != "ok" and not r["locked"]}
    if not ids:
        raise HTTPException(status_code=400, detail="Nenhuma cena fraca para refazer (as travadas são ignoradas).")
    patch_state(project_id, lambda s: s.update({"status": "searching", "message": f"Refazendo a busca de {len(ids)} cenas fracas..."}))
    background_tasks.add_task(analyze_empty_scenes, project_id, ids)
    return {"ok": True, "count": len(ids)}


# ----- fila de projetos

class AutoQueueBody(BaseModel):
    project_ids: list[str]
    render: bool = False


class AutoQueueCancelBody(BaseModel):
    project_id: str


@app.get("/api/auto-queue")
def auto_queue_status():
    return auto_queue.snapshot()


@app.post("/api/auto-queue")
def auto_queue_add(body: AutoQueueBody):
    ids: list[str] = []
    for candidate in body.project_ids:
        try:
            read_state(candidate)
            ids.append(candidate)
        except HTTPException:
            continue
    if not ids:
        raise HTTPException(status_code=400, detail="Escolha pelo menos um projeto existente.")
    auto_queue.add(ids, body.render)
    return auto_queue.snapshot()


@app.post("/api/auto-queue/cancel")
def auto_queue_cancel(body: AutoQueueCancelBody):
    return {"ok": auto_queue.cancel(body.project_id)}


@app.post("/api/auto-queue/clear")
def auto_queue_clear():
    return {"removed": auto_queue.clear_finished()}


@app.post("/api/auto-queue/pause")
def auto_queue_pause(body: LockBody):
    auto_queue.set_paused(body.locked)  # reaproveita o corpo {locked: bool}: true = pausar
    return auto_queue.snapshot()


# ----- useapi.net (Google Flow API de terceiros)

class UseapiConfigBody(BaseModel):
    ativo: bool = False
    email: str = ""
    image_model: str = useapi_client.DEFAULT_IMAGE_MODEL
    video_model: str = useapi_client.DEFAULT_VIDEO_MODEL


def _useapi_config() -> dict[str, Any]:
    cfg = project_config.load_system_config().get("useapi", {}) or {}
    return {"ativo": bool(cfg.get("ativo")), "email": cfg.get("email", ""),
            "image_model": useapi_client.image_model(), "video_model": useapi_client.video_model(),
            "has_token": useapi_client.has_token(), "ultimo_status": cfg.get("ultimo_status", ""),
            "image_models": list(useapi_client.IMAGE_MODELS), "video_models": list(useapi_client.VIDEO_MODELS)}


@app.get("/api/useapi/config")
def useapi_get_config():
    return _useapi_config()


@app.post("/api/useapi/config")
def useapi_save_config(body: UseapiConfigBody):
    image_model = body.image_model if body.image_model in useapi_client.IMAGE_MODELS else useapi_client.DEFAULT_IMAGE_MODEL
    video_model = body.video_model if body.video_model in useapi_client.VIDEO_MODELS else useapi_client.DEFAULT_VIDEO_MODEL
    project_config.update_system_config({"useapi": {"ativo": body.ativo, "email": body.email.strip()[:120],
                                                    "image_model": image_model, "video_model": video_model}})
    return _useapi_config()


@app.get("/api/useapi/status")
def useapi_status():
    """Diagnóstico em etapas: ativado, token, token válido e conta do Google Flow conectada."""
    cfg = _useapi_config()
    steps: list[dict[str, Any]] = []
    out: dict[str, Any] = {"etapas": steps, "contas": [], "ultimo_status": ""}

    def step(ok: bool, title: str, help_text: str = "") -> bool:
        steps.append({"ok": ok, "titulo": title, "ajuda": "" if ok else help_text})
        return ok

    step(cfg["ativo"], "useapi.net ativado no app", "Ligue 'Usar useapi.net' e salve. Com ele ligado, o Flow Agent fica em segundo plano.")
    if not step(cfg["has_token"], "Token do useapi.net configurado", "Crie a conta em useapi.net, copie o token e cole em Chaves de API → useapi.net."):
        return out
    try:
        accounts = useapi_client.accounts()
    except RuntimeError as exc:
        out["ultimo_status"] = str(exc)[:200]
        step(False, "Token aceito pelo useapi.net", str(exc)[:240])
        return out
    step(True, "Token aceito pelo useapi.net")
    out["contas"] = [str(useapi_client._find(a, "email") or "?") for a in accounts]
    step(bool(accounts), f"Conta do Google Flow conectada ({len(accounts)})",
         "No painel do useapi.net, conecte sua conta do Google Flow (o login é feito lá, em cerca de 1 minuto).")
    out["ultimo_status"] = "pronto" if accounts else "sem conta"
    try:
        project_config.update_system_config({"useapi": {"ultimo_status": out["ultimo_status"]}})
    except Exception:
        pass
    return out


@app.on_event("startup")
def _resume_auto_queue() -> None:
    auto_queue.configure(analyze=analyze_project, render=queue_project_render, status=read_state)
    if auto_queue.recover() or any(i["status"] == "pending" for i in auto_queue.snapshot()["items"]):
        auto_queue.start()
