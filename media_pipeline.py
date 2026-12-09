"""Fluxo automático de mídia com o Diretor de IA.

ler roteiro → planejar cenas → buscar nos bancos → a IA olhar as prévias →
buscar de novo o que foi reprovado → se ainda faltar: deixar o prompt pronto ou
gerar no Flow.
"""
from __future__ import annotations

import os
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import ai_director
import ai_providers
import channel_library
import flow
import flow_agent_client
import useapi_client
import media_quality
import providers
import youtube_director
from scenes import assign_media_targets
from store import Tracker, ffmpeg_path, patch_state, probe_media, project_dir, read_state

MISSING_ACTIONS = ("prompt", "best", "flow_image", "flow_video")
BEST_FLOOR = 40  # em "usar a melhor disponível", nunca aceita nota abaixo disto
ARCHIVE_SOURCES = ("wikimedia_image", "wikimedia_video", "openverse_image", "prelinger_video",
                   "nasa_image", "nasa_video", "loc_image", "smithsonian_image")
LIBRARY_SKIP_SCORE = 85  # a biblioteca do canal cobre a cena tão bem que nem precisa consultar os bancos


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.getenv(name, "") or default)))
    except ValueError:
        return default


def _key(option: dict[str, Any]) -> tuple[str, str]:
    return str(option.get("provider")), str(option.get("id"))


def script_text(pid: str, state: dict[str, Any]) -> str:
    if state.get("script_file"):
        try:
            path = project_dir(pid) / state["script_file"]
            if path.exists():
                text = path.read_text(encoding="utf-8-sig", errors="replace").strip()
                if text:
                    return text
        except OSError:
            pass
    return " ".join(str(s.get("text") or "") for s in state.get("scenes", []))


def _plan_fields(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "ai_plan": plan, "query": plan["consultas"][0], "search_queries": plan["consultas"],
        "visual_description": plan["descricao"], "motion_score": plan["movimento"],
        "recommended_media": plan["tipo"], "query_ai_provider": plan["origem"],
        "prompt_image": plan["prompt_imagem"], "prompt_video": plan["prompt_video"],
    }


# ------------------------------------------------------------------ busca e seleção de candidatos

