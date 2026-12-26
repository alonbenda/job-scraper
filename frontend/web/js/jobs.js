// Job list: loading from my_jobs(), rendering the table, dismiss/clicked state, "NEW" tracking.

// -- rendering (same logic as the local dashboard) --

// The server (my_jobs) returns each job's level: student | junior | mid | senior | unknown
const LEVEL_LABELS = { student: '🎓 Student', junior: '🚀 Junior', mid: '🔷 Mid', senior: '🏔 Senior', unknown: '❓ Not sure' };

function categorize(job) {
  return LEVEL_LABELS[job.level] ? job.level : 'unknown';
}

function isNew(job) {
  if (!lastViewedAt) return false;
  return new Date(job.first_seen) > new Date(lastViewedAt);
}

function renderJobs() {
  const search = document.getElementById('searchBox').value.trim().toLowerCase();
  const category = document.getElementById('categoryFilter').value;
  const sortBy = document.getElementById('sortBy').value;
  const timeRange = document.getElementById('timeFilter').value;
  const cutoff = timeRange === 'all' ? null : Date.now() - Number(timeRange) * 24 * 60 * 60 * 1000;

  let jobs = allJobs.filter(j => {
    if (search && !(`${j.title} ${j.company}`.toLowerCase().includes(search))) return false;
    if (category !== 'all' && categorize(j) !== category) return false;
    if (cutoff !== null && new Date(j.first_seen).getTime() < cutoff) return false;
    return true;
  });

  jobs = jobs.slice().sort((a, b) => {
    if (sortBy === 'company') return (a.company || '').localeCompare(b.company || '');
    return new Date(b.first_seen) - new Date(a.first_seen);
  });

  const body = document.getElementById('jobsBody');
  document.getElementById('emptyMsg').style.display = jobs.length ? 'none' : 'block';
  body.innerHTML = jobs.map(j => {
    const cat = categorize(j);
    const catLabel = LEVEL_LABELS[cat];
    const years = j.min_years == null ? '' :
      `<span class="yrs" title="Years of experience in the description">${j.max_years != null && j.max_years !== j.min_years ? `${j.min_years}-${j.max_years}` : `${j.min_years}+`} yrs</span>`;
    const roles = (j.matched_roles || []).map(k => `<span class="kw">${esc(k)}</span>`).join('');
    const fields = (j.matched_fields || []).map(k => `<span class="kw field">${esc(k)}</span>`).join('');
    const visited = !!j.clicked_at;
    const href = safeUrl(j.link);
    const link = href
      ? `<a class="apply ${visited ? 'visited' : ''}" href="${href}" target="_blank" rel="noopener noreferrer" data-job-id="${esc(j.id)}">${visited ? '✓ Visited' : 'Apply →'}</a>`
      : 'N/A';
    const showNewCo = isAdmin && j.new_company;
    const rowClasses = [isNew(j) ? 'new-row' : '', showNewCo ? 'new-company-row' : ''].filter(Boolean).join(' ');
    const rowTitle = showNewCo ?'title="New company — not one of the directly-scraped sites"' : '';
    return `
      <tr class="${rowClasses}" ${rowTitle}>
        <td data-label="Title">${isNew(j) ? '<span class="new-badge">NEW</span>' : ''}${esc(j.title)}</td>
        <td data-label="Company"><span class="cat-badge ${cat}">${catLabel}</span>${showNewCo ? '🆕 ' : ''}${esc(j.company)}</td>
        <td data-label="Posted">${esc(j.posted_date) || '—'}</td>
        <td data-label="Keywords">${years}${roles}${fields}</td>
        <td data-label="Link">${link}<button class="dismiss" data-job-id="${esc(j.id)}" title="Remove this job from the dashboard">✕</button></td>
      </tr>`;
  }).join('');
  body.querySelectorAll('a.apply[data-job-id]').forEach(el => {
    el.onclick = () => markClicked(el.dataset.jobId);
  });
  body.querySelectorAll('button.dismiss').forEach(el => {
    el.onclick = () => dismissJob(el.dataset.jobId);
  });
}

// Soft delete (dismissed=true), not a DELETE: the scraper must still see the job
// as "already seen", otherwise it would re-add it as new on the next run.
// Per-user state in user_jobs (upsert on (user_id, job_id)); the shared jobs table is never modified.
async function saveUserJob(jobId, fields) {
  const resp = await supaFetch('/rest/v1/user_jobs?on_conflict=user_id,job_id', {
    method: 'POST',
    headers: { 'Prefer': 'resolution=merge-duplicates' },
    body: JSON.stringify({ job_id: jobId, ...fields }),
  });
  if (!resp.ok) throw new Error('save failed');
}

async function dismissJob(jobId) {
  try {
    await saveUserJob(jobId, { dismissed: true });
    allJobs = allJobs.filter(j => j.id !== jobId);
    renderJobs();
  } catch {
    alert('Could not remove the job — has backend/schema.sql been run in Supabase?');
  }
}

async function markClicked(jobId) {
  const job = allJobs.find(j => j.id === jobId);
  if (job && !job.clicked_at) {
    job.clicked_at = new Date().toISOString();
    renderJobs();
  }
  try {
    await saveUserJob(jobId, { clicked_at: new Date().toISOString() });
  } catch {
    // best-effort — the link already opened via target="_blank" regardless
  }
}

// -- data loading (direct Supabase REST, same shape db.py's functions return) --

async function loadJobs() {
  // Filtering happens in Postgres (my_jobs(), see backend/schema.sql) using this user's keywords
  const resp = await supaFetch('/rest/v1/rpc/my_jobs', { method: 'POST', body: JSON.stringify({ p_limit: 3000 }) });
  if (!resp.ok) throw new Error('my_jobs failed: ' + resp.status);
  allJobs = await resp.json();
  const stResp = await supaFetch('/rest/v1/user_state?select=last_viewed_at,experience_years');
  const st = stResp.ok ? await stResp.json() : [];
  lastViewedAt = st[0]?.last_viewed_at || null;
  userExperience = st[0]?.experience_years ?? null;
  renderJobs();
}

async function markViewed() {
  // Anchored to absolute time (now minus the grace window), not to when any
  // one tab/session started — a job stays NEW for ~2 min after being found,
  // consistently across however many tabs/devices you have open. Anchoring
  // to "session start" instead would let one tab's refresh reset the clock
  // for every other tab/device sharing this same row.
  //
  // Upsert into this user's own user_state row (created on first login).
  const cutoff = new Date(Date.now() - NEW_BADGE_GRACE_MS).toISOString();
  const resp = await supaFetch('/rest/v1/user_state?on_conflict=user_id', {
    method: 'POST',
    headers: { 'Prefer': 'resolution=merge-duplicates' },
    body: JSON.stringify({ last_viewed_at: cutoff }),
  });
  if (!resp.ok) {
    console.warn('mark-viewed failed:', resp.status, await resp.text());
  }
}
