"""YouTube no Diretor de IA.

Para as cenas que os bancos não resolveram: busca no YouTube → confere quadros reais
dos candidatos → o Gemini (grátis) assiste ao vídeo e marca o trecho exato.

Importação automática só quando o usuário liga a opção e a licença Creative Commons
aparece nos metadados do próprio vídeo. Nos demais casos o trecho fica como sugestão,
esperando a confirmação de direitos.
"""
from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path
from typing import Any

import ai_director
import ai_providers
import providers
import youtube_mgr
from store import Cancelled, Tracker, ffmpeg_path, patch_state, probe_media, project_dir, read_state

MODES = ("suggest", "cc_auto", "off")
SUGGESTION = "youtube_suggestion"
PRE_SCORE = 45  # nota mínima dos quadros para valer gastar cota assistindo ao vídeo
PER_SCENE = 2   # vídeos assistidos, no máximo, por cena
LICENSE_CC = "Creative Commons Atribuição (CC BY) no YouTube · credite o canal e o link"
LICENSE_STANDARD = "Licença padrão do YouTube · use somente com autorização do dono"


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.getenv(name, "") or default)))
    except ValueError:
        return default


def has_ai() -> bool:
    """Assistir ao vídeo exige Gemini (grátis) ou OpenRouter (roteador gratuito)."""
    return bool(ai_providers.key_for("gemini") or ai_providers.key_for("openrouter"))


def selected_in(settings: dict[str, Any]) -> bool:
    return settings.get("youtube_mode", "suggest") != "off" and any(
        str(s).startswith("youtube") for s in settings.get("sources") or [])


def needs_youtube(scene: dict[str, Any]) -> bool:
    options = scene.get("options") or []
    if any(o.get("local_file") or o.get("media_match_status") == "approved" for o in options):
        return False
    return scene.get("status") == "needs_prompt" or any(o.get("media_match_status") == "best_available" for o in options)


def pending_suggestion(scene: dict[str, Any]) -> bool:
    return any(o.get("media_match_status") == SUGGESTION for o in scene.get("options") or [])


