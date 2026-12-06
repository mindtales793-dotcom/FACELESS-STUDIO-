"""Diretor de IA: cadeia gratuita, plano por cena, conferência e o que fazer quando não acha.

Nenhum teste acessa a internet: IA, bancos de mídia e Flow Agent são simulados.
"""
from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

MODULES = ("ai_director", "ai_providers", "flow_agent_client", "main", "media_pipeline", "providers", "store", "scenes",
           "youtube_director", "youtube_mgr")


@pytest.fixture(scope="module", autouse=True)
def app_modules():
    """Importa o app só na hora de rodar: o store lê DATA_DIR na importação e test_core define o dele."""
    os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="fcs_ai_"))
    for name in MODULES:
        globals()[name] = importlib.import_module(name)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY", "APP_PASSWORD",
                 "FLOW_AUTO_ALLOW_PAID_API", "AI_ORDER"):
        monkeypatch.delenv(name, raising=False)
    for provider in ("GEMINI", "GROQ", "OPENROUTER"):
        monkeypatch.setenv(f"AI_MIN_INTERVAL_{provider}", "0")
    monkeypatch.setattr(flow_agent_client, "enabled", lambda: False)
    ai_providers.reset_state()
    yield
    ai_providers.reset_state()


def need_ffmpeg():
    """O CI do repositório não instala FFmpeg: esses testes são pulados lá, como os demais que dependem dele."""
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg não instalado")


class Reply:
    def __init__(self, status, payload=None, text="", headers=None):
        self.status_code, self._payload, self.headers = status, payload, headers or {}
        self.text = text or json.dumps(payload)

    def json(self):
        return self._payload


def gemini_ok(data):
    return Reply(200, {"candidates": [{"content": {"parts": [{"text": json.dumps(data)}]}}]})


def test_sem_chave_nao_chama_ninguem(monkeypatch):
    monkeypatch.setattr(ai_providers.requests, "post", lambda *a, **k: pytest.fail("não deveria chamar"))
    with pytest.raises(ai_providers.AIUnavailable):
        ai_providers.ask("s", [{"text": "oi"}])


