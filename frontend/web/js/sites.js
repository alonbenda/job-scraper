// Admin-only site-health report: stats row, sharp-drops list, and loading the sites table.

function renderDrops() {
  const drops = sites
    .filter(s => s.source !== 'discovered' && s.last_status === 'ok' && s.drop_since)
    .sort((a, b) => new Date(b.drop_since) - new Date(a.drop_since));
  const el = document.getElementById('dropList');
  el.innerHTML = drops.length
    ? drops.map(s => {
        const pct = s.drop_baseline ? Math.round((1 - s.job_count / s.drop_baseline) * 100) : null;
        return `<div class="drop-row">
          <span class="name">${esc(s.name)}</span>
          <span class="nums">${esc(s.job_count)} jobs · typically ~${esc(s.drop_baseline)}${pct !== null ? ` (−${pct}%)` : ''}</span>
          <span class="since">since ${new Date(s.drop_since).toLocaleDateString()}</span>
          ${safeUrl(s.url) ? `<a href="${safeUrl(s.url)}" target="_blank" rel="noopener noreferrer">Open site →</a>` : ''}
        </div>`;
      }).join('')
    : '<em style="font-size:12px;color:var(--muted);">No sites with a sharp drop 🎉</em>';
}

function renderStats() {
  const counts = { ok: 0, error: 0, empty: 0, discovered: 0 };
  sites.forEach(s => {
    if (s.source === 'discovered') counts.discovered++;
    else if (s.last_status === 'error') counts.error++;
    else if (s.last_status === 'empty') counts.empty++;
    else if (s.last_status === 'ok') counts.ok++;
  });
  const statsRow = document.getElementById('statsRow');
  statsRow.innerHTML = `
    <div class="stat ok" data-k="ok"><div class="n">${counts.ok}</div><div class="l">OK</div></div>
    <div class="stat error" data-k="error"><div class="n">${counts.error}</div><div class="l">Errors</div></div>
    <div class="stat empty" data-k="empty"><div class="n">${counts.empty}</div><div class="l">Empty (0 jobs)</div></div>
    <div class="stat discovered" data-k="discovered"><div class="n">${counts.discovered}</div><div class="l">Discovered (search)</div></div>
  `;
  statsRow.querySelectorAll('.stat').forEach(el => el.onclick = () => toggleSiteList(el.dataset.k));
  renderDrops();
}

function toggleSiteList(kind) {
  const listEl = document.getElementById('siteList');
  const isOpenSame = listEl.classList.contains('open') && listEl.dataset.kind === kind;
  if (isOpenSame) { listEl.classList.remove('open'); return; }

  let filtered;
  if (kind === 'discovered') filtered = sites.filter(s => s.source === 'discovered');
  else filtered = sites.filter(s => s.source !== 'discovered' && s.last_status === kind);

  listEl.dataset.kind = kind;
  listEl.innerHTML = filtered.length
    ? filtered.map(s => `<span class="${s.source === 'discovered' ? 'discovered-tag' : ''}">${esc(s.name)}</span>`).join('')
    : '<em>None</em>';
  listEl.classList.add('open');
}

async function loadSites() {
  const base = 'name,url,source,last_scraped,last_status,job_count';
  // Try with the drop-tracking columns; fall back if the DB migration isn't applied yet.
  let resp = await supaFetch(`/rest/v1/sites?select=${base},drop_baseline,drop_since&order=name.asc&limit=1000`);
  if (!resp.ok) resp = await supaFetch(`/rest/v1/sites?select=${base}&order=name.asc&limit=1000`);
  sites = await resp.json();
  renderStats();
}
