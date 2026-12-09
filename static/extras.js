'use strict';
/* Extras do estúdio: painel de cotas, storyboard, créditos, biblioteca do canal, fila de projetos e useapi.net.
   Carregado depois do app.js: usa os mesmos auxiliares globais ($, api, jpost, esc, ic, toast, S, showView). */

/* ---------- ligação com a troca de telas */
const __showViewOriginal = showView;
showView = function (name) {
  __showViewOriginal(name);
  try { extrasOnView(name); } catch (err) { console.error(err); }
};
let __queueTimer = null;
function extrasOnView(name) {
  clearInterval(__queueTimer); __queueTimer = null;
  if (name === 'keys') loadQuota();
  if (name === 'channel-library') loadLibrary();
  if (name === 'flow') loadUseapi();
  if (name === 'projects') {
    renderQueuePick(); loadQueue();
    __queueTimer = setInterval(() => { if (!$('#viewProjects').hidden) loadQueue(); }, 6000);
  }
}
const fmtSecs = s => (s >= 60 ? `${Math.round(s / 60)} min` : `${s}s`);
const LIC_LABEL = { livre: ['ok', 'Livre'], credito: ['warn', 'Dar crédito'], ia: ['', 'IA'], verificar: ['warn', 'Conferir'], autorizacao: ['warn', 'Precisa de autorização'] };

/* ---------- painel de cotas */
async function loadQuota() {
  const host = $('#quotaCard'); if (!host) return;
  let q;
  try { q = await api('/api/ai/quota'); } catch (err) { host.innerHTML = `<div class="note">${esc(err.message)}</div>`; return; }
  const names = { gemini: 'Gemini', groq: 'Groq', openrouter: 'OpenRouter' };
  const prov = (q.providers || []).map(p => {
    const bar = p.daily_limit ? `<div class="track" style="margin:6px 0"><div style="width:${p.percent}%"></div></div><small>${p.used} de ${p.daily_limit} usadas · restam ${p.remaining}</small>` : `<small>${p.ok} chamadas · defina AI_DAILY_LIMIT_${esc(p.id.toUpperCase())} no .env para ver quanto resta</small>`;
    const paused = (p.paused || []).map(x => `<span class="chip warn">${esc(x.model)} pausado ${fmtSecs(x.seconds)}</span>`).join(' ');
    return `<div class="quota-row"><b>${esc(names[p.id] || p.id)}</b><span class="chip ok">${p.ok} ok</span>${p.limit ? `<span class="chip warn">${p.limit} bloqueios por limite</span>` : ''}${p.error ? `<span class="chip">${p.error} erros</span>` : ''}${paused}${bar}</div>`;
  }).join('') || '<div class="empty" style="padding:10px"><b>Nenhuma chamada de IA hoje</b>O uso aparece aqui assim que o Diretor de IA trabalhar.</div>';
  const banks = (q.banks || []).map(b => `<span class="chip ${b.limit ? 'warn' : ''}">${esc(b.id)} · ${b.ok}${b.limit ? ` · ${b.limit} limite` : ''}${b.error ? ` · ${b.error} erro` : ''}</span>`).join(' ');
  const events = (q.events || []).slice(0, 6).map(e => `<li class="${e.level === 'warn' ? 'warn-text' : ''}"><small>${esc(e.t)}</small> ${esc(e.msg)}</li>`).join('');
  host.innerHTML = `<div class="card-title"><div><h3>${ic('sliders')} Cotas gratuitas de hoje</h3><p>O que o app já consumiu de cada IA e banco de mídia, e quando ele trocou de provedor por causa do limite.</p></div><button class="btn ghost small" id="quotaRefresh">${ic('refresh')} Atualizar</button></div>
    <div class="stack">${prov}${banks ? `<div><div class="lbl" style="margin:6px 0">Bancos de mídia (buscas hoje)</div>${banks}</div>` : ''}${events ? `<div><div class="lbl" style="margin:6px 0">Últimos avisos</div><ul class="quota-events">${events}</ul></div>` : ''}<small>${esc(q.note || '')}</small></div>`;
}
document.addEventListener('click', e => { if (e.target.closest('#quotaRefresh')) loadQuota(); });