def test_modelo_indisponivel_passa_para_o_proximo(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTesteValido123456")
    urls = []

    def post(url, **kwargs):
        urls.append(url)
        return Reply(404, {}) if len(urls) == 1 else gemini_ok({"ok": 1})
    monkeypatch.setattr(ai_providers.requests, "post", post)
    data, provider, model = ai_providers.ask("s", [{"text": "oi"}])
    assert data == {"ok": 1} and provider == "gemini" and model in urls[1] and urls[0] != urls[1]


def test_cota_diaria_cai_para_groq_e_openrouter_so_usa_gratuito(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTesteValido123456")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_teste_valido_123456")

    def post(url, **kwargs):
        if "googleapis" in url:
            return Reply(429, {}, text="Quota exceeded: GenerateRequestsPerDayPerProject")
        return Reply(200, {"choices": [{"message": {"content": '{"ok": 2}'}}]})
    monkeypatch.setattr(ai_providers.requests, "post", post)
    data, provider, _ = ai_providers.ask("s", [{"text": "oi"}])
    assert data == {"ok": 2} and provider == "groq"
    monkeypatch.setenv("OPENROUTER_FREE_MODELS", "google/gemini-2.5-flash")
    assert ai_providers.models_for("openrouter", False) == ["openrouter/free"]


def test_plano_usa_ia_e_completa_o_que_faltar(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTesteValido123456")
    answer = {"cenas": [{"id": "c1", "descricao": "Torre Eiffel em construção", "consultas": ["eiffel tower construction 1888", "iron tower workers", "paris 19th century"],
                         "consulta_arquivo": "Eiffel Tower 1888", "tipo": "image", "movimento": 20,
                         "prompt_imagem": "archival photo of the Eiffel Tower under construction", "prompt_video": "archival footage of tower construction"}]}
    monkeypatch.setattr(ai_providers.requests, "post", lambda *a, **k: gemini_ok(answer))
    plans = ai_director.plan_scenes([{"text": "A torre começou a subir."}, {"text": "O trânsito parou."}], {}, lang="pt")
    assert plans[0]["consultas"][0] == "eiffel tower construction 1888" and plans[0]["tipo"] == "image"
    assert plans[1]["origem"] == "local" and plans[1]["prompt_imagem"]


def test_conferencia_respeita_limite_de_imagens_do_groq(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_teste_valido_123456")
    monkeypatch.setattr(ai_director, "fetch_preview", lambda o: (b"x", "image/jpeg"))
    sizes = []

    def call(provider, system, parts, **kwargs):
        count = sum("image" in p for p in parts)
        sizes.append(count)
        keys = [p["text"].split("CENA ")[1].split(" ")[0] for p in parts if p.get("text", "").startswith("\n=== CENA")]
        return {"cenas": [{"cena": k, "avaliacoes": [{"n": n, "nota": 80} for n in range(1, count + 1)]} for k in keys]}, "m"
    monkeypatch.setattr(ai_providers, "call_provider", call)
    options = [{"id": str(i), "media_type": "image", "provider": "Pexels"} for i in range(7)]
    report = ai_director.judge([{"key": "s1", "text": "t", "plan": {}, "options": options}])
    assert max(sizes) <= 3 and report["s1"]["checked"] == 7
    assert all(o["media_match_score"] == 80 for o in options)


def test_miniatura_de_endereco_interno_nao_e_baixada():
    assert not ai_director._public_url("http://127.0.0.1/x.jpg")
    assert not ai_director._public_url("http://169.254.169.254/latest")
    assert not ai_director._public_url("file:///etc/passwd")
    assert ai_director._public_url("https://images.pexels.com/a.jpg")


def test_quadros_de_video_viram_uma_tira(tmp_path):
    need_ffmpeg()
    frame = tmp_path / "a.jpg"
    subprocess.run([store.ffmpeg_path(), "-v", "error", "-y", "-f", "lavfi", "-i", "color=red:s=640x360", "-frames:v", "1", str(frame)], check=True)
    data, mime = ai_director.compose_preview([frame.read_bytes()] * 3)
    out = tmp_path / "out.jpg"
    out.write_bytes(data)
    info = store.probe_media(out)
    assert mime == "image/jpeg" and (info["width"], info["height"]) == (1152, 216)


# ------------------------------------------------------------------ fluxo completo com bancos simulados

SRT = ("1\n00:00:00,000 --> 00:00:02,000\nA torre começou a subir em Paris.\n\n"
       "2\n00:00:02,000 --> 00:00:04,000\nUm gato dorme no sofá.\n\n"
       "3\n00:00:04,000 --> 00:00:06,000\nO dragão de cristal cantou na lua.\n")
PLANS = {"cenas": [
    {"id": f"c{i}", "descricao": d, "consultas": [f"{k} one", f"{k} two", f"{k} three"], "tipo": "image", "movimento": 10,
     "prompt_imagem": f"photo of {k}", "prompt_video": f"video of {k}"}
    for i, (k, d) in enumerate([("tower", "torre"), ("cat", "gato"), ("dragon", "dragão")], 1)]}


@pytest.fixture
def project(monkeypatch, tmp_path):
    need_ffmpeg()
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    monkeypatch.setattr(main, "DATA_DIR", tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTesteValido123456")
    photo = tmp_path / "foto.jpg"
    audio = tmp_path / "voz.wav"
    subprocess.run([store.ffmpeg_path(), "-v", "error", "-y", "-f", "lavfi", "-i", "color=blue:s=1280x720", "-frames:v", "1", str(photo)], check=True)
    subprocess.run([store.ffmpeg_path(), "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=300:duration=6", str(audio)], check=True)
    searched = []
    cache = {}

    def search(query, sources, counts, **kwargs):
        found, usage = [], kwargs.get("usage")
        for q in [query, *(kwargs.get("queries") or [])]:
            searched.append(q)
            cache.setdefault(q, {"id": q, "provider": "Pexels", "media_type": "image", "thumbnail": f"https://x.test/{q}.jpg",
                                 "download_url": "https://x.test/f.jpg", "title": q, "width": 1920, "height": 1080, "rank": 1.0})
            found.append(cache[q])
        if usage is not None:
            usage.update({"requests": 1, "limit": kwargs["max_requests"], "queries_used": [query]})
        return found, []
    monkeypatch.setattr(providers, "search_scene_assets", search)
    monkeypatch.setattr(ai_director, "fetch_preview", lambda o: (o["title"].encode(), "image/jpeg"))

    def request(provider, model, key, system, parts, max_tokens):
        prompt = parts[0]["text"]
        if "ROTEIRO COMPLETO" in prompt:
            return gemini_ok({"tema": "teste", "epoca": "atual"})
        if prompt.startswith("Planeje"):
            return gemini_ok(PLANS)
        rows, current = {}, None
        for part in parts[1:]:
            text = part.get("text", "")
            if text.startswith("\n=== CENA"):
                current = text.split("CENA ")[1].split(" ")[0]
                rows[current] = []
            if "image" in part:
                title = part["image"].decode()
                # torre aprova de primeira; gato só na segunda busca; dragão nunca
                score = 95 if title.startswith("tower") or title == "cat three" else 10
                rows[current].append({"n": len(rows[current]) + 1, "nota": score, "motivo": "teste"})
        return gemini_ok({"cenas": [{"cena": k, "avaliacoes": v} for k, v in rows.items()]})
    monkeypatch.setattr(ai_providers, "_request", request)

    client = TestClient(main.app)

    def create(**settings):
        cfg = {"sources": ["wikimedia_image"], "pacing": "fast", **settings}
        with audio.open("rb") as a:
            r = client.post("/api/projects", data={"title": "t", "settings": json.dumps(cfg)},
                            files={"narration": ("voz.wav", a), "subtitles": ("s.srt", SRT.encode())})
        assert r.status_code == 200, r.text
        return r.json()["id"]
    return client, create, searched, cache, photo, tmp_path


def test_fluxo_aprova_busca_de_novo_e_deixa_prompt(project):
    client, create, searched, cache, photo, _ = project
    pid = create(autopilot=True)
    state = store.read_state(pid)
    assert len(state["scenes"]) == 3 and state["status"] == "ready"  # falta uma cena: não monta sozinho
    tower, cat, dragon = state["scenes"]
    assert tower["options"][tower["selected"]]["media_match_score"] == 95
    assert cat["options"][cat["selected"]]["id"] == "cat three"  # veio da segunda busca
    assert dragon["selected"] == -1 and dragon["status"] == "needs_prompt" and dragon["prompt_image"] == "photo of dragon"
    assert all(o["media_match_status"] == "rejected" for o in dragon["options"])
    assert all("media_match_score" not in o for o in cache.values())  # cache de busca intacto
    # a escolha automática não ressuscita o que foi reprovado
    scenes.auto_pick(state["scenes"], "mixed", "16:9", 0)
    assert dragon["selected"] == -1

    text = client.get(f"/api/projects/{pid}/prompts.txt?kind=video").text
    assert text.strip() == "video of dragon"
    assert client.post(f"/api/projects/{pid}/generate-missing", json={"kind": "image"}).status_code == 400

    with photo.open("rb") as handle:
        r = client.post(f"/api/projects/{pid}/bulk-upload", files=[("files", ("cena_003.jpg", handle.read())), ("files", ("capa.jpg", b"x"))])
    assert [a["scene"] for a in r.json()["added"]] == [3] and len(r.json()["skipped"]) == 1
    assert client.get(f"/api/projects/{pid}/prompts.txt").text == ""


def test_buscar_de_novo_nao_esvazia_cenas(project):
    client, create, *_ = project
    pid = create()
    assert client.post(f"/api/projects/{pid}/research").status_code == 200
    tower = store.read_state(pid)["scenes"][0]
    assert tower["status"] == "found" and tower["selected"] == 0


def test_busca_manual_de_uma_cena(project):
    client, create, searched, *_ = project
    pid = create()
    scene = store.read_state(pid)["scenes"][2]
    r = client.post(f"/api/projects/{pid}/scenes/{scene['id']}/search", json={"query": "tower at night"})
    assert r.status_code == 200 and r.json()["scene"]["status"] == "found" and "tower at night" in searched


def test_gera_no_flow_agent_o_que_nao_achou(project, monkeypatch):
    client, create, _, _, photo, _ = project
    sent = []
    monkeypatch.setattr(flow_agent_client, "enabled", lambda: True)
    monkeypatch.setattr(flow_agent_client, "health", lambda *a, **k: {"status": "ok"})

    def post(path, payload, timeout):
        sent.append((path, payload))
        return {"files": [{"path": str(photo)}]}
    monkeypatch.setattr(flow_agent_client, "_post", post)
    pid = create(missing_action="flow_image", max_generations=5)
    dragon = store.read_state(pid)["scenes"][2]
    assert sent == [("/api/v1/image", sent[0][1])] and sent[0][1]["prompt"] == "photo of dragon"
    assert dragon["options"][dragon["selected"]]["provider"] == "Google Flow (IA)" and dragon["status"] == "found"


def test_sem_flow_agent_nao_gasta_api_paga(project):
    _, create, *_ = project
    pid = create(missing_action="flow_video")
    state = store.read_state(pid)
    assert state["scenes"][2]["status"] == "needs_prompt"
    assert any("FLOW_AUTO_ALLOW_PAID_API" in entry["msg"] for entry in state["log"])


def test_melhor_disponivel_tem_piso_de_nota(project):
    _, create, *_ = project
    dragon = store.read_state(create(missing_action="best"))["scenes"][2]
    assert dragon["selected"] == -1  # nota 10 fica abaixo do piso 40


def test_reservas_do_render_ignoram_reprovadas(project, monkeypatch):
    import render

    _, create, _, _, photo, _ = project
    pid = create()
    fetched = []

    def fetch(folder, option):
        fetched.append(option["id"])
        target = folder / "baixada.jpg"
        target.write_bytes(photo.read_bytes())
        return target
    monkeypatch.setattr(render, "_fetch_option", fetch)
    render.ensure_media(pid, store.Tracker(pid))
    assert fetched and not any(str(i).startswith("dragon") for i in fetched)


def test_sem_nenhuma_ia_ainda_busca_e_gera_prompt(project, monkeypatch):
    _, create, searched, *_ = project
    monkeypatch.delenv("GEMINI_API_KEY")
    state = store.read_state(create())
    assert all(s["status"] == "found" and s["prompt_image"] for s in state["scenes"])
    assert state["scenes"][0]["media_verification"]["status"] == "skipped"
    assert media_pipeline.has_media(state["scenes"][0])


# ------------------------------------------------------------------ YouTube

CC_ID, STD_ID = "ccccccccccc", "sssssssssss"


@pytest.fixture
def youtube(project, monkeypatch):
    """Bancos não acham o dragão; o YouTube tem um vídeo Creative Commons e um comum."""
    client, create, _, _, photo, tmp_path = project
    log = {"searches": [], "watched": [], "downloads": [], "flow": []}
    state = {"cc": True}
    bank_request = ai_providers._request

    def request(provider, model, key, system, parts, max_tokens):
        video = next((p["youtube"] for p in parts if "youtube" in p), None)
        if video:
            log["watched"].append(video)
            return gemini_ok({"match": True, "start_seconds": 12, "end_seconds": 18, "confidence": 0.9, "reason": "dragão visível"})
        return bank_request(provider, model, key, system, parts, max_tokens)
    monkeypatch.setattr(ai_providers, "_request", request)

    def search(query, per=4, orientation="landscape", add_broll_terms=True, cc_only=False):
        log["searches"].append((query, cc_only))
        vid = CC_ID if cc_only else STD_ID
        if cc_only and not state["cc"]:
            return []
        url = f"https://www.youtube.com/watch?v={vid}"
        return [{"id": f"yt_{vid}", "video_id": vid, "provider": "YouTube", "media_type": "video", "download_url": url,
                 "source_url": url, "title": f"tower footage {vid}", "duration": 60, "preview_only": True,
                 "thumbnail": f"https://x.test/{vid}.jpg", "youtube_cc_hint": cc_only}]
    monkeypatch.setattr(youtube_mgr, "youtube_search", search)
    monkeypatch.setattr(youtube_mgr, "youtube_video_info", lambda url: {
        "video_id": url[-11:], "duration": 60.0, "cc": url.endswith(CC_ID), "channel": "Canal X", "title": "t",
        "license": "Creative Commons Attribution license (reuse allowed)" if url.endswith(CC_ID) else ""})

    def download(url, dest, start, length, max_duration=10):
        log["downloads"].append((url, start, length))
        subprocess.run([store.ffmpeg_path(), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:d=2",
                        "-pix_fmt", "yuv420p", str(dest)], check=True)
        return dest
    monkeypatch.setattr(youtube_mgr, "download_youtube_clip", download)

    def make(**settings):
        return create(sources=["wikimedia_image", "youtube_video"], **settings)
    return client, make, log, state, photo


def test_youtube_sugere_trecho_e_so_importa_com_confirmacao(youtube, monkeypatch):
    client, make, log, _, photo = youtube
    monkeypatch.setattr(flow_agent_client, "enabled", lambda: True)
    monkeypatch.setattr(flow_agent_client, "health", lambda *a, **k: {"status": "ok"})
    monkeypatch.setattr(flow_agent_client, "_post", lambda *a: log["flow"].append(a) or {"files": [{"path": str(photo)}]})
    pid = make(autopilot=True, missing_action="flow_image")
    state = store.read_state(pid)
    dragon = state["scenes"][2]
    found = dragon["options"][0]
    assert found["media_match_status"] == "youtube_suggestion" and found["yt_match"]["start_seconds"] == 12
    assert dragon["selected"] == -1 and not media_pipeline.has_media(dragon) and state["status"] == "ready"
    assert not log["downloads"] and not log["flow"]  # nada baixado e nenhum crédito gasto sem o usuário
    assert len(log["watched"]) == 1  # só a cena que os bancos não resolveram

    body = {"url": found["download_url"], "project_id": pid, "scene_id": dragon["id"]}
    assert client.post("/api/youtube/download", json=body).status_code == 403
    r = client.post("/api/youtube/download", json={**body, "rights_confirmed": True})
    assert r.status_code == 200, r.text
    scene = r.json()["scene"]
    chosen = scene["options"][scene["selected"]]
    assert chosen["local_file"] and chosen["photographer"] == "Canal X" and len(log["watched"]) == 1
    assert log["downloads"][0][1:] == (12, 6)


def test_youtube_automatico_importa_somente_creative_commons(youtube):
    _, make, log, state, _ = youtube
    dragon = store.read_state(make(youtube_mode="cc_auto"))["scenes"][2]
    chosen = dragon["options"][dragon["selected"]]
    assert chosen["local_file"] and "CC BY" in chosen["license"] and CC_ID in chosen["source_url"]
    assert [d[0][-11:] for d in log["downloads"]] == [CC_ID]

    state["cc"] = False
    log["downloads"].clear()
    dragon = store.read_state(make(youtube_mode="cc_auto"))["scenes"][2]
    assert dragon["selected"] == -1 and dragon["options"][0]["media_match_status"] == "youtube_suggestion"
    assert not log["downloads"]


def test_youtube_desligado_nao_procura(youtube):
    _, make, log, _, _ = youtube
    make(youtube_mode="off")
    assert not log["watched"] and not any(cc for _, cc in log["searches"])


def test_gemini_assiste_pelo_link_e_erro_de_um_video_nao_pausa_imagens(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTesteValido123456")
    bodies = []

    def post(url, **kwargs):
        bodies.append(kwargs["json"])
        has_video = any("fileData" in p for p in kwargs["json"]["contents"][0]["parts"])
        return Reply(400, {}) if has_video else gemini_ok({"ok": 1})
    monkeypatch.setattr(ai_providers.requests, "post", post)
    with pytest.raises(ai_providers.AIUnavailable):
        ai_providers.call_provider("gemini", "s", [{"youtube": "https://www.youtube.com/watch?v=abcdefghijk"}, {"text": "?"}], vision=True)
    assert bodies[0]["contents"][0]["parts"][0] == {"fileData": {"fileUri": "https://www.youtube.com/watch?v=abcdefghijk"}}
    assert bodies[0]["generationConfig"]["mediaResolution"] == "MEDIA_RESOLUTION_LOW"
    assert ai_providers.call_provider("gemini", "s", [{"text": "oi"}], vision=True)[0] == {"ok": 1}


def test_localizador_do_youtube_nunca_usa_modelo_pago(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-teste-valido-123456")
    monkeypatch.setenv("OPENROUTER_VISION_MODEL", "google/gemini-2.5-flash")
    used = []

    class Answer(Reply):
        def raise_for_status(self):
            return None

    def post(url, **kwargs):
        used.append(kwargs["json"]["model"])
        return Answer(402, {})
    monkeypatch.setattr(youtube_mgr.requests, "post", post)
    with pytest.raises(RuntimeError):
        youtube_mgr.locate_youtube_moment("https://youtu.be/abcdefghijk", "uma fábrica", model="openai/gpt-4o",
                                          fallback_models=["google/gemini-2.5-flash"], source_duration=60)
    assert used == ["openrouter/free"]


# ------------------------------------------------------------------ Flow Agent: diagnóstico

def test_status_do_flow_agent_aponta_a_etapa_que_falta(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    monkeypatch.setattr(main, "_flow_agent_config", lambda: {"ativo": True, "url": "http://flow.test"})
    monkeypatch.setattr(main.project_config, "update_system_config", lambda patch: patch)
    routes = {}

    class Resp:
        def __init__(self, code, body):
            self.ok, self.status_code, self._b, self.text = code < 400, code, body, str(body)
            self.headers = {"content-type": "application/json"}

        def json(self):
            return self._b

    monkeypatch.setattr(main.requests, "get", lambda url, **k: routes[url.replace("http://flow.test", "")])

    # 1) servidor desligado
    def down(url, **k):
        raise main.requests.ConnectionError("recusou")
    monkeypatch.setattr(main.requests, "get", down)
    r = main.flow_agent_status_route()
    assert not r["online"] and [s["ok"] for s in r["etapas"]] == [True, False] and "iniciar_flow_agent" in r["etapas"][1]["ajuda"]

    # 2) servidor ligado, mas sem conta Google na extensão
    monkeypatch.setattr(main.requests, "get", lambda url, **k: routes[url.replace("http://flow.test", "")])
    routes.update({"/health": Resp(200, {"status": "ok", "engine": True}), "/api/v1/balance": Resp(502, {"detail": "no accounts"})})
    r = main.flow_agent_status_route()
    assert r["online"] and r["contas_conectadas"] == 0 and r["etapas"][-1]["ok"] is False and "extensão" in r["etapas"][-1]["ajuda"]

    # 3) tudo certo
    routes["/api/v1/balance"] = Resp(200, {"accounts": [{"id": "a"}], "total_credits": 120})
    r = main.flow_agent_status_route()
    assert r["contas_conectadas"] == 1 and r["creditos"] == 120 and r["ultimo_status"] == "pronto" and all(s["ok"] for s in r["etapas"])