def _search(scene: dict[str, Any], queries: list[str], settings: dict[str, Any], counts: dict[str, int],
            pid: str, usage: dict[str, Any], archive_query: str = "") -> tuple[list[dict[str, Any]], list[str]]:
    target = scene.get("target_media_type")
    kinds = {s["id"]: s["kind"] for s in providers.SOURCES}
    # Fontes do tipo desejado primeiro; YouTube por último (só gera candidatos manuais).
    sources = sorted(settings["sources"], key=lambda s: (s.startswith("youtube"), kinds.get(s) != target))
    budget = settings.get("max_search_requests", 12)
    options: list[dict[str, Any]] = []
    messages: list[str] = []

    def run(main: str, extra: list[str], chosen: list[str], limit: int) -> None:
        local: dict[str, Any] = {}
        try:
            found, notes = providers.search_scene_assets(
                main, chosen, counts, per=settings["per_source"],
                orientation=providers.orientation_for(settings["ratio"]), pref=settings["media_pref"],
                project_id=pid, queries=extra, smart=False, max_requests=limit, usage=local,
                ai_variations=False, primary_first=True,
            )
        except Exception as exc:  # uma cena com erro não derruba as outras
            found, notes = [], [f"Falha na busca: {str(exc)[:140]}"]
        # Cópias: as notas da IA de uma cena não podem vazar para o cache de busca.
        options.extend({**o, **({"from_archive_query": True} if main == archive_query else {})} for o in found)
        messages.extend(notes)
        usage["requests"] = usage.get("requests", 0) + int(local.get("requests", 0))
        usage["limit"] = usage.get("limit", 0) + limit
        usage["limit_reached"] = bool(usage.get("limit_reached") or local.get("limit_reached"))
        usage.setdefault("queries_used", []).extend(local.get("queries_used") or [])

    archive = [s for s in sources if s in ARCHIVE_SOURCES]
    if archive_query and archive:
        used = min(len(archive), max(1, budget // 3))
        run(archive_query, [], archive, used)
        budget = max(1, budget - used)
    if queries:
        run(queries[0], queries[1:], sources, budget)
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for option in options:
        unique.setdefault(_key(option), option)
    return list(unique.values()), messages


def shortlist(options: list[dict[str, Any]], target: str | None, used: set, limit: int,
              avoid: set | frozenset = frozenset()) -> list[dict[str, Any]]:
    """Candidatos que vão para a IA: sem repetidos, tipo desejado primeiro e fontes variadas.

    `avoid` = mídia usada em vídeos recentes: não é proibida, mas fica no fim da fila."""
    pool = [o for o in options if not o.get("preview_only") and not o.get("from_library") and _key(o) not in used]
    pool.sort(key=lambda o: (not o.get("from_archive_query"), o.get("media_type") != target, _key(o) in avoid, -float(o.get("rank") or 0)))
    picked: list[dict[str, Any]] = []
    per_source: dict[str, int] = {}
    for cap in (2, 99):
        for option in pool:
            name = str(option.get("provider"))
            if len(picked) < limit and option not in picked and per_source.get(name, 0) < cap:
                picked.append(option)
                per_source[name] = per_source.get(name, 0) + 1
    return picked


def _order(option: dict[str, Any], target: str | None) -> float:
    return float(option.get("media_match_score") or 0) + (6 if option.get("media_type") == target else 0) + float(option.get("rank") or 0) * 0.3


def _library_hits(work: dict[str, Any], pid: str, used: set, avoid: set) -> list[dict[str, Any]]:
    """Mídia já aprovada em vídeos anteriores do canal que combina com a cena (copiada para o projeto)."""
    plan = work["plan"]
    try:
        entries = channel_library.search(plan["consultas"], plan.get("descricao", ""), work["scene"].get("target_media_type"),
                                         limit=2, avoid=avoid)
    except Exception:
        return []
    hits: list[dict[str, Any]] = []
    for entry in entries:
        if (str(entry.get("provider")), str(entry.get("source_id"))) in used:
            continue
        try:
            hits.append(channel_library.to_option(pid, entry))
        except OSError:
            continue
    return hits


def curate(scenes: list[dict[str, Any]], settings: dict[str, Any], bible: dict[str, Any], pid: str,
           counts: dict[str, int], used: set, T: Tracker | None = None, avoid: set | None = None) -> list[dict[str, Any]]:
    """Busca e confere um pequeno grupo de cenas. Devolve, por cena, os campos a gravar."""
    check = T.check if T else None
    avoid = avoid or set()
    use_library = bool(settings.get("use_library", True))
    quality_filter = bool(settings.get("quality_filter", True))
    verify = bool(settings.get("ai_director", True)) and ai_providers.available()
    threshold = int(settings.get("ai_min_score", 70))
    per_scene = _env_int("AI_CANDIDATES", 6, 2, 12)
    work = [{"scene": s, "plan": s["ai_plan"], "usage": {}, "all": [], "messages": [], "checked": 0,
             "error": "", "model": "", "evaluated": [], "retry": []} for s in scenes]

    def filtered(found: list[dict[str, Any]], notes: list[str]) -> list[dict[str, Any]]:
        if not quality_filter:
            return found
        kept, dropped = media_quality.prefilter(found, settings)
        if dropped:
            why = sorted({r for d in dropped for r in d.get("quality_reasons", [])})
            notes.append(f"Filtro de qualidade: {len(dropped)} mídia(s) descartada(s) ({'; '.join(why)[:140]}).")
        return kept

    def first(w: dict[str, Any]) -> None:
        hits = _library_hits(w, pid, used, avoid) if use_library else []
        w["library_hits"] = len(hits)
        if hits and hits[0].get("library_score", 0) >= LIBRARY_SKIP_SCORE:
            w["all"], w["messages"] = hits, []
            return
        found, notes = _search(w["scene"], w["plan"]["consultas"][:2], settings, counts, pid, w["usage"],
                               w["plan"].get("consulta_arquivo", ""))
        w["all"], w["messages"] = hits + filtered(found, notes), notes

    def second(w: dict[str, Any]) -> None:
        found, notes = _search(w["scene"], w["retry"], settings, counts, pid, w["usage"])
        found = filtered(found, notes)
        known = {_key(o) for o in w["all"]}
        w["new"] = [o for o in found if _key(o) not in known]
        w["all"] += w["new"]
        w["messages"] += notes

    def evaluate(items: list[tuple[dict[str, Any], list[dict[str, Any]]]]) -> None:
        entries = [{"key": f"s{i + 1}", "text": w["scene"].get("text", ""), "plan": w["plan"], "options": c}
                   for i, (w, c) in enumerate(items) if c]
        if not entries:
            return
        report = ai_director.judge(entries, bible, check=check)
        owners = [w for w, c in items if c]
        keys = [f"s{i + 1}" for i, (_, c) in enumerate(items) if c]
        for w, key in zip(owners, keys):
            info = report.get(key) or {}
            w["checked"] += int(info.get("checked", 0))
            w["error"] = info.get("error", "") or w["error"]
            w["model"] = info.get("model", "") or w["model"]
            w["suggested"] = info.get("queries") or []

    with ThreadPoolExecutor(max_workers=max(1, len(work))) as pool:
        list(pool.map(first, work))
    for w in work:
        w["evaluated"] = shortlist(w["all"], w["scene"].get("target_media_type"), used, per_scene, avoid)

    def good(w: dict[str, Any]) -> list[dict[str, Any]]:
        return [o for o in w["all"] if o.get("relevance_verified") and (o.get("from_library") or (o.get("media_match_score") or 0) >= threshold)]

    if verify:
        evaluate([(w, w["evaluated"]) for w in work])
        # Segunda tentativa: nada aprovado (ou nada encontrado) → novas buscas.
        for w in work:
            if good(w) or (w["all"] and not w["checked"]):
                continue
            tried = {q.lower() for q in w["plan"]["consultas"][:2]}
            candidates = list(w.get("suggested") or []) + w["plan"]["consultas"][2:]
            w["retry"] = [q for q in candidates if q.lower() not in tried][:3]
        retrying = [w for w in work if w["retry"]]
        if retrying:
            with ThreadPoolExecutor(max_workers=len(retrying)) as pool:
                list(pool.map(second, retrying))
            evaluate([(w, shortlist(w["new"], w["scene"].get("target_media_type"), used, per_scene, avoid)) for w in retrying])
    else:
        for w in work:
            if not w["all"] and w["plan"]["consultas"][2:]:
                w["retry"] = w["plan"]["consultas"][2:]
                second(w)

    results = []
    for w in work:
        scene, target = w["scene"], w["scene"].get("target_media_type")
        keep = [o for o in scene.get("options", []) if o.get("local_file")]
        judged = [o for o in w["all"] if o.get("relevance_verified")]
        manual = [o for o in w["all"] if o.get("preview_only")][:3]
        best_used = False
        if verify and (w["checked"] or w.get("library_hits")):
            approved = sorted(good(w), key=lambda o: (_key(o) in used, _key(o) in avoid, -_order(o, target)))
            rejected = sorted((o for o in judged if o not in approved), key=lambda o: -_order(o, target))
            for o in approved:
                o["media_match_status"] = "approved"
            for o in rejected:
                o["media_match_status"] = "rejected"
            if not approved and settings.get("missing_action") == "best" and rejected:
                top = max(rejected, key=lambda o: o.get("media_match_score") or 0)
                if (top.get("media_match_score") or 0) >= BEST_FLOOR:
                    top["media_match_status"] = "best_available"
                    rejected.remove(top)
                    approved, best_used = [top], True
            options = keep + approved[:10] + rejected[:6] + manual
            usable = keep + approved
            report = {"status": "verified", "checked": len(judged), "accepted": 0 if best_used else len(approved),
                      "rejected": len(rejected), "threshold": threshold, "model": w["model"]}
        else:
            ready = [o for o in w["all"] if not o.get("preview_only")]
            ready.sort(key=lambda o: (not o.get("from_library"), not o.get("from_archive_query"), o.get("media_type") != target,
                                      _key(o) in used, _key(o) in avoid, -float(o.get("rank") or 0)))
            options = keep + ready[:12] + manual
            usable = keep + ready
            report = {"status": "unavailable" if verify else "skipped", "checked": 0, "accepted": len(ready),
                      "rejected": 0, "threshold": threshold,
                      "message": (w["error"] or "Sem prévias para conferir.") if verify else "Conferência por IA desligada ou sem chave gratuita."}
        if usable:
            used.add(_key(usable[0]))
        results.append({
            "id": scene["id"], "options": options, "selected": 0 if usable else -1,
            "status": "found" if usable else "needs_prompt", "media_verification": report,
            "rejected_media_count": report["rejected"], "search_usage": w["usage"],
            "messages": list(dict.fromkeys(w["messages"])),
        })
    return results


# ------------------------------------------------------------------ geração no Flow para o que faltar

def has_media(scene: dict[str, Any]) -> bool:
    options = scene.get("options") or []
    selected = int(scene.get("selected", 0))
    if 0 <= selected < len(options) and not options[selected].get("preview_only"):
        return True
    return any(not o.get("preview_only") and o.get("media_match_status") != "rejected" for o in options)


def auto_engine() -> tuple[bool, str]:
    """A geração automática só usa a API paga do Google se o dono liberar explicitamente."""
    if useapi_client.enabled():
        if useapi_client.has_token():
            return True, "useapi.net"
        return False, flow.readiness_error()
    if flow_agent_client.enabled():
        if flow_agent_client.health(use_cache=False) is not None:
            return True, "Flow Agent"
        return False, flow.readiness_error()
    if os.getenv("FLOW_AUTO_ALLOW_PAID_API", "").strip().lower() in ("1", "true", "yes", "on"):
        return (True, "Gemini API paga") if flow.is_ready() else (False, flow.readiness_error())
    return False, ("Ative o Flow Agent (aba Flow AI) para gerar automaticamente. A API do Google para imagem/vídeo é paga; "
                   "para usá-la na automação, defina FLOW_AUTO_ALLOW_PAID_API=1.")


def generate_for_scene(pid: str, scene_id: str, kind: str) -> dict[str, Any]:
    state = read_state(pid)
    scene = next(s for s in state["scenes"] if s["id"] == scene_id)
    prompt = scene.get("prompt_video" if kind == "video" else "prompt_image") or ""
    if len(prompt) < 5:
        plan = ai_director.local_plan(scene.get("text", ""), state["settings"].get("search_lang", "auto"))
        prompt = plan["prompt_video" if kind == "video" else "prompt_imagem"]
    prompt = ai_director.apply_identity(prompt, state["settings"], state.get("ai_bible"))
    uploads = project_dir(pid) / "uploads"
    uploads.mkdir(exist_ok=True)
    dest = uploads / f"ia_{uuid.uuid4().hex[:8]}"
    ratio = state["settings"]["ratio"]
    if kind == "video":
        length = float(scene.get("end", 0)) - float(scene.get("start", 0))
        seconds = min((4, 6, 8), key=lambda v: abs(v - length))
        path = flow.generate_video(prompt, ratio, seconds, dest)
    else:
        path = flow.generate_image(prompt, ratio, dest)
    info = probe_media(path)
    thumb = path.name
    if kind == "video":
        frame = uploads / f"{path.name}.jpg"
        subprocess.run([str(ffmpeg_path()), "-y", "-ss", "0.3", "-i", str(path), "-vf", "scale=480:-2", "-frames:v", "1", str(frame)],
                       capture_output=True, timeout=60)
        thumb = frame.name if frame.exists() else path.name
    option = {
        "id": path.name, "provider": "Google Flow (IA)", "media_type": kind, "download_url": "",
        "local_file": f"uploads/{path.name}", "thumbnail": f"/api/projects/{pid}/files/{thumb}", "source_url": "",
        "photographer": "Gerado por IA", "license": "Gerado por IA (Google Flow)", "width": info["width"],
        "height": info["height"], "duration": info["duration"] if kind == "video" else None, "prompt": prompt,
    }

    def save(s: dict[str, Any]) -> None:
        for sc in s["scenes"]:
            if sc["id"] == scene_id:
                sc.setdefault("options", []).insert(0, option)
                sc.update({"selected": 0, "status": "found", "gen": {"status": "done", "kind": kind, "message": "Gerado no Flow."}})
        s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
    patch_state(pid, save)
    return option


def generate_missing(pid: str, kind: str, T: Tracker, limit: int, keep_suggested: bool = False) -> dict[str, Any]:
    gaps = [(i, s["id"]) for i, s in enumerate(read_state(pid)["scenes"])
            if not has_media(s) and not (keep_suggested and youtube_director.pending_suggestion(s))]
    if not gaps:
        return {"generated": 0, "remaining": 0}
    ok, engine = auto_engine()
    if not ok or limit <= 0:
        T.log(f"{len(gaps)} cenas ficaram com o prompt pronto. {'' if ok else engine}".strip(), "warn", stage="search")
        return {"generated": 0, "remaining": len(gaps)}
    made = failures = 0
    for index, scene_id in gaps[:limit]:
        T.check()
        T.update(stage="search", status="running", detail=f"Gerando cena {index + 1} no {engine}",
                 message=f"Gerando mídia que faltou: cena {index + 1}")
        try:
            generate_for_scene(pid, scene_id, kind)
            made, failures = made + 1, 0
            T.log(f"Cena {index + 1}: {'vídeo' if kind == 'video' else 'imagem'} gerado no {engine}.", stage="search")
        except Exception as exc:
            failures += 1
            T.log(f"Cena {index + 1}: geração falhou ({str(exc)[:200]}). O prompt continua disponível.", "warn", stage="search")
            if failures >= 3:
                T.log("Três falhas seguidas na geração; parei para não gastar créditos à toa.", "error", stage="search")
                break
    return {"generated": made, "remaining": len(gaps) - made}


# ------------------------------------------------------------------ fluxo completo do projeto

def run(pid: str, T: Tracker, only_ids: set[str] | None = None) -> dict[str, Any]:
    state = read_state(pid)
    settings, scenes = state["settings"], state["scenes"]
    # Cena travada (cadeado no storyboard) só é refeita se você pedir exatamente por ela.
    targets = [s for s in scenes if (s["id"] in only_ids if only_ids is not None else not s.get("locked"))]

    bible = state.get("ai_bible") if only_ids else None
    if not bible and ai_providers.available():
        T.update(stage="search", status="running", detail="IA lendo o roteiro inteiro", progress=0, message="A IA está lendo o roteiro...")
        try:
            bible = ai_director.read_script(script_text(pid, state), check=T.check)
            T.log(f"Roteiro lido pela IA: {bible.get('tema') or 'tema não identificado'} · {bible.get('epoca') or '-'} · {bible.get('local') or '-'}", stage="search")
        except ai_providers.AIUnavailable as exc:
            T.log(f"A IA não conseguiu ler o roteiro: {str(exc)[:220]}", "warn", stage="search")
    elif not ai_providers.available():
        T.log("Sem chave de IA gratuita: cadastre GEMINI_API_KEY na aba Chaves de API para busca assertiva. Usando palavras-chave.", "warn", stage="search")
    bible = bible or {}

    plans = ai_director.plan_scenes(
        targets, bible, lang=settings.get("search_lang", "auto"), extra=settings.get("query_extra", ""),
        ratio=settings.get("ratio", "16:9"), check=T.check, log=lambda m, lv: T.log(m, lv, stage="search"),
        progress=lambda done, total: T.update(stage="search", detail=f"Planejando cenas: {done} de {total}", message=f"IA planejando cenas: {done} de {total}"),
    )
    for scene, plan in zip(targets, plans):
        for key in ("prompt_imagem", "prompt_video"):  # estilo e personagem fixos em todas as cenas geradas
            plan[key] = ai_director.apply_identity(plan.get(key, ""), settings, bible)
        scene.update(_plan_fields(plan))
    assign_media_targets(scenes, settings.get("video_percent", 50))
    fields = {s["id"]: {**_plan_fields(s["ai_plan"]), "target_media_type": s["target_media_type"]} for s in targets}

    def save_plans(s: dict[str, Any]) -> None:
        s["ai_bible"] = bible
        for sc in s["scenes"]:
            sc.update(fields.get(sc["id"], {}))
        s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
    patch_state(pid, save_plans)

    counts: dict[str, int] = {}
    target_ids = {s["id"] for s in targets}
    used = {_key(s["options"][s.get("selected", 0)]) for s in scenes
            if s["id"] not in target_ids and 0 <= int(s.get("selected", 0)) < len(s.get("options") or [])}
    size = _env_int("AI_JUDGE_SCENES", 3, 1, 6)
    seen_messages: set[str] = set()
    totals = {"approved": 0, "unverified": 0, "gaps": 0, "library": 0}
    avoid: set = set()
    if settings.get("anti_repeat", True):
        try:
            avoid = channel_library.recent_keys(int(settings.get("anti_repeat_videos", 5)), exclude_pid=pid)
        except Exception:
            avoid = set()
    for start in range(0, len(targets), size):
        T.check()
        for res in curate(targets[start:start + size], settings, bible, pid, counts, used, T, avoid):
            report = res["media_verification"]
            chosen = res["options"][res["selected"]] if 0 <= res["selected"] < len(res["options"]) else {}
            if chosen.get("from_library"):
                totals["library"] += 1
            if res["status"] != "found":
                totals["gaps"] += 1
            elif report["status"] == "verified":
                totals["approved"] += 1
            else:
                totals["unverified"] += 1
            notes = res.pop("messages")
            if report["status"] == "unavailable":
                notes.append(f"Conferência visual indisponível: {report.get('message', '')[:200]}")
            for note in notes:
                if note not in seen_messages:
                    seen_messages.add(note)
                    T.log(note, "warn", stage="search")

            def save(s: dict[str, Any], r=res) -> None:
                for sc in s["scenes"]:
                    if sc["id"] == r["id"]:
                        sc.update({k: v for k, v in r.items() if k != "id"})
                s["scenes_rev"] = int(s.get("scenes_rev", 0)) + 1
            patch_state(pid, save)
        done = min(len(targets), start + size)
        T.update(stage="search", status="running", detail=f"{done} de {len(targets)} cenas",
                 progress=int(100 * done / len(targets)), message=f"Buscando e conferindo mídia: cena {done} de {len(targets)}")

    # YouTube antes de gerar: mídia real tem prioridade sobre IA generativa.
    youtube = youtube_director.run(pid, T, target_ids, bible)
    totals.update({"youtube_imported": youtube["imported"], "youtube_suggested": youtube["suggested"]})

    totals["generated"] = 0
    action = settings.get("missing_action", "prompt")
    if action.startswith("flow_"):
        made = generate_missing(pid, "video" if action == "flow_video" else "image", T, int(settings.get("max_generations", 10)), keep_suggested=True)
        totals["generated"] = made["generated"]
    current = read_state(pid)["scenes"]
    totals["gaps"] = sum(1 for s in current if s["id"] in target_ids and not has_media(s))
    T.log(
        f"Resumo: {totals['approved']} cenas aprovadas pela IA, {totals['library']} reaproveitadas da biblioteca do canal, "
        f"{totals['unverified']} sem conferência, "
        f"{totals['youtube_imported']} importadas do YouTube (Creative Commons), "
        f"{totals['youtube_suggested']} com trecho do YouTube para você confirmar, "
        f"{totals['generated']} geradas no Flow, {totals['gaps']} sem mídia.",
        "warn" if totals["gaps"] else "info", stage="search",
    )
    return totals