/* ---------- créditos e licenças */
async function loadCredits() {
  const body = $('#creditsBody'); const id = S.projectId; if (!body || !id) return;
  body.innerHTML = '<span class="spin"></span> Lendo as licenças…';
  try {
    const r = await api(`/api/projects/${id}/credits`);
    S.creditsText = r.text || '';
    const rows = (r.items || []).map(i => {
      const [cls, label] = LIC_LABEL[i.status] || ['', i.status];
      return `<tr><td>${esc(i.at)}</td><td>${esc(i.provider)}${i.author ? `<br><small>${esc(i.author)}</small>` : ''}</td><td><span class="chip ${cls}">${esc(label)}</span><br><small>${esc(i.license)}</small></td><td>${i.url ? `<a href="${esc(i.url)}" target="_blank" rel="noopener">abrir</a>` : ''}</td></tr>`;
    }).join('');
    body.innerHTML = `${(r.warnings || []).map(w => `<div class="note" style="margin-bottom:8px">${esc(w)}</div>`).join('')}
      <table class="credit-table"><thead><tr><th>Início</th><th>Fonte</th><th>Licença</th><th></th></tr></thead><tbody>${rows}</tbody></table>
      <pre style="white-space:pre-wrap;font:12px/1.6 var(--mono);color:#aebbd4;margin:12px 0">${esc(S.creditsText)}</pre>
      <div class="row"><button class="btn ghost small" data-act="copy-credits">${ic('copy')} Copiar para a descrição</button><a class="btn ghost small" href="/api/projects/${id}/credits.txt">${ic('file')} Baixar creditos.txt</a><button class="btn ghost small" id="libSaveProject">${ic('box')} Guardar na biblioteca do canal</button></div>`;
  } catch (err) { body.innerHTML = `<div class="note">${esc(err.message)}</div>`; }
}
document.addEventListener('click', async e => {
  if (!e.target.closest('#libSaveProject')) return;
  try { const r = await jpost(`/api/projects/${S.projectId}/library-save`); toast(`${r.saved} mídias guardadas na biblioteca do canal.`); } catch (err) { toast(err.message); }
});

