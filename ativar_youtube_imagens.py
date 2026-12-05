from __future__ import annotations

import shutil
import sys
from datetime import datetime
from pathlib import Path


PATCHES: dict[str, list[tuple[str, str, str]]] = {
    "static/app.js": [
        (
            "mostrar a fonte YouTube · quadro na categoria de imagens",
            "const list = c.sources.filter(s => s.kind === kind && s.id !== 'youtube_frame');",
            "const list = c.sources.filter(s => s.kind === kind);",
        ),
    ],
    "youtube_mgr.py": [
        (
            "pedir ao OpenRouter o instante do melhor quadro",
            '        "reason (frase em português) e visual_summary (frase)."',
            '        "reason (frase em português), visual_summary (frase) e frame_seconds (segundo exato do melhor quadro dentro do trecho)."',
        ),
        (
            "validar e guardar o instante do quadro, usando o meio do trecho como fallback",
            '    end = min(end, start + limit, source_duration)\n    if end - start < 0.8:\n        raise RuntimeError("O trecho encontrado é curto demais para montar uma cena.")\n    return {',
            '    end = min(end, start + limit, source_duration)\n    if end - start < 0.8:\n        raise RuntimeError("O trecho encontrado é curto demais para montar uma cena.")\n    # Alguns modelos podem não devolver frame_seconds; nesse caso, usa o meio do trecho.\n    frame_seconds = (start + end) / 2\n    try:\n        candidate_frame = _seconds(result.get("frame_seconds", frame_seconds))\n        if start <= candidate_frame < end:\n            frame_seconds = candidate_frame\n    except (TypeError, ValueError):\n        pass\n    return {',
        ),
        (
            "retornar o segundo absoluto e o deslocamento relativo do quadro",
            '        "duration": round(end - start, 3),\n        "confidence": round(confidence, 3),',
            '        "duration": round(end - start, 3),\n        "frame_seconds": round(frame_seconds, 3),\n        "frame_offset_seconds": round(frame_seconds - start, 3),\n        "confidence": round(confidence, 3),',
        ),
    ],
    "main.py": [
        (
            "extrair o quadro no instante indicado pelo OpenRouter, com fallback seguro",
            '        frame_time = max(0.0, min(clip_duration - 0.05, clip_duration / 2))',
            '        try:\n            requested_frame_time = float(match.get("frame_offset_seconds", clip_duration / 2))\n        except (TypeError, ValueError):\n            requested_frame_time = clip_duration / 2\n        frame_time = max(0.0, min(max(0.0, clip_duration - 0.05), requested_frame_time))',
        ),
        (
            "selecionar automaticamente a foto quando a preferência do projeto for imagem",
            '            sc["selected"] = 0\n            sc["status"] = "found"\n            sc["youtube_match"] = match',
            '            # Se o projeto prefere imagens, inicia pelo quadro extraído; caso contrário, pelo clipe.\n            sc["selected"] = 1 if settings.get("media_pref") == "image" else 0\n            sc["status"] = "found"\n            sc["youtube_match"] = match',
        ),
    ],
}


def main() -> int:
    # O script deve ficar na raiz do projeto, ao lado de main.py.
    root = Path(__file__).resolve().parent
    if not (root / "main.py").is_file() or not (root / "static" / "app.js").is_file():
        # Permite executar a partir do CMD aberto na raiz, mesmo se o script estiver em outro local.
        cwd = Path.cwd()
        if (cwd / "main.py").is_file() and (cwd / "static" / "app.js").is_file():
            root = cwd
        else:
            print("ERRO: não encontrei main.py e static\\app.js na pasta do projeto.")
            print("Coloque este script na pasta FACELESS-STUDIO, junto de main.py, e execute novamente.")
            return 2

    changed: dict[Path, str] = {}
    errors: list[str] = []

    for relative, operations in PATCHES.items():
        path = root / relative
        if not path.is_file():
            errors.append(f"Arquivo não encontrado: {relative}")
            continue
        try:
            content = path.read_text(encoding="utf-8-sig")
        except Exception as exc:
            errors.append(f"Não consegui ler {relative}: {exc}")
            continue

        original = content
        for description, old, new in operations:
            count = content.count(old)
            if count == 0:
                # Permite rodar o corretor novamente sem duplicar alterações.
                if new in content:
                    continue
                errors.append(f"Não achei o trecho necessário em {relative}: {description}")
                break
            if count != 1:
                errors.append(f"Trecho repetido {count} vezes em {relative}: {description}. Nenhuma alteração foi feita nesse arquivo.")
                break
            content = content.replace(old, new, 1)
        else:
            if content != original:
                changed[path] = content

    if errors:
        print("Não apliquei as alterações porque a versão dos arquivos não corresponde exatamente ao esperado:")
        for error in errors:
            print(f" - {error}")
        print("Seus arquivos originais foram mantidos. Envie essas mensagens para eu adaptar o corretor à sua versão.")
        return 1

    if not changed:
        print("Os trechos desta correção já parecem estar aplicados. Nenhum arquivo foi alterado.")
        return 0

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backups: list[Path] = []
    try:
        for path, new_content in changed.items():
            backup = path.with_name(path.name + f".backup_youtube_images_{stamp}")
            shutil.copy2(path, backup)
            backups.append(backup)
            path.write_text(new_content, encoding="utf-8")
    except Exception as exc:
        print(f"ERRO ao gravar os arquivos: {exc}")
        print("Backups criados até agora:")
        for backup in backups:
            print(f" - {backup}")
        return 3

    print("Correção aplicada com sucesso!\n")
    for path in changed:
        print(f"Atualizado: {path.relative_to(root)}")
    print("\nBackups originais:")
    for backup in backups:
        print(f" - {backup.relative_to(root)}")
    print("\nO que mudou:")
    print(" - YouTube · quadro agora aparece em Mídia > Fotos e imagens (continua desmarcado por padrão).")
    print(" - O OpenRouter pode informar o segundo exato do melhor quadro dentro do trecho localizado.")
    print(" - O FFmpeg usa esse instante; se o modelo não informar um tempo válido, usa o meio do trecho.")
    print(" - Quando a preferência do projeto for Imagem, a foto extraída fica selecionada automaticamente.")
    print("\nReinicie o Faceless Studio e atualize o navegador com Ctrl+F5.")
    print("Lembre-se: só importe conteúdo do YouTube quando tiver autorização/licença para reutilizá-lo.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
