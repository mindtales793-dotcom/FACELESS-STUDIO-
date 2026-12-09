"""Enquadramento inteligente: o recorte para 9:16 (ou 16:9) segue o assunto, não o centro.

A IA já devolve o ponto do assunto principal ao conferir a prévia (`focus`). Quando ela não
viu a mídia (ou estava desligada), um cálculo local de "onde há mais detalhe" decide o ponto.
"""
from __future__ import annotations

import math
import subprocess
from pathlib import Path
from typing import Any

from store import ffmpeg_path

GRID = 48  # a miniatura analisada tem GRID x GRID pixels em tons de cinza


def crop_matters(media_w: int, media_h: int, target_w: int, target_h: int) -> bool:
    """Só vale a pena mudar o ponto de corte quando o recorte descarta uma parte grande do quadro."""
    if not (media_w and media_h and target_w and target_h):
        return False
    return abs(math.log((media_w / media_h) / (target_w / target_h))) > 0.15


def clamp_focus(value: Any) -> tuple[float, float] | None:
    try:
        x, y = float(value[0]), float(value[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    if math.isnan(x) or math.isnan(y):
        return None
    return (max(0.15, min(0.85, x)), max(0.15, min(0.85, y)))


def crop_expr(focus: tuple[float, float] | None) -> str:
    """Parte final do filtro crop: posição do recorte para centralizar o ponto de foco."""
    if not focus:
        return ""
    fx, fy = focus
    return f":x='max(0,min(iw-ow,{fx:.3f}*iw-ow/2))':y='max(0,min(ih-oh,{fy:.3f}*ih-oh/2))'"


def saliency_focus(gray: bytes, grid: int = GRID) -> tuple[float, float] | None:
    """Centro de gravidade do detalhe (gradiente) da imagem, com leve preferência pelo centro."""
    if len(gray) < grid * grid:
        return None
    total = sx = sy = 0.0
    for y in range(1, grid - 1):
        row = y * grid
        for x in range(1, grid - 1):
            gx = gray[row + x + 1] - gray[row + x - 1]
            gy = gray[row + grid + x] - gray[row - grid + x]
            magnitude = (gx * gx + gy * gy) ** 0.5
            # centro pesa um pouco mais: assuntos raramente ficam colados na borda
            centre = 1.0 - 0.35 * (((x / grid - 0.5) ** 2 + (y / grid - 0.5) ** 2) ** 0.5)
            weight = magnitude * centre
            total += weight
            sx += weight * x
            sy += weight * y
    if total < 1e-6:
        return None
    return clamp_focus((sx / total / grid, sy / total / grid))


def local_focus(path: Path, media_type: str, duration: float = 0.0) -> tuple[float, float] | None:
    """Ponto de foco calculado só com o FFmpeg (sem IA). Para vídeo usa o quadro do meio."""
    try:
        cmd = [str(ffmpeg_path()), "-v", "error"]
        if media_type != "image" and duration > 1:
            cmd += ["-ss", f"{duration / 2:.2f}"]
        cmd += ["-i", str(path), "-frames:v", "1", "-vf", f"scale={GRID}:{GRID},format=gray", "-f", "rawvideo", "-"]
        done = subprocess.run(cmd, capture_output=True, timeout=40, check=True)
        return saliency_focus(done.stdout)
    except Exception:
        return None