/* ---------- storyboard */
const SB = { open: false };
const LEVEL = { ok: ['ok', 'Aprovada'], fraca: ['warn', 'Nota baixa'], sem_midia: ['warn', 'Sem mídia'] };
async function loadStoryboard() {
  const host = $('#storyboardPanel'); const id = S.projectId; if (!host || !id) return;
  host.hidden = false;
  let b;
  try { b = await api(`/api/projects/${id}/storyboard${SB.threshold ? `?threshold=${SB.threshold}` : ''}`); } catch (err) { host.innerHTML = `<div class="note">${esc(err.message)}</div>`; return; }
  SB.threshold = b.threshold;
  const busy = ['searching', 'rendering', 'queued_render', 'queued'].includes(b.status);
  const cards = b.scenes.map(sc => {
    const [cls, label] = LEVEL[sc.level];
    const chosen = sc.options[sc.selected];
    const thumb = chosen && chosen.thumbnail ? `<img src="${esc(chosen.thumbnail)}" alt="" loading="lazy">` : `<div class="sb-empty">${ic('image')}</div>`;
    const alts = sc.options.filter(o => !o.preview_only && o.index !== sc.selected).slice(0, 6).map(o => `<button class="sb-alt" data-sb-pick="${sc.id}" data-i="${o.index}" title="${esc((o.provider || '') + ' · nota ' + (o.score ?? '?') + (o.reason ? ' · ' + o.reason : ''))}" ${busy ? 'disabled' : ''}><img src="${esc(o.thumbnail || '')}" alt="" loading="lazy"><b>${o.score ?? '–'}</b></button>`).join('');
    const lic = chosen ? (LIC_LABEL[chosen.license.status] || ['', '']) : null;
    return `<article class="sb-card ${sc.locked ? 'locked' : ''} ${sc.level !== 'ok' ? 'weak' : ''}"><div class="sb-thumb">${thumb}<span class="sb-num">${sc.number}</span></div>
      <div class="sb-body"><div class="spread"><span class="chip ${cls}">${label}${sc.score != null ? ` · ${sc.score}` : ''}</span><button class="icon-btn" data-sb-lock="${sc.id}" data-locked="${sc.locked ? 1 : 0}" title="${sc.locked ? 'Destravar' : 'Travar: a IA não mexe mais nesta cena'}">${sc.locked ? '🔒' : '🔓'}</button></div>
      <p class="sb-text">${esc((sc.text || '').slice(0, 130))}</p>
      ${chosen ? `<small class="sb-why">${esc(chosen.provider || '')}${chosen.from_library ? ' · da biblioteca' : ''} · ${esc(sc.reason || 'sem avaliação da IA')}</small>${lic ? `<span class="chip ${lic[0]}" style="margin-top:4px">${lic[1]}</span>` : ''}` : `<small class="sb-why">${esc(sc.plan || 'Nada aprovado para esta cena.')}</small>`}
      ${alts ? `<div class="sb-alts">${alts}</div>` : ''}</div></article>`;
  }).join('');
  host.innerHTML = `<div class="card-title"><div><h3>${ic('film')} Storyboard</h3><p>Uma miniatura por cena, com a nota da IA e o motivo. Clique numa alternativa para trocar, trave as cenas aprovadas e refaça só as fracas.</p></div><button class="btn ghost small" id="sbClose">Fechar</button></div>
    <div class="row" style="gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:12px"><label class="row" style="gap:8px;align-items:center"><small>Nota mínima</small><input type="number" id="sbThreshold" min="30" max="95" step="5" value="${b.threshold}" style="width:70px"></label>
      <button class="btn primary small" id="sbRedo" ${busy || !b.weak ? 'disabled' : ''}>${ic('refresh')} Refazer só as ${b.weak} fracas</button>
      <span class="hint">${busy ? 'Espere o robô terminar a etapa atual para trocar mídia.' : 'Cenas travadas (🔒) nunca são refeitas.'}</span></div>
    <div class="sb-grid">${cards}</div>`;
}
document.addEventListener('click', async e => {
  const id = S.projectId;
  if (e.target.closest('#storyboardBtn')) { if (SB.open && !$('#storyboardPanel').hidden) { $('#storyboardPanel').hidden = true; SB.open = false; return; } SB.open = true; return loadStoryboard(); }
  if (e.target.closest('#sbClose')) { $('#storyboardPanel').hidden = true; SB.open = false; return; }
  const lock = e.target.closest('[data-sb-lock]');
  if (lock) { try { await jpost(`/api/projects/${id}/scenes/${lock.dataset.sbLock}/lock`, { locked: lock.dataset.locked !== '1' }); loadStoryboard(); } catch (err) { toast(err.message); } return; }
  const pick = e.target.closest('[data-sb-pick]');
  if (pick) { try { await jpost(`/api/projects/${id}/scenes/${pick.dataset.sbPick}`, { selected: Number(pick.dataset.i) }, 'PATCH'); await loadStoryboard(); if (typeof refetch === 'function') refetch(); } catch (err) { toast(err.message); } return; }
  if (e.target.closest('#sbRedo')) {
    try { const r = await jpost(`/api/projects/${id}/redo-weak`, { threshold: Number($('#sbThreshold').value) || null }); toast(`Refazendo ${r.count} cenas fracas…`); $('#storyboardPanel').hidden = true; SB.open = false; if (typeof refetch === 'function') refetch(); } catch (err) { toast(err.message); }
  }
});
document.addEventListener('change', e => { if (e.target.id === 'sbThreshold') { SB.threshold = Number(e.target.value) || null; loadStoryboard(); } });

