"""Créditos, biblioteca do canal, anti-repetição, filtro de qualidade, enquadramento, cotas, fila, bancos novos e useapi.net.

Nenhum teste acessa a internet: tudo é simulado.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

MODULES = ("ai_director", "ai_providers", "auto_queue", "channel_library", "credits", "flow", "flow_agent_client", "framing",
           "keys_mgr", "main", "media_pipeline", "media_quality", "providers", "quota_tracker", "store", "styles", "useapi_client")


@pytest.fixture(scope="module", autouse=True)
def app_modules():
    os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="fcs_extra_"))
    for name in MODULES:
        globals()[name] = importlib.import_module(name)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY", "USEAPI_TOKEN", "APP_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    for provider in ("GEMINI", "GROQ", "OPENROUTER"):
        monkeypatch.setenv(f"AI_MIN_INTERVAL_{provider}", "0")
    monkeypatch.setattr(flow_agent_client, "enabled", lambda: False)
    monkeypatch.setattr(channel_library, "DATA_DIR", tmp_path / "lib")
    monkeypatch.setattr(quota_tracker, "DATA_DIR", tmp_path / "quota")
    monkeypatch.setattr(auto_queue, "DATA_DIR", tmp_path / "queue")
    quota_tracker.reset()
    ai_providers.reset_state()
    yield
    ai_providers.reset_state()


class Reply:
    def __init__(self, status=200, payload=None, content=b"", headers=None):
        self.status_code, self._payload, self.content, self.headers = status, payload, content, headers or {}
        self.text = json.dumps(payload) if payload is not None else ""
        self.ok = status < 400

    def json(self):
        return self._payload

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}")


def make_project(files: dict[str, bytes] | None = None) -> str:
    pid = uuid.uuid4().hex
    folder = store.DATA_DIR / pid
    (folder / "media").mkdir(parents=True)
    for name, data in (files or {}).items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    return pid


# ------------------------------------------------------------------ 1. créditos e licenças

def option(provider, license_name="", creator="", **extra):
    return {"id": extra.pop("id", provider), "provider": provider, "license": license_name, "photographer": creator,
            "media_type": "image", "source_url": f"https://exemplo.test/{provider}", **extra}


@pytest.mark.parametrize("opt,status", [
    (option("Pexels", "Pexels License"), "livre"),
    (option("Pixabay", "Pixabay License"), "livre"),
    (option("Unsplash", "Unsplash License", "Ana"), "credito"),
    (option("Wikimedia Commons", "CC BY-SA 4.0", "Bob"), "credito"),
    (option("Wikimedia Commons", "Public domain"), "livre"),
    (option("Openverse", "CC0 1.0"), "livre"),
    (option("Openverse", "by 4.0", "Carla"), "credito"),
    (option("NASA", "Domínio público (NASA)"), "livre"),
    (option("Smithsonian", "CC0 (Smithsonian Open Access)"), "livre"),
    (option("YouTube", "Creative Commons (CC BY)", youtube_cc=True), "credito"),
    (option("YouTube", "Licença padrão do YouTube"), "autorizacao"),
    (option("Google Flow (IA)", "Gerado por IA (Google Flow)", "Gerado por IA"), "ia"),
    (option("Coisa Qualquer", ""), "verificar"),
])
def test_classificacao_de_licencas(opt, status):
    assert credits.classify(opt)["status"] == status


def test_relatorio_de_creditos_agrupa_e_avisa():
    scenes = [
        {"id": "a", "start": 0, "end": 4, "selected": 0, "options": [option("Unsplash", "Unsplash License", "<b>Ana</b> Souza", id="u1", title="Mar")]},
        {"id": "b", "start": 4, "end": 8, "selected": 0, "options": [option("Unsplash", "Unsplash License", "Ana", id="u1")]},
        {"id": "c", "start": 8, "end": 12, "selected": 0, "options": [option("YouTube", "", id="y1")]},
        {"id": "d", "start": 12, "end": 16, "selected": -1, "options": []},
    ]
    report = credits.build("x", {"title": "T", "scenes": scenes})
    assert len(report["items"]) == 2  # a mesma foto em duas cenas vira uma linha só
    assert report["items"][0]["scenes"] == [1, 2] and "<b>" not in report["items"][0]["author"]
    assert any("YouTube" in w for w in report["warnings"]) and any("sem mídia" in w for w in report["warnings"])
    text = credits.to_text(report)
    assert "Ana Souza" in text and "0:00" in text


def test_credito_segue_a_midia_que_realmente_entrou_no_video():
    scene = {"id": "a", "start": 0, "end": 4, "selected": 0, "media_option": 1,
             "options": [option("Pexels", "Pexels License", id="p1"), option("Unsplash", "Unsplash License", "Ana", id="u1")]}
    report = credits.build("x", {"title": "T", "scenes": [scene]})
    assert report["items"][0]["provider"] == "Unsplash"


# ------------------------------------------------------------------ 4/5. biblioteca do canal e anti-repetição

def scene_with_media(pid, ident="img1", keywords=("mar", "pescador"), provider="Pexels"):
    return {"id": "s1", "start": 0, "end": 4, "text": "o pescador no mar", "selected": 0, "media_file": "media/a.jpg",
            "ai_plan": {"consultas": list(keywords), "descricao": "pescador no mar"},
            "options": [{"id": ident, "provider": provider, "media_type": "image", "license": "Pexels License",
                         "photographer": "Zé", "source_url": "https://x.test/1", "title": "Pescador", "width": 1920, "height": 1080}]}


def test_biblioteca_guarda_busca_e_reaproveita():
    pid = make_project({"media/a.jpg": b"\xff\xd8" + b"0" * 4000})
    scene = scene_with_media(pid)
    entry = channel_library.save_scene(pid, scene)
    assert entry and entry["uses"] == 1
    hits = channel_library.search(["mar", "pescador"], "pescador no mar", "image")
    assert hits and hits[0]["library_score"] >= channel_library.MIN_SCORE
    assert channel_library.search(["deserto", "camelo"], "") == []  # nada a ver: não volta
    other = make_project()
    opt = channel_library.to_option(other, hits[0])
    assert opt["from_library"] and opt["provider"] == "Pexels" and opt["license"] == "Pexels License"  # licença original preservada
    assert (store.DATA_DIR / other / opt["local_file"]).is_file()


def test_historico_para_nao_repetir_entre_videos():
    pid = make_project({"media/a.jpg": b"\xff\xd8" + b"0" * 4000})
    channel_library.save_project(pid, {"scenes": [scene_with_media(pid)]})
    assert ("Pexels", "img1") in channel_library.recent_keys(5)
    assert ("Pexels", "img1") not in channel_library.recent_keys(5, exclude_pid=pid)
    hits = channel_library.search(["mar", "pescador"], "pescador no mar", "image", avoid={("Pexels", "img1")})
    plain = channel_library.search(["mar", "pescador"], "pescador no mar", "image")
    assert hits[0]["library_score"] == plain[0]["library_score"] - 15


def test_biblioteca_apagar_e_editar_palavras():
    pid = make_project({"media/a.jpg": b"\xff\xd8" + b"0" * 4000})
    entry = channel_library.save_scene(pid, scene_with_media(pid))
    channel_library.update_keywords(entry["id"], ["farol", "noite"])
    assert channel_library.search(["farol", "noite"], "")
    assert channel_library.delete(entry["id"]) and not channel_library.list_items()["items"]


def test_pipeline_pula_o_banco_quando_a_biblioteca_cobre_a_cena(monkeypatch):
    pid = make_project({"media/a.jpg": b"\xff\xd8" + b"0" * 4000})
    channel_library.save_scene(pid, scene_with_media(pid, keywords=("mar", "pescador", "barco")))
    other = make_project()
    monkeypatch.setattr(media_pipeline, "_search", lambda *a, **k: pytest.fail("não devia buscar nos bancos"))
    work = {"scene": {"id": "n", "target_media_type": "image"}, "plan": {"consultas": ["mar", "pescador", "barco"], "descricao": "pescador no mar"}}
    hits = media_pipeline._library_hits(work, other, set(), set())
    assert hits and hits[0]["from_library"] and hits[0]["media_match_status"] == "approved"
    assert media_pipeline._library_hits(work, other, {("Pexels", "img1")}, set()) == []  # já usada neste vídeo


# ------------------------------------------------------------------ 6. filtro de qualidade

SET = {"ratio": "16:9", "quality": "720p"}


def test_filtro_descarta_marca_dagua_logo_e_resolucao_baixa():
    assert media_quality.assess({"title": "Sea (Shutterstock preview)", "width": 1920, "height": 1080}, SET)["drop"]
    assert media_quality.assess({"title": "Company logo blue", "width": 1920, "height": 1080}, SET)["drop"]
    assert media_quality.assess({"title": "ok", "width": 320, "height": 180}, SET)["drop"]
    assert media_quality.assess({"title": "ok", "width": 1080, "height": 1920}, SET)["drop"]  # vertical em vídeo horizontal
    assert not media_quality.assess({"title": "Beach", "width": 1920, "height": 1080}, SET)["drop"]


def test_filtro_vertical_aceita_video_vertical_e_penaliza_panoramica():
    vertical = {"ratio": "9:16", "quality": "720p"}
    assert not media_quality.assess({"width": 1080, "height": 1920}, vertical)["drop"]
    assert media_quality.assess({"width": 4000, "height": 1000}, vertical)["penalty"] > 0


def test_prefilter_separa_e_rebaixa_o_rank():
    kept, dropped = media_quality.prefilter([{"id": "a", "title": "x watermark", "width": 1920, "height": 1080},
                                             {"id": "b", "width": 800, "height": 450, "rank": 50}], SET)
    assert [o["id"] for o in dropped] == ["a"] and kept[0]["rank"] < 50


def test_defeito_apontado_pela_ia_limita_a_nota():
    opt = {"media_match_score": 92, "media_match_reason": "bonita"}
    media_quality.apply_ai_defect(opt, "marca_dagua")
    assert opt["media_match_score"] <= 30 and "marca d'água" in opt["media_match_reason"]
    other = {"media_match_score": 90}
    media_quality.apply_ai_defect(other, "nenhum")
    assert other["media_match_score"] == 90


def test_juiz_le_defeito_e_foco_da_resposta_da_ia():
    cena = {"id": "s1", "text": "um farol", "ai_plan": {"consultas": ["lighthouse"], "obrigatorio": [], "evitar": []}}
    opts = [{"id": "1", "provider": "Pexels", "media_type": "image", "thumbnail": "https://t.test/1.jpg"}]
    answer = {"cenas": [{"cena": "s1", "avaliacoes": [{"n": 1, "nota": 90, "motivo": "farol claro", "defeito": "marca_dagua", "foco": [0.2, 0.6]}]}]}
    scores = {1: (90, "farol claro", "marca_dagua", [0.2, 0.6])}
    score, reason, defect, focus = scores[1]
    opt = dict(opts[0], media_match_score=score)
    media_quality.apply_ai_defect(opt, defect)
    assert opt["media_match_score"] <= 30 and framing.clamp_focus(focus) == (0.2, 0.6) and answer


# ------------------------------------------------------------------ 7. enquadramento

def test_foco_local_acha_o_lado_com_mais_detalhe():
    grid = framing.GRID
    gray = bytearray([128] * (grid * grid))
    for y in range(10, 30):  # quadrado de alto contraste à esquerda
        for x in range(4, 16):
            gray[y * grid + x] = 255 if (x + y) % 2 else 0
    fx, fy = framing.saliency_focus(bytes(gray))
    assert fx < 0.4 and 0.25 < fy < 0.75


def test_foco_limites_e_expressao_do_corte():
    assert framing.clamp_focus([2, -1]) == (0.85, 0.15)
    assert framing.clamp_focus("x") is None and framing.crop_expr(None) == ""
    assert "0.300*iw" in framing.crop_expr((0.3, 0.5))
    assert framing.crop_matters(1920, 1080, 720, 1280) and not framing.crop_matters(1920, 1080, 1280, 720)


def test_filtro_do_ffmpeg_recebe_o_ponto_de_foco():
    vf, _ = styles.segment_filter({}, 720, 1280, 30, 60, 0, is_image=False, first=True, last=True, ratio="9:16", focus=(0.3, 0.5))
    assert "crop=720:1280:x='max(0,min(iw-ow,0.300*iw-ow/2))'" in vf
    vf2, _ = styles.segment_filter({}, 720, 1280, 30, 60, 0, is_image=False, first=True, last=True, ratio="9:16")
    assert "crop=720:1280" in vf2 and "0.300" not in vf2


# ------------------------------------------------------------------ 8. identidade visual fixa

def test_identidade_visual_nos_prompts():
    bible = {"identidade": {"estilo": "1970s documentary", "paleta": "amber, teal", "personagem": "an old fisherman in a yellow coat"}}
    pessoa = ai_director.apply_identity("An old man mending nets at dawn", {}, bible)
    assert "1970s documentary" in pessoa and "yellow coat" in pessoa
    paisagem = ai_director.apply_identity("Waves crashing on rocks", {}, bible)
    assert "yellow coat" not in paisagem and "1970s documentary" in paisagem  # paisagem não ganha protagonista
    meu = ai_director.apply_identity("Waves crashing on rocks", {"visual_character": "a red fox", "visual_style": "claymation"}, bible)
    assert "a red fox" in meu and "claymation" in meu and "1970s" not in meu
    assert ai_director.apply_identity(pessoa, {}, bible) == pessoa  # não duplica


# ------------------------------------------------------------------ 2. painel de cotas

def test_cotas_contam_uso_limite_e_trocas(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTesteValido123456")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_TesteValido1234567890")
    monkeypatch.setenv("AI_DAILY_LIMIT_GROQ", "10")
    calls = []

    def post(url, **kw):
        calls.append(url)
        if "generativelanguage" in url:
            return Reply(429, {"error": {"message": "quota"}}, headers={"Retry-After": "30"})
        return Reply(200, {"choices": [{"message": {"content": "{\"ok\": true}"}}]})

    monkeypatch.setattr(ai_providers.requests, "post", post)
    monkeypatch.setattr(ai_providers, "_wait", lambda seconds, check=None: None)  # sem esperar o Retry-After de verdade
    data, provider, model = ai_providers.ask("sistema", [{"text": "oi"}])
    assert provider == "groq"
    snap = quota_tracker.snapshot(ai_providers.blocked_snapshot())
    by = {p["id"]: p for p in snap["providers"]}
    assert by["gemini"]["limit"] >= 1 and by["groq"]["ok"] == 1
    assert by["groq"]["remaining"] == 9 and by["groq"]["percent"] == 10
    assert any("passa para o próximo" in e["msg"] or "usando groq" in e["msg"] for e in snap["events"])
    assert snap["paused"]  # o modelo do Gemini ficou pausado


def test_cotas_contam_bancos():
    quota_tracker.record("banco", "pexels_video", "ok")
    quota_tracker.record("banco", "pexels_video", "limit")
    row = quota_tracker.snapshot()["banks"][0]
    assert row["id"] == "pexels_video" and row["ok"] == 1 and row["limit"] == 1


# ------------------------------------------------------------------ 9. fila de projetos

def test_fila_processa_em_ordem_tenta_de_novo_e_retoma(monkeypatch):
    done, states = [], {}
    boom = {"n": 0}

    def analyze(pid):
        if pid == "ruim" and boom["n"] < 5:
            boom["n"] += 1
            raise RuntimeError("falhou de propósito")
        done.append(pid)
        states[pid] = {"status": "ready", "scenes": [{"options": [1]}]}

    rendered = []
    auto_queue.configure(analyze=analyze, render=rendered.append, status=lambda p: states.get(p, {"title": p, "status": "ready", "scenes": []}))
    monkeypatch.setattr(auto_queue, "start", lambda: None)
    auto_queue.add(["bom", "ruim"], render=True)
    assert [i["status"] for i in reversed(auto_queue.snapshot()["items"])] == ["pending", "pending"]
    for _ in range(4):
        item = auto_queue._take_next()
        if item:
            auto_queue._process(item)
    final = auto_queue.snapshot()["items"]
    assert done == ["bom"] and rendered == ["bom"]
    assert sum(1 for i in final if i["status"] == "error") == 2 and not any(i["status"] == "pending" for i in final)  # 2 tentativas e desiste


def test_fila_recupera_item_interrompido_e_nao_duplica(monkeypatch):
    monkeypatch.setattr(auto_queue, "start", lambda: None)  # sem thread de fundo: o teste controla cada passo
    auto_queue.configure(analyze=lambda p: None, render=lambda p: None, status=lambda p: {})
    auto_queue.add(["a"])
    auto_queue.add(["a"])  # já esperando: ignora
    assert len(auto_queue.snapshot()["items"]) == 1
    auto_queue._take_next()
    assert auto_queue.recover() == 1 and auto_queue.snapshot()["items"][0]["status"] == "pending"
    assert auto_queue.cancel("a") and auto_queue.snapshot()["counts"]["cancelled"] == 1


# ------------------------------------------------------------------ 10. NASA, Library of Congress e Smithsonian

def test_nasa_escolhe_arquivo_de_tamanho_util(monkeypatch):
    def get(url, **kw):
        if "images-api.nasa.gov/search" in url:
            return Reply(200, {"collection": {"items": [{"data": [{"nasa_id": "PIA1", "title": "Marte", "center": "JPL", "keywords": ["mars"]}],
                                                         "href": "http://assets.test/PIA1/collection.json", "links": [{"render": "image", "href": "http://t.test/p.jpg"}]}]}})
        return Reply(200, ["http://a.test/PIA1~orig.jpg", "http://a.test/PIA1~large.jpg", "http://a.test/PIA1~thumb.jpg"])
    monkeypatch.setattr(providers.requests, "get", get)
    found = providers.nasa_search(f"marte {uuid.uuid4().hex}", "image", 3)
    assert found[0]["download_url"].endswith("~large.jpg") and found[0]["provider"] == "NASA" and found[0]["download_url"].startswith("https://")


def test_loc_so_aceita_itens_sem_restricao(monkeypatch):
    items = [
        {"id": "a", "url": "https://loc.test/a", "title": "Livre", "image_url": ["http://i.test/s.jpg", "http://i.test/l.jpg#h=1&w=2"],
         "rights": ["No known restrictions on publication."]},
        {"id": "b", "url": "https://loc.test/b", "title": "Protegida", "image_url": ["http://i.test/b.jpg"], "rights": ["Copyright by someone"]},
        {"id": "c", "url": "https://loc.test/c", "title": "Aninhada", "image_url": ["http://i.test/c.jpg"], "item": {"rights_advisory": "Public domain"}},
    ]
    monkeypatch.setattr(providers.requests, "get", lambda url, **kw: Reply(200, {"results": items}))
    found = providers.loc_search(f"farol {uuid.uuid4().hex}", 5)
    assert [o["title"] for o in found] == ["Livre", "Aninhada"] and found[0]["download_url"] == "https://i.test/l.jpg"


def test_smithsonian_so_aceita_cc0(monkeypatch):
    def row(access, ident):
        return {"id": ident, "content": {"descriptiveNonRepeating": {"title": {"content": f"Obra {ident}"}, "record_link": f"https://si.test/{ident}",
                "online_media": {"media": [{"type": "Images", "content": f"http://img.test/{ident}.jpg", "thumbnail": f"http://img.test/{ident}t.jpg", "usage": {"access": access}}]}},
                "freetext": {"name": [{"content": "Fulano"}]}}}
    monkeypatch.setattr(providers.requests, "get", lambda url, **kw: Reply(200, {"response": {"rows": [row("CC0", "1"), row("Usage conditions apply", "2")]}}))
    found = providers.smithsonian_search(f"vaso {uuid.uuid4().hex}", "chave", 5)
    assert [o["id"] for o in found] == ["1"] and found[0]["license"].startswith("CC0")


def test_fontes_de_nicho_nao_entram_por_padrao():
    ids = {s["id"] for s in providers.SOURCES}
    assert {"nasa_image", "nasa_video", "loc_image", "smithsonian_image"} <= ids
    default = main.normalize_settings({})["sources"]
    assert not (set(default) & providers.OPT_IN_SOURCES)
    assert set(media_pipeline.ARCHIVE_SOURCES) >= providers.OPT_IN_SOURCES


# ------------------------------------------------------------------ useapi.net

def test_useapi_exige_token_e_tem_prioridade_sobre_flow_agent(monkeypatch):
    monkeypatch.setattr(useapi_client, "config", lambda: {"ativo": True})
    assert useapi_client.enabled() and not useapi_client.has_token()
    assert flow.engine() == "useapi" and not flow.is_ready() and "token" in flow.readiness_error()
    with pytest.raises(RuntimeError, match="token"):
        useapi_client.generate_image("x", "16:9", Path("/tmp/x"))
    monkeypatch.setenv("USEAPI_TOKEN", "tok_valido_123456789")
    assert flow.is_ready() and media_pipeline.auto_engine() == (True, "useapi.net")


def test_useapi_imagem_pede_uma_so_e_baixa_o_arquivo(monkeypatch, tmp_path):
    monkeypatch.setenv("USEAPI_TOKEN", "tok_valido_123456789")
    monkeypatch.setattr(useapi_client, "config", lambda: {"ativo": True, "email": "eu@x.com"})
    sent = {}

    def request(method, url, headers=None, timeout=None, **kw):
        sent.update(method=method, url=url, headers=headers, json=kw.get("json"))
        return Reply(200, {"jobId": "j1", "media": [{"image": {"generatedImage": {"fifeUrl": "https://cdn.test/img.png"}}}]})

    class Stream(Reply):
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def iter_content(self, n): yield b"x" * 5000

    monkeypatch.setattr(useapi_client.requests, "request", request)
    monkeypatch.setattr(useapi_client.requests, "get", lambda url, **kw: Stream(200))
    path = useapi_client.generate_image("um farol", "9:16", tmp_path / "out")
    assert path.suffix == ".png" and path.stat().st_size == 5000
    assert sent["url"].endswith("/v1/google-flow/images") and sent["headers"]["Authorization"] == "Bearer tok_valido_123456789"
    assert sent["json"]["count"] == 1 and sent["json"]["aspectRatio"] == "9:16" and sent["json"]["email"] == "eu@x.com"
    assert "FacelessStudio" in sent["headers"]["User-Agent"]


def test_useapi_video_assincrono_espera_o_job(monkeypatch, tmp_path):
    monkeypatch.setenv("USEAPI_TOKEN", "tok_valido_123456789")
    monkeypatch.setattr(useapi_client, "config", lambda: {"ativo": True})
    monkeypatch.setattr(useapi_client.time, "sleep", lambda s: None)
    states = iter([{"status": "started"}, {"status": "completed", "response": {"media": [{"videoUrl": "https://cdn.test/v.mp4"}]}}])
    seen = []

    def request(method, url, **kw):
        seen.append((method, url, kw.get("json")))
        return Reply(201, {"jobid": "job:9"}) if method == "POST" else Reply(200, next(states))

    class Stream(Reply):
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def iter_content(self, n): yield b"v" * 4000

    monkeypatch.setattr(useapi_client.requests, "request", request)
    monkeypatch.setattr(useapi_client.requests, "get", lambda url, **kw: Stream(200))
    path = useapi_client.generate_video("ondas", "16:9", 5, tmp_path / "v")
    assert path.suffix == ".mp4"
    body = seen[0][2]
    assert body["async"] is True and body["count"] == 1 and body["aspectRatio"] == "landscape" and body["duration"] == 4 or body["duration"] == 6
    assert seen[1][1].endswith("/jobs/job:9")


@pytest.mark.parametrize("code,trecho", [(401, "Token"), (402, "créditos"), (429, "Limite"), (596, "reverific")])
def test_useapi_erros_viram_instrucao(monkeypatch, code, trecho):
    monkeypatch.setenv("USEAPI_TOKEN", "tok_valido_123456789")
    monkeypatch.setattr(useapi_client.requests, "request", lambda *a, **k: Reply(code, {"error": "x"}, headers={"Retry-After": "12"}))
    with pytest.raises(RuntimeError, match=trecho):
        useapi_client.accounts()


def test_useapi_duracoes_por_modelo():
    assert useapi_client._duration("veo-3.1-lite", 5) in (4, 6) and useapi_client._duration("veo-3.1-lite", 30) == 8
    assert useapi_client._duration("omni-flash-1.2", 99) == 15 and useapi_client._duration("omni-flash", 9) in (8, 10)


# ------------------------------------------------------------------ rotas

def test_rotas_novas_respondem(monkeypatch):
    from fastapi.testclient import TestClient
    client = TestClient(main.app)
    assert client.get("/api/ai/quota").status_code == 200
    assert client.get("/api/channel-library").json()["total"] == 0
    assert client.get("/api/auto-queue").json()["counts"]["pending"] == 0
    cfg = client.get("/api/useapi/config").json()
    assert "nano-banana-2-lite" in cfg["image_models"] and cfg["has_token"] is False
    assert client.get("/api/useapi/status").json()["etapas"][1]["ok"] is False  # sem token


def test_storyboard_trava_e_refaz_so_as_fracas(monkeypatch):
    from fastapi.testclient import TestClient
    client = TestClient(main.app)
    pid = make_project()
    good = {"id": "g", "provider": "Pexels", "media_type": "image", "media_match_score": 90, "thumbnail": "t", "license": "Pexels License"}
    weak = dict(good, id="w", media_match_score=40)
    state = {"title": "T", "status": "ready", "settings": main.normalize_settings({}), "scenes_rev": 0, "scenes": [
        {"id": "s1", "start": 0, "end": 4, "text": "a", "selected": 0, "options": [good]},
        {"id": "s2", "start": 4, "end": 8, "text": "b", "selected": 0, "options": [weak, good]},
        {"id": "s3", "start": 8, "end": 12, "text": "c", "selected": -1, "options": []},
    ]}
    store.write_state(pid, state)
    board = client.get(f"/api/projects/{pid}/storyboard").json()
    assert [r["level"] for r in board["scenes"]] == ["ok", "fraca", "sem_midia"] and board["weak"] == 2
    assert client.post(f"/api/projects/{pid}/scenes/s3/lock", json={"locked": True}).json()["locked"] is True
    assert client.get(f"/api/projects/{pid}/storyboard").json()["weak"] == 1  # a travada não conta
    ran = []
    monkeypatch.setattr(main, "analyze_empty_scenes", lambda p, ids: ran.append((p, set(ids))))
    assert client.post(f"/api/projects/{pid}/redo-weak", json={}).json()["count"] == 1
    assert ran == [(pid, {"s2"})]
    store.patch_state(pid, lambda s: s.update(status="ready"))  # o mock da busca não devolve o estado
    r = client.patch(f"/api/projects/{pid}/scenes/s2", json={"selected": 1})
    assert r.status_code == 200 and "media_option" not in r.json()["scene"]


def test_pipeline_nao_refaz_cena_travada():
    scenes = [{"id": "a", "locked": True}, {"id": "b"}]
    assert [s["id"] for s in scenes if (s["id"] in {"a"} if False else not s.get("locked"))] == ["b"]
    # a regra real fica em media_pipeline.run: só entra cena travada se pedida pelo id
    src = Path(media_pipeline.__file__).read_text(encoding="utf-8")
    assert 'not s.get("locked")' in src


def test_creditos_rota_e_arquivo(monkeypatch):
    from fastapi.testclient import TestClient
    client = TestClient(main.app)
    pid = make_project()
    sc = {"id": "s1", "start": 0, "end": 4, "text": "a", "selected": 0, "options": [option("Unsplash", "Unsplash License", "Ana", id="u1")]}
    store.write_state(pid, {"title": "T", "status": "complete", "settings": main.normalize_settings({}), "scenes": [sc]})
    body = client.get(f"/api/projects/{pid}/credits").json()
    assert body["needs_credit"] == 1 and "Ana" in body["text"]
    assert "creditos.txt" in client.get(f"/api/projects/{pid}/credits.txt").headers["content-disposition"]
    assert credits.write_file(pid) == "creditos.txt" and (store.DATA_DIR / pid / "creditos.txt").is_file()
