// "Filter keywords" panel: groups, experience years, add/remove keywords, suggestion dropdown.

const KW_GROUPS = [
  ['role', 'Role keywords', 'Title must match at least one (student, intern, junior…)'],
  ['field', 'Field keywords', 'Title must match at least one (software, engineer…)'],
  ['exclude', 'Exclude keywords', 'Reject the job if the title matches any of these'],
  ['location', 'Locations', 'Job location must contain one of these'],
];

function escAttr(s) {
  return String(s).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;');
}

async function fetchOwnKeywords() {
  const uid = currentUserId();
  const resp = await supaFetch(`/rest/v1/keywords?select=kind,keyword&user_id=eq.${uid}&order=id.asc&limit=1000`);
  if (!resp.ok) throw new Error(resp.status);
  const kws = { role: [], field: [], exclude: [], location: [] };
  for (const r of await resp.json()) if (kws[r.kind]) kws[r.kind].push(r.keyword);
  userKeywords = kws;
}

async function ensureUserSetup() {
  if (setupDone) return;
  await fetchOwnKeywords();
  setupDone = true;
}

async function loadKeywords() {
  const body = document.getElementById('kwBody');
  try {
    await fetchOwnKeywords();
    const kws = userKeywords;
    const yearsGroup = `
      <div class="kw-group">
        <h3>My years of experience</h3>
        <div class="hint">Show jobs whose required range includes this number — e.g. 3 matches "2-4 years" and "1+ years", but not "0-2 years" or "5+ years". Empty = don't filter by years. Jobs that don't state years are always shown.</div>
        <form class="kw-add" id="yearsForm">
          <input type="number" id="experienceYears" min="0" max="30" placeholder="Any" value="${userExperience ?? ''}">
          <button type="submit">Save</button>
        </form>
      </div>`;
    body.innerHTML = yearsGroup + KW_GROUPS.map(([kind, title, hint]) => `
      <div class="kw-group">
        <h3>${title} (${kws[kind].length})</h3>
        <div class="hint">${hint}</div>
        <div>${kws[kind].map(k =>
          `<span class="kw-chip">${escAttr(k)}<button title="Remove" data-kind="${kind}" data-kw="${escAttr(k)}">✕</button></span>`
        ).join('')}</div>
        <form class="kw-add" data-kind="${kind}">
          <input type="text" placeholder="Search or add…" required autocomplete="off">
          <button type="submit">Add</button>
          <div class="kw-sugg" style="display:none;"></div>
        </form>
      </div>`).join('');
  } catch (e) {
    body.textContent = 'Could not load keywords — has backend/schema.sql been run in Supabase?';
  }
}

async function addKeyword(kind, keyword) {
  return supaFetch('/rest/v1/keywords?on_conflict=user_id,kind,keyword', {
    method: 'POST',
    headers: { 'Prefer': 'resolution=ignore-duplicates' },
    body: JSON.stringify({ kind, keyword: keyword.trim().toLowerCase() }),
  });
}

async function deleteKeyword(kind, keyword) {
  return supaFetch(`/rest/v1/keywords?user_id=eq.${currentUserId()}&kind=eq.${encodeURIComponent(kind)}&keyword=eq.${encodeURIComponent(keyword.trim().toLowerCase())}`, {
    method: 'DELETE',
  });
}

async function kwAction(fn) {
  try {
    const resp = await fn();
    if (!resp.ok) alert('Saving the keyword failed.');
  } catch { /* session expired — supaFetch showed the login screen */ }
  await loadKeywords();
  await loadJobs();   // the server re-filters the list with the new keywords
}

document.getElementById('kwBody').addEventListener('click', e => {
  const sg = e.target.closest('.kw-sugg-item');
  if (sg) {
    kwAction(() => addKeyword(sg.dataset.kind, sg.dataset.word));
    return;
  }
  const b = e.target.closest('button[data-kw]');
  if (b) kwAction(() => deleteKeyword(b.dataset.kind, b.dataset.kw));
});
document.getElementById('kwBody').addEventListener('input', e => {
  const form = e.target.closest('form.kw-add[data-kind]');
  if (!form || e.target.type !== 'text') return;
  const kind = form.dataset.kind, box = form.querySelector('.kw-sugg');
  const list = kwSuggestions(kind, e.target.value, userKeywords[kind]);
  box.innerHTML = list.map(w =>
    `<div class="kw-sugg-item" data-kind="${kind}" data-word="${escAttr(w)}">${escAttr(w)}${KW_HINTS[w] ? `<span class="kw-sugg-hint">${escAttr(KW_HINTS[w])}</span>` : ''}</div>`
  ).join('');
  box.style.display = list.length ? 'block' : 'none';
});
document.addEventListener('click', e => {
  if (!e.target.closest('.kw-add')) document.querySelectorAll('.kw-sugg').forEach(b => b.style.display = 'none');
});
async function saveExperience(value) {
  const resp = await supaFetch('/rest/v1/user_state?on_conflict=user_id', {
    method: 'POST',
    headers: { 'Prefer': 'resolution=merge-duplicates' },
    body: JSON.stringify({ experience_years: value }),
  });
  if (!resp.ok) { alert('Saving your experience failed — has backend/schema.sql been run in Supabase?'); return; }
  userExperience = value;
  await loadJobs();   // the server re-filters with the new number
}

document.getElementById('kwBody').addEventListener('submit', e => {
  e.preventDefault();
  const f = e.target, input = f.querySelector('input');
  if (f.id === 'yearsForm') {
    const raw = input.value.trim();
    saveExperience(raw === '' ? null : Math.max(0, Math.min(30, parseInt(raw, 10) || 0)));
    return;
  }
  if (input.value.trim()) kwAction(() => addKeyword(f.dataset.kind, input.value));
});
document.getElementById('kwCard').addEventListener('toggle', e => {
  if (e.target.open) loadKeywords();
});