/* ---------- biblioteca do canal */
async function loadLibrary() {
  const grid = $('#libGrid'); if (!grid) return;
  const q = encodeURIComponent($('#libQuery').value || ''), t = encodeURIComponent($('#libType').value || '');
  let r;
  try { r = await api(`/api/channel-library?q=${q}&type=${t}`); } catch (err) { grid.innerHTML = `<div class="note">${esc(err.message)}</div>`; return; }
  $('#libInfo').textContent = `${r.total} itens · ${(r.bytes / 1048576).toFixed(0)} MB`;
  grid.innerHTML = r.items.map(i => `<article class="lib-card"><img src="/api/channel-library/${i.id}/thumb" alt="" loading="lazy"><div class="lib-body">
      <b>${esc(i.title || i.provider || 'Sem título')}</b><small>${esc(i.provider || '')} · ${i.media_type === 'video' ? 'vídeo' : 'imagem'} · usada em ${i.uses || 0} vídeo(s)</small><small>${esc(i.license || 'licença não informada')}</small>
      <div class="lib-kw">${(i.keywords || []).slice(0, 8).map(k => `<span class="chip">${esc(k)}</span>`).join('')}</div>
      <div class="row" style="gap:6px;margin-top:6px"><button class="btn ghost small" data-lib-kw="${i.id}" data-kw="${esc((i.keywords || []).join(', '))}">Editar palavras</button><a class="btn ghost small" href="/api/channel-library/${i.id}/file" target="_blank" rel="noopener">Abrir</a><button class="icon-btn" data-lib-del="${i.id}" title="Apagar da biblioteca">${ic('trash')}</button></div></div></article>`).join('')
    || '<div class="empty" style="grid-column:1/-1"><b>A biblioteca ainda está vazia</b>Ela se enche sozinha quando você monta um vídeo.</div>';
}
document.addEventListener('click', async e => {
  if (e.target.closest('#libRefresh')) return loadLibrary();
  const del = e.target.closest('[data-lib-del]');
  if (del) { if (!confirm('Apagar esta mídia da biblioteca do canal? Os vídeos já montados não são afetados.')) return; try { await api(`/api/channel-library/${del.dataset.libDel}`, { method: 'DELETE' }); loadLibrary(); } catch (err) { toast(err.message); } return; }
  const kw = e.target.closest('[data-lib-kw]');
  if (kw) { const v = prompt('Palavras-chave (separadas por vírgula):', kw.dataset.kw); if (v === null) return; try { await jpost(`/api/channel-library/${kw.dataset.libKw}`, { keywords: v.split(',').map(x => x.trim()).filter(Boolean) }, 'PATCH'); loadLibrary(); } catch (err) { toast(err.message); } }
});
let __libTimer = null;
document.addEventListener('input', e => { if (e.target.id === 'libQuery') { clearTimeout(__libTimer); __libTimer = setTimeout(loadLibrary, 350); } });
document.addEventListener('change', e => { if (e.target.id === 'libType') loadLibrary(); });

/* ---------- fila de projetos */
const QSTATUS = { pending: ['', 'esperando'], running: ['free', 'rodando'], done: ['ok', 'concluído'], error: ['warn', 'falhou'], cancelled: ['', 'cancelado'] };
const __renderProjectsOriginal = renderProjects;
renderProjects = function () { __renderProjectsOriginal(); renderQueuePick(); };
function renderQueuePick() {
  const host = $('#queuePick'); if (!host) return;
  const marked = new Set($$('[data-qp]:checked').map(x => x.dataset.qp));
  const list = (S.projects || []).filter(p => !isWorking(p.status));
  host.innerHTML = list.length ? list.map(p => `<label class="queue-item"><input type="checkbox" data-qp="${p.id}" ${marked.has(p.id) ? 'checked' : ''}> <span>${esc(p.title)}</span> <small>${STATUS[p.status] || ''}</small></label>`).join('') : '<small>Nenhum projeto disponível para a fila.</small>';
}
async function loadQueue() {
  const host = $('#queueList'); if (!host) return;
  let q;
  try { q = await api('/api/auto-queue'); } catch { return; }
  const c = q.counts || {};
  const pill = $('#queuePill');
  pill.className = c.running || c.pending ? 'pill free' : 'pill off';
  pill.textContent = c.running || c.pending ? `${c.running || 0} rodando · ${c.pending || 0} na espera` : 'fila vazia';
  $('#queuePauseBtn').textContent = q.paused ? 'Retomar fila' : 'Pausar fila';
  $('#queuePauseBtn').dataset.paused = q.paused ? '1' : '0';
  host.innerHTML = (q.items || []).slice(0, 12).map(i => {
    const [cls, label] = QSTATUS[i.status] || ['', i.status];
    return `<div class="queue-row"><span class="chip ${cls}">${label}</span><b>${esc(i.title || i.pid.slice(0, 8))}</b>${i.render ? '<small>+ montagem</small>' : ''}${i.error ? `<small class="warn-text">${esc(i.error)}</small>` : ''}${i.status === 'pending' ? `<button class="text-btn" data-q-cancel="${i.pid}">cancelar</button>` : ''}</div>`;
  }).join('');
}
document.addEventListener('click', async e => {
  if (e.target.closest('#queueAddBtn')) {
    const ids = $$('[data-qp]:checked').map(x => x.dataset.qp);
    if (!ids.length) return toast('Marque pelo menos um projeto.');
    try { await jpost('/api/auto-queue', { project_ids: ids, render: $('#queueRender').checked }); toast(`${ids.length} projeto(s) na fila.`); $$('[data-qp]').forEach(x => { x.checked = false; }); loadQueue(); } catch (err) { toast(err.message); }
  }
  if (e.target.closest('#queuePauseBtn')) { const paused = e.target.closest('#queuePauseBtn').dataset.paused === '1'; try { await jpost('/api/auto-queue/pause', { locked: !paused }); loadQueue(); } catch (err) { toast(err.message); } }
  if (e.target.closest('#queueClearBtn')) { try { await jpost('/api/auto-queue/clear'); loadQueue(); } catch (err) { toast(err.message); } }
  const cancel = e.target.closest('[data-q-cancel]');
  if (cancel) { try { await jpost('/api/auto-queue/cancel', { project_id: cancel.dataset.qCancel }); loadQueue(); } catch (err) { toast(err.message); } }
});
document.addEventListener('change', e => { if (e.target.id === 'queueRender') e.target.closest('.switch')?.classList.toggle('on', e.target.checked); });

