"""Filtro de qualidade técnica das mídias, antes de gastar a IA com elas.

Descarta o que quase certamente não presta (marca d'água de banco pago, logotipo, resolução
baixa demais para o vídeo, formato vertical num vídeo horizontal) e rebaixa o que é duvidoso.
Quando a IA olha a prévia, ela também aponta defeitos visuais: eles entram por aqui.
"""
from __future__ import annotations

import math
from typing import Any

import styles

# Palavras no título/descrição/tags que indicam marca d'água ou material de banco pago.
WATERMARK_WORDS = ("watermark", "marca d'água", "shutterstock", "getty images", "gettyimages", "istock", "alamy",
                   "adobe stock", "depositphotos", "dreamstime", "123rf", "bigstock", "pond5 preview", "preview only")
LOGO_WORDS = ("logo", "logotype", "wordmark", "brand identity")
# Defeitos que a IA pode apontar na prévia → nota máxima que a mídia ainda pode receber.
DEFECT_CAP = {"marca_dagua": 30, "logotipo": 35, "texto": 38, "baixa_qualidade": 45}
DEFECT_LABEL = {"marca_dagua": "marca d'água", "logotipo": "logotipo de marca", "texto": "texto grande na tela",
                "baixa_qualidade": "baixa qualidade"}


def _blob(option: dict[str, Any]) -> str:
    tags = option.get("tags") or []
    tags = " ".join(tags) if isinstance(tags, list) else str(tags)
    return f"{option.get('title') or ''} {option.get('description') or ''} {tags}".lower()


def target_size(settings: dict[str, Any]) -> tuple[int, int]:
    return styles.ratio_dimensions(str(settings.get("ratio", "16:9")), str(settings.get("quality", "720p")))


def assess(option: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    """{"drop": bool, "penalty": 0-30, "reasons": [...]} para uma opção."""
    reasons: list[str] = []
    penalty = 0.0
    drop = False
    blob = _blob(option)
    if option.get("preview_only"):
        return {"drop": False, "penalty": 0.0, "reasons": []}
    if any(word in blob for word in WATERMARK_WORDS):
        drop = True
        reasons.append("marca d'água ou material de banco pago")
    if any(f" {word} " in f" {blob} " for word in LOGO_WORDS):
        drop = True
        reasons.append("logotipo de marca")
    width, height = option.get("width"), option.get("height")
    try:
        width, height = int(width or 0), int(height or 0)
    except (TypeError, ValueError):
        width = height = 0
    if width > 0 and height > 0:
        target_w, target_h = target_size(settings)
        upscale = max(target_w / width, target_h / height)
        if upscale > 2.2:
            drop = True
            reasons.append(f"resolução baixa demais ({width}x{height})")
        elif upscale > 1.5:
            penalty += 12
            reasons.append(f"resolução abaixo do ideal ({width}x{height})")
        media_aspect, target_aspect = width / height, target_w / target_h
        mismatch = abs(math.log(media_aspect / target_aspect))
        if target_aspect > 1.2 and media_aspect < 0.9:
            drop = True  # vertical num vídeo horizontal: sobraria só uma faixa do quadro
            reasons.append("formato vertical num vídeo horizontal")
        elif target_aspect < 0.8 and media_aspect > 1.9:
            penalty += 8  # panorâmica num vídeo vertical: o recorte perde muito
            reasons.append("muito larga para vídeo vertical")
        elif mismatch > 0.6:
            penalty += 6
    duration = option.get("duration")
    if option.get("media_type") == "video" and isinstance(duration, (int, float)) and 0 < duration < 2.5:
        penalty += 8
        reasons.append("clipe muito curto")
    return {"drop": drop, "penalty": penalty, "reasons": reasons}


def prefilter(options: list[dict[str, Any]], settings: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Separa (aproveitáveis, descartadas). As aproveitáveis ganham `rank` menor quando há ressalvas."""
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for option in options:
        result = assess(option, settings)
        if result["drop"]:
            dropped.append({**option, "quality_reasons": result["reasons"]})
            continue
        if result["penalty"] or result["reasons"]:
            option = {**option, "rank": float(option.get("rank") or 0) - result["penalty"], "quality_reasons": result["reasons"]}
        kept.append(option)
    return kept, dropped


def apply_ai_defect(option: dict[str, Any], defect: str) -> None:
    """A IA apontou um defeito na prévia: limita a nota e registra o motivo."""
    defect = str(defect or "").strip().lower().replace(" ", "_")
    cap = DEFECT_CAP.get(defect)
    if cap is None:
        return
    option["media_defect"] = defect
    if int(option.get("media_match_score") or 0) > cap:
        option["media_match_score"] = cap
    reason = str(option.get("media_match_reason") or "")
    label = f"Defeito: {DEFECT_LABEL[defect]}."
    option["media_match_reason"] = f"{label} {reason}".strip()[:240]
