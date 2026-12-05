from __future__ import annotations

import argparse
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

API_REPLACEMENT = r'''async function api(url, opts = {}) {
  // Timeout padrão amplo para uploads e operações normais; a inicialização
  // define limites menores explicitamente para saúde e catálogo.
  const { timeoutMs = 120000, signal: callerSignal, ...fetchOptions } = opts;
  const controller = new AbortController();
  let timedOut = false;
  const timeout = Math.max(1000, Number(timeoutMs) || 120000);
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeout);
  const abortFromCaller = () => controller.abort();

  if (callerSignal) {
    if (callerSignal.aborted) controller.abort();
    else callerSignal.addEventListener('abort', abortFromCaller, { once: true });
  }

  try {
    const res = await fetch(url, { ...fetchOptions, signal: controller.signal });
    const ct = res.headers.get('content-type') || '';
    const body = ct.includes('json') ? await res.json() : await res.text();
    const onLogin = String(url).startsWith('/api/login');

    if (res.status === 401 && !onLogin) {
      const overlay = $('#loginOverlay');
      if (overlay) overlay.hidden = false;
      throw new Error('Acesso protegido. Faça login para continuar.');
    }
    if (!res.ok) throw new Error((body && (body.detail || body.message)) || `Erro ${res.status}`);
    return body;
  } catch (err) {
    if (timedOut) throw new Error(`Tempo limite excedido ao acessar ${url}.`);
    if (callerSignal?.aborted) throw err;
    if (err?.name === 'AbortError') throw new Error(`Requisição cancelada ao acessar ${url}.`);
    throw err;
  } finally {
    clearTimeout(timer);
    if (callerSignal) callerSignal.removeEventListener('abort', abortFromCaller);
  }
}'''

HEALTH_REPLACEMENT = r'''function renderHealth() {
  const h = S.health || {};
  const src = S.catalog?.sources || [];
  const ready = src.filter(s => s.ready).length;
  const serverOk = h.ok === true;
  const li = (cls, text) => `<li><span class="dot ${cls}"></span>${text}</li>`;
  $('#healthList').innerHTML = [
    li(serverOk ? 'ok' : 'bad', serverOk ? 'Servidor conectado' : `Servidor sem resposta${h.error ? ` · ${esc(h.error).slice(0, 54)}` : ''}`),
    li(h.ffmpeg_available ? 'ok' : 'bad', h.ffmpeg_available ? 'FFmpeg ativo' : 'FFmpeg ausente'),
    li(h.subtitles_available ? 'ok' : 'warn', h.subtitles_available ? 'Legendas queimadas' : 'Sem libass (legendas)'),
    li(ready >= 3 ? 'ok' : 'warn', `${ready} de ${src.length} bancos prontos`),
    li(h.fish_audio ? 'ok' : '', h.fish_audio ? 'Fish Audio ligado' : 'Fish Audio sem chave'),
    li(h.flow_ai ? 'ok' : '', h.flow_ai ? 'IA do Google Flow ligada' : 'IA do Google Flow sem chave'),
    li(h.groq ? 'ok' : '', h.groq ? 'Groq (Whisper) ligado' : 'Groq sem chave'),
  ].join('');
  const logout = $('#logoutBtn');
  if (logout && h.password_enabled) logout.hidden = false;
  // Mantém a rolagem lateral atual; não força a barra para o fim ao atualizar.
}'''