/* ---------- useapi.net */
async function loadUseapi() {
  const sel = (id, list, cur) => { const el = $(id); if (el) el.innerHTML = list.map(m => `<option value="${m}" ${m === cur ? 'selected' : ''}>${m}</option>`).join(''); };
  let c;
  try { c = await api('/api/useapi/config'); } catch { return; }
  const on = $('#useapiEnabled'); if (on) { on.checked = !!c.ativo; on.closest('.switch')?.classList.toggle('on', !!c.ativo); }
  $('#useapiEmail').value = c.email || '';
  sel('#useapiImageModel', c.image_models, c.image_model); sel('#useapiVideoModel', c.video_models, c.video_model);
  const pill = $('#useapiPill');
  pill.className = c.ativo && c.has_token ? 'pill ok' : 'pill off';
  pill.textContent = !c.ativo ? '○ Desativado' : c.has_token ? '● Ativado' : '◐ Falta o token';
  $('#useapiMsg').textContent = c.ultimo_status || 'Não testado ainda';
}
async function testUseapi() {
  const btn = $('#useapiTestBtn'), detail = $('#useapiDetail'), pill = $('#useapiPill'), msg = $('#useapiMsg');
  btn.disabled = true; btn.innerHTML = '<span class="spin"></span> Testando…'; detail.style.display = 'none';
  try {
    await jpost('/api/useapi/config', { ativo: $('#useapiEnabled').checked, email: $('#useapiEmail').value.trim(), image_model: $('#useapiImageModel').value, video_model: $('#useapiVideoModel').value });
    const st = await api('/api/useapi/status');
    const ready = (st.etapas || []).length > 0 && st.etapas.every(s => s.ok);
    detail.style.display = 'block';
    detail.innerHTML = (st.etapas || []).map(s => `<div class="flow-step ${s.ok ? 'ok' : 'bad'}"><b>${s.ok ? '✓' : '✗'} ${esc(s.titulo)}</b>${s.ajuda ? `<p>${esc(s.ajuda)}</p>` : ''}</div>`).join('') + (st.contas && st.contas.length ? `<p>Contas: <b>${esc(st.contas.join(', '))}</b></p>` : '');
    pill.className = ready ? 'pill ok' : 'pill off'; pill.textContent = ready ? '● Pronto' : '◐ Incompleto';
    msg.textContent = ready ? 'Tudo certo para gerar.' : 'Siga o que está marcado com ✗.';
    toast(ready ? 'useapi.net pronto!' : 'Conexão incompleta: veja os passos.');
  } catch (err) { pill.className = 'pill off'; pill.textContent = '○ Erro'; msg.textContent = err.message; toast(err.message); }
  finally { btn.disabled = false; btn.innerHTML = `${ic('link')} Salvar e testar`; }
}
document.addEventListener('click', e => { if (e.target.closest('#useapiTestBtn')) testUseapi(); });
document.addEventListener('change', e => { if (e.target.id === 'useapiEnabled') e.target.closest('.switch')?.classList.toggle('on', e.target.checked); });
