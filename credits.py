"""Créditos e licenças: o texto pronto para a descrição do vídeo.

Lê a mídia que cada cena realmente usa e monta, por fonte, autor, link e licença. Separa o que
exige atribuição do que é só cortesia e avisa o que precisa de conferência antes de publicar
(clipe do YouTube sem Creative Commons, licença desconhecida, mídia gerada por IA).
"""
from __future__ import annotations

import html
import re
from typing import Any

from store import project_dir, read_state

# Licenças em que não existe obrigação de crédito (domínio público / licenças próprias dos bancos).
FREE_MARKERS = ("cc0", "public domain", "domínio público", "dominio publico", "pdm", "pexels", "pixabay",
                "storyblocks", "no known", "sem restrições", "nasa", "unsplash license")
ATTRIBUTION_MARKERS = ("cc by", "cc-by", "by-sa", "by 4", "by 3", "by 2", "attribution", "atribuição", "creative commons")
AI_MARKERS = ("gerado por ia", "google flow", "flow agent")
# Fontes em que o crédito é exigido pelos termos do próprio banco, mesmo sem licença Creative Commons.
ALWAYS_CREDIT = ("unsplash", "coverr")


def _clean(value: Any, limit: int = 160) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", "", str(value or "")))
    return " ".join(text.split())[:limit]


def classify(option: dict[str, Any]) -> dict[str, Any]:
    """Situação de uso de uma mídia: 'livre', 'credito', 'ia', 'verificar' ou 'autorizacao'."""
    provider = _clean(option.get("provider"), 60)
    license_name = _clean(option.get("license"), 200)
    lower = f"{provider} {license_name}".lower()
    creator = _clean(option.get("photographer"), 120)
    if option.get("local_file") and (creator in ("Você", "") or creator.lower().startswith("você")):
        return {"status": "livre", "label": "Arquivo seu", "credit": False}
    if any(marker in lower for marker in AI_MARKERS) or creator.lower().startswith(("gerado por ia", "ia ·", "flow agent")):
        return {"status": "ia", "label": "Gerado por IA", "credit": False}
    if "youtube" in provider.lower() or "youtube" in lower:
        if option.get("youtube_cc") or "creative commons" in lower or "cc by" in lower:
            return {"status": "credito", "label": "Creative Commons (CC BY) no YouTube", "credit": True}
        return {"status": "autorizacao", "label": "Licença padrão do YouTube: precisa de autorização do dono", "credit": True}
    if any(name in provider.lower() for name in ALWAYS_CREDIT):
        return {"status": "credito", "label": license_name or provider, "credit": True}
    if "by-sa" in lower or "sharealike" in lower or "share alike" in lower:
        return {"status": "credito", "label": license_name or "CC BY-SA", "credit": True, "note": "ShareAlike: o vídeo pode precisar da mesma licença"}
    if any(marker in lower for marker in FREE_MARKERS) and not any(m in lower for m in ATTRIBUTION_MARKERS):
        return {"status": "livre", "label": license_name or provider, "credit": False}
    if any(marker in lower for marker in ATTRIBUTION_MARKERS):
        return {"status": "credito", "label": license_name or "Creative Commons", "credit": True}
    if not license_name or "verificar" in lower or "não informada" in lower or "nao informada" in lower:
        return {"status": "verificar", "label": license_name or "Licença não informada", "credit": True}
    return {"status": "livre", "label": license_name, "credit": False}


def _timestamp(seconds: Any) -> str:
    try:
        total = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return "0:00"
    return f"{total // 60}:{total % 60:02d}"


def _chosen_option(scene: dict[str, Any]) -> dict[str, Any] | None:
    options = scene.get("options") or []
    try:
        # depois da montagem, vale a mídia que realmente entrou no vídeo (pode ser a reserva, se a escolhida falhou)
        index = int(scene.get("media_option", scene.get("selected", 0)))
    except (TypeError, ValueError):
        index = 0
    if 0 <= index < len(options) and not options[index].get("preview_only"):
        return options[index]
    return None