def search(plan: dict[str, Any], settings: dict[str, Any]) -> list[dict[str, Any]]:
    """Candidatos, com os de filtro Creative Commons na frente."""
    queries = [q for q in plan.get("consultas") or [] if q]
    if not queries:
        return []
    orientation = providers.orientation_for(settings.get("ratio", "16:9"))
    longest = _env_int("AI_YT_MAX_VIDEO_SECONDS", 600, 30, 3600)
    found = youtube_mgr.youtube_search(queries[0], per=6, orientation=orientation, cc_only=True)
    if len(found) < 3 and len(queries) > 1:
        found += youtube_mgr.youtube_search(queries[1], per=6, orientation=orientation, cc_only=True)
    seen: set[str] = set()
    regular = youtube_mgr.youtube_search(queries[0], per=6, orientation=orientation)

    def usable(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for item in items:
            vid = item.get("video_id")
            duration = float(item.get("duration") or 0)
            if not vid or vid in seen or (duration and not 5 <= duration <= longest):
                continue
            seen.add(vid)
            # Quadros que o próprio YouTube tira do meio do vídeo (a capa pode enganar).
            out.append({**item, "preview_frames": [f"https://i.ytimg.com/vi/{vid}/hq{n}.jpg" for n in (1, 2, 3)]})
        return out
    return usable(found)[:4] + usable(regular)[:4]


def analyze(scene: dict[str, Any], plan: dict[str, Any], candidate: dict[str, Any], settings: dict[str, Any],
            context: str, budget: dict[str, int], check=None) -> dict[str, Any] | None:
    """Assiste a um candidato. Devolve a opção com o trecho marcado, ou None se não servir."""
    info = youtube_mgr.youtube_video_info(candidate["download_url"])
    longest = _env_int("AI_YT_MAX_VIDEO_SECONDS", 600, 30, 3600)
    if not 0 < info["duration"] <= longest:
        return None
    budget["left"] -= 1
    avoid = ", ".join(plan.get("evitar") or [])
    match = youtube_mgr.locate_youtube_moment(
        candidate["download_url"], str(scene.get("text") or ""), max_seconds=settings.get("max_video_seconds", 10),
        context=context, visual=f"{plan.get('descricao', '')}" + (f" | Evitar: {avoid}" if avoid else ""),
        source_duration=info["duration"], check=check,
    )
    score = round(match["confidence"] * 100)
    if score < int(settings.get("ai_min_score", 70)):
        return None
    return {
        **candidate, "photographer": info["channel"], "youtube_cc": info["cc"],
        "license": LICENSE_CC if info["cc"] else LICENSE_STANDARD,
        "yt_match": match, "media_match_score": score,
        "media_match_reason": match.get("reason") or match.get("visual_summary") or "Trecho localizado pela IA.",
        "media_match_model": match.get("model", ""), "relevance_verified": True,
        "media_match_status": SUGGESTION, "preview_only": True,
    }


def import_clip(pid: str, scene_id: str, url: str, match: dict[str, Any], license_text: str,
                channel: str = "YouTube") -> dict[str, Any]:
    """Baixa só o trecho marcado, extrai um quadro dele e seleciona na cena."""
    state = read_state(pid)
    settings = state.get("settings") or {}
    max_seconds = max(1, min(10, int(settings.get("max_video_seconds", 10))))
    folder = project_dir(pid)
    uploads = folder / "uploads"
    uploads.mkdir(exist_ok=True)
    name = f"yt_scene_{uuid.uuid4().hex[:10]}.mp4"
    thumb_name = f"yt_scene_{uuid.uuid4().hex[:10]}.jpg"
    dest, thumb = uploads / name, uploads / thumb_name
    ffmpeg = ffmpeg_path()
    try:
        youtube_mgr.download_youtube_clip(url, dest, match["start_seconds"], match["duration"], max_duration=max_seconds)
        info = probe_media(dest)
        if not ffmpeg or not Path(ffmpeg).exists():
            raise RuntimeError("FFmpeg não está disponível para extrair o quadro do trecho.")
        length = float(info.get("duration") or 0)
        try:
            offset = float(match.get("frame_offset_seconds", length / 2))
        except (TypeError, ValueError):
            offset = length / 2
        offset = max(0.0, min(max(0.0, length - 0.05), offset))
        subprocess.run([str(ffmpeg), "-y", "-ss", f"{offset:.3f}", "-i", str(dest), "-vf", "scale=1280:-2",
                        "-frames:v", "1", "-q:v", "2", str(thumb)], capture_output=True, text=True, timeout=90, check=True)
        if not thumb.exists() or thumb.stat().st_size < 1024:
            raise RuntimeError("O FFmpeg não conseguiu salvar o quadro do trecho escolhido.")
    except Exception:
        dest.unlink(missing_ok=True)
        thumb.unlink(missing_ok=True)
        raise

    score = round(float(match.get("confidence") or 0) * 100)
    common = {
        "source_url": match["url"], "photographer": channel, "license": license_text,
        "thumbnail": f"/api/projects/{pid}/files/{thumb_name}", "width": info.get("width"), "height": info.get("height"),
        "source_start_seconds": match["start_seconds"], "source_end_seconds": match["end_seconds"],
        "media_match_score": score, "relevance_verified": True, "media_match_status": "approved",
        "media_match_reason": match.get("reason") or match.get("visual_summary") or "Trecho localizado pela IA.",
    }
    video = {**common, "id": name, "provider": "YouTube · trecho localizado", "media_type": "video",
             "download_url": match["url"], "local_file": f"uploads/{name}", "duration": length}
    frame = {**common, "id": thumb_name, "provider": "YouTube · quadro extraído", "media_type": "image",
             "download_url": "", "local_file": f"uploads/{thumb_name}", "duration": None}

    def save(s: dict[str, Any]) -> None:
        sc = next(x for x in s["scenes"] if x["id"] == scene_id)
        sc["options"] = [video, frame] + [
            o for o in sc.get("options", [])
            if not (str(o.get("provider", "")).startswith("YouTube") and o.get("preview_only"))
        ]
        wants_image = sc.get("target_media_type") == "image" or settings.get("media_pref") == "image"
        sc.update({"selected": 1 if wants_image else 0, "status": "found", "youtube_match": match})
        s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1

    updated = patch_state(pid, save)
    return {"scene": next(x for x in updated["scenes"] if x["id"] == scene_id), "option": video,
            "frame_option": frame, "match": match}


def _save_suggestion(pid: str, scene_id: str, option: dict[str, Any]) -> None:
    def save(s: dict[str, Any]) -> None:
        sc = next(x for x in s["scenes"] if x["id"] == scene_id)
        options = sc.get("options") or []
        selected = int(sc.get("selected", -1))
        current = options[selected] if 0 <= selected < len(options) else None
        options = [option] + [o for o in options if not (o.get("preview_only") and o.get("video_id") == option.get("video_id"))]
        sc["options"] = options
        sc["selected"] = options.index(current) if current in options else -1
        s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
    patch_state(pid, save)


def run(pid: str, T: Tracker, scene_ids: set[str], bible: dict[str, Any] | None = None) -> dict[str, int]:
    totals = {"imported": 0, "suggested": 0}
    state = read_state(pid)
    settings, scenes = state["settings"], state["scenes"]
    if not selected_in(settings):
        return totals
    targets = [(i, s) for i, s in enumerate(scenes) if s["id"] in scene_ids and needs_youtube(s)]
    if not targets:
        return totals
    if not has_ai():
        T.log("YouTube: cadastre GEMINI_API_KEY (grátis) para a IA assistir aos vídeos e achar o trecho.", "warn", stage="search")
        return totals

    budget = {"left": _env_int("AI_YT_MAX_ANALYSES", 15, 0, 200)}
    failures = 0
    for index, scene in targets:
        T.check()
        if budget["left"] <= 0:
            T.log("YouTube: limite de vídeos analisados nesta execução atingido (AI_YT_MAX_ANALYSES).", "warn", stage="search")
            break
        if failures >= 3:
            T.log("YouTube: três falhas seguidas; parei de analisar vídeos nesta execução.", "warn", stage="search")
            break
        T.update(stage="search", status="running", detail=f"YouTube: cena {index + 1}",
                 message=f"Procurando no YouTube o trecho certo para a cena {index + 1}")
        plan = scene.get("ai_plan") or ai_director.local_plan(scene.get("text", ""), settings.get("search_lang", "auto"))
        context = " ".join(str(s.get("text") or "") for s in scenes[max(0, index - 2):index + 3])
        if bible:
            context = f"{bible.get('tema', '')} {bible.get('epoca', '')} {bible.get('local', '')}. {context}"
        try:
            candidates = search(plan, settings)
            if not candidates:
                continue
            report = ai_director.judge([{"key": "y1", "text": scene.get("text", ""), "plan": plan, "options": candidates}],
                                       bible, check=T.check)["y1"]
            if not report.get("checked"):
                failures += 1
                T.log(f"YouTube, cena {index + 1}: não deu para conferir os quadros. {report.get('error', '')[:160]}", "warn", stage="search")
                continue
        except Cancelled:
            raise
        except Exception as exc:
            failures += 1
            T.log(f"YouTube, cena {index + 1}: busca falhou ({str(exc)[:160]}).", "warn", stage="search")
            continue

        cc_first = settings.get("youtube_mode") == "cc_auto"
        good = [c for c in candidates if (c.get("media_match_score") or 0) >= PRE_SCORE]
        good.sort(key=lambda c: (cc_first and bool(c.get("youtube_cc_hint")), c.get("media_match_score") or 0), reverse=True)
        for candidate in good[:PER_SCENE]:
            if budget["left"] <= 0:
                break
            T.check()
            try:
                option = analyze(scene, plan, candidate, settings, context, budget, check=T.check)
                failures = 0
            except Cancelled:
                raise
            except youtube_mgr.NoMoment:
                failures = 0
                continue
            except Exception as exc:
                failures += 1
                T.log(f"YouTube, cena {index + 1}: não consegui analisar um vídeo ({str(exc)[:160]}).", "warn", stage="search")
                continue
            if not option:
                continue
            match = option["yt_match"]
            span = f"{int(match['start_seconds'])}s a {int(match['end_seconds'] + 0.5)}s"
            if cc_first and option["youtube_cc"]:
                try:
                    import_clip(pid, scene["id"], match["url"], match, LICENSE_CC, option["photographer"])
                    totals["imported"] += 1
                    T.log(f"Cena {index + 1}: trecho Creative Commons importado do YouTube ({span}).", stage="search")
                    break
                except Exception as exc:
                    T.log(f"Cena {index + 1}: o download do YouTube falhou ({str(exc)[:160]}). Ficou como sugestão.", "warn", stage="search")
            _save_suggestion(pid, scene["id"], option)
            totals["suggested"] += 1
            T.log(f"Cena {index + 1}: trecho encontrado no YouTube ({span}); aguardando sua confirmação.", stage="search")
            break
    return totals