INIT_REPLACEMENT = r'''async function init() {
  const healthList = document.getElementById('healthList');
  const showHealthFailure = message => {
    if (healthList) healthList.innerHTML = `<li title="${esc(message)}"><span class="dot bad"></span> Offline · ${esc(message).slice(0, 54)}</li>`;
  };

  try {
    // A saúde é atualizada imediatamente; não espera música, projetos ou outras telas.
    try {
      S.health = await api('/api/health', { timeoutMs: 8000 });
      if (S.health?.ok && healthList) {
        healthList.innerHTML = '<li><span class="dot ok"></span>Servidor conectado</li>';
      } else {
        S.health = { ...(S.health || {}), ok: false, error: S.health?.error || 'resposta inválida do servidor' };
        showHealthFailure(S.health.error);
      }
    } catch (err) {
      S.health = { ok: false, error: err.message || 'servidor sem resposta' };
      showHealthFailure(S.health.error);
    }

    try {
      S.catalog = await api('/api/catalog', { timeoutMs: 20000 });
      // Renderiza o status antes de carregar música e projetos, que são etapas separadas.
      renderHealth();
    } catch (err) {
      showHealthFailure(`catálogo indisponível: ${err.message || 'erro desconhecido'}`);
      throw err;
    }

    if (!CREATE) {
      CREATE = { cfg: defaultCfg(), container: $('#createPane'), tabsEl: $('#createTabs'), tab: 'files', projectId: null };
      EDIT = { cfg: defaultCfg(), container: $('#editorPane'), tabsEl: $('#editorTabs'), tab: 'style', projectId: null };
      bindContext(CREATE);
      bindContext(EDIT);
    }

    hydrateIcons();
    renderHealth();
    renderPane(CREATE);
    updateSummary();
    updateCreateBar();

    // Carregamentos auxiliares não devem deixar a barra de saúde no estado inicial.
    try {
      await loadMusic();
    } catch (err) {
      console.warn('Não foi possível carregar a biblioteca de música:', err);
      toast(`Biblioteca de música indisponível: ${err.message || 'erro desconhecido'}`);
    }

    try {
      await loadProjects();
    } catch (err) {
      console.warn('Não foi possível carregar os projetos:', err);
      toast(`Projetos indisponíveis: ${err.message || 'erro desconhecido'}`);
    }

    const m = location.hash.match(/#p=([a-f0-9]{32})/);
    if (m) openProject(m[1]);
  } catch (err) {
    showHealthFailure(err.message || 'servidor indisponível');
    if (!String(err.message).toLowerCase().includes('login')) toast(err.message);
  }
}
init();'''


def replace_between(text: str, start_marker: str, end_marker: str, replacement: str, label: str) -> str:
    start = text.find(start_marker)
    if start < 0:
        raise ValueError(f'Não encontrei o início da seção: {label}')
    end = text.find(end_marker, start + len(start_marker))
    if end < 0:
        raise ValueError(f'Não encontrei o fim da seção: {label}')
    return text[:start] + replacement + text[end:]


def main() -> int:
    parser = argparse.ArgumentParser(description='Corrige a verificação do servidor no Faceless Cloud Studio.')
    parser.add_argument('arquivo', nargs='?', default='static/app.js', help='Caminho do app.js (padrão: static/app.js)')
    args = parser.parse_args()

    target = Path(args.arquivo).expanduser().resolve()
    if not target.is_file():
        print(f'ERRO: não encontrei o arquivo: {target}')
        print('Execute este script na pasta FACELESS-STUDIO ou informe o caminho correto do app.js.')
        return 2

    raw = target.read_bytes()
    has_bom = raw.startswith(b'\xef\xbb\xbf')
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        print(f'ERRO: o app.js não está em UTF-8: {exc}')
        return 2

    newline = '\r\n' if '\r\n' in text else '\n'
    original = text
    try:
        text = replace_between(
            text,
            'async function api(url, opts = {}) {',
            '\nconst jpost =',
            API_REPLACEMENT,
            'api()',
        )
        text = replace_between(
            text,
            'function renderHealth() {',
            "\n$$('.nav-item')",
            HEALTH_REPLACEMENT,
            'renderHealth()',
        )
        init_start = text.find('async function init() {')
        init_call = text.rfind('\ninit();')
        if init_start < 0 or init_call < init_start:
            raise ValueError('Não encontrei a função init() completa no final do app.js')
        text = text[:init_start] + INIT_REPLACEMENT + text[init_call + len('\ninit();'):]
    except ValueError as exc:
        print(f'ERRO: {exc}')
        print('Nenhuma alteração foi gravada.')
        return 2

    # Preserva o padrão de quebra de linha e eventual BOM do arquivo original.
    if newline == '\r\n':
        text = text.replace('\r\n', '\n').replace('\n', '\r\n')
    output = (('\ufeff' if has_bom else '') + text).encode('utf-8')
    if output == raw:
        print('O arquivo já parece estar atualizado; nenhuma alteração necessária.')
        return 0

    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    backup = target.with_name(f'{target.name}.backup-{stamp}')
    shutil.copy2(target, backup)
    target.write_bytes(output)

    print('Correção aplicada com sucesso.')
    print(f'Arquivo atualizado: {target}')
    print(f'Backup original:   {backup}')
    print('Agora reinicie o Faceless Cloud Studio e atualize a página com Ctrl+F5.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