def build(pid: str, state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Relatório de créditos do projeto, uma linha por mídia (cenas repetidas são agrupadas)."""
    state = state or read_state(pid)
    scenes = sorted(state.get("scenes", []), key=lambda s: float(s.get("start") or 0))
    entries: dict[tuple[str, str], dict[str, Any]] = {}
    without_media = 0
    for number, scene in enumerate(scenes, 1):
        option = _chosen_option(scene)
        if not option:
            without_media += 1
            continue
        key = (str(option.get("provider")), str(option.get("id") or option.get("local_file") or option.get("source_url")))
        info = classify(option)
        entry = entries.setdefault(key, {
            "provider": _clean(option.get("provider"), 60), "author": _clean(option.get("photographer"), 120),
            "title": _clean(option.get("title") or option.get("description"), 120),
            "license": info["label"], "status": info["status"], "credit": info["credit"],
            "note": info.get("note", ""), "url": str(option.get("source_url") or ""), "media_type": option.get("media_type"),
            "scenes": [], "first_start": scene.get("start", 0),
        })
        entry["scenes"].append(number)
    items = sorted(entries.values(), key=lambda e: float(e["first_start"] or 0))
    for item in items:
        item["at"] = _timestamp(item["first_start"])
    warnings: list[str] = []
    for item in items:
        where = f"cena(s) {', '.join(str(n) for n in item['scenes'][:6])}"
        if item["status"] == "autorizacao":
            warnings.append(f"{item['provider']} ({where}): licença padrão do YouTube. Use só com autorização do dono do vídeo ou troque a mídia.")
        elif item["status"] == "verificar":
            warnings.append(f"{item['provider']} ({where}): a licença não veio informada. Abra o link e confira antes de publicar.")
    if any(item["status"] == "ia" for item in items):
        warnings.append("Há mídia gerada por IA. O YouTube pede que você marque 'conteúdo alterado ou sintético' quando ele parecer realista.")
    if without_media:
        warnings.append(f"{without_media} cena(s) estão sem mídia escolhida e ficam de fora dos créditos.")
    return {"title": state.get("title", ""), "items": items, "warnings": warnings, "scene_count": len(scenes),
            "needs_credit": sum(1 for i in items if i["credit"] and i["status"] != "autorizacao")}


def to_text(report: dict[str, Any]) -> str:
    """Bloco pronto para colar na descrição do YouTube."""
    credited = [i for i in report["items"] if i["status"] in ("credito", "autorizacao", "verificar")]
    courtesy = [i for i in report["items"] if i["status"] == "livre" and i["provider"]]
    lines: list[str] = []
    if credited:
        lines.append("Créditos de imagens e vídeos:")
        for item in credited:
            author = item["author"] if item["author"] and item["author"] != item["provider"] else ""
            head = f"{item['at']} · " + (f"\"{item['title']}\" " if item["title"] else "") + (f"por {author} " if author else "") + f"({item['provider']}, {item['license']})"
            lines.append(head + (f" {item['url']}" if item["url"] else ""))
            if item["note"]:
                lines.append(f"   Atenção: {item['note']}")
    providers = sorted({i["provider"] for i in courtesy})
    if providers:
        lines.append(("\n" if lines else "") + "Mídia livre de bancos: " + ", ".join(providers) + ".")
    if any(i["status"] == "ia" for i in report["items"]):
        lines.append("Algumas cenas foram geradas com inteligência artificial.")
    return "\n".join(lines).strip() or "Nenhuma mídia exige crédito neste vídeo."


def write_file(pid: str) -> str:
    """Grava creditos.txt na pasta do projeto (chamado ao terminar a montagem)."""
    report = build(pid)
    text = to_text(report)
    if report["warnings"]:
        text += "\n\n--- Conferir antes de publicar ---\n" + "\n".join(f"- {w}" for w in report["warnings"])
    path = project_dir(pid) / "creditos.txt"
    path.write_text(text + "\n", encoding="utf-8")
    return path.name
