// Login / signup / session tokens, the authenticated Supabase fetch wrapper, login-vs-dashboard screens.

// -- auth --

function getTokens() {
  return {
    access: localStorage.getItem('sb_access_token'),
    refresh: localStorage.getItem('sb_refresh_token'),
  };
}
function setTokens(access, refresh) {
  localStorage.setItem('sb_access_token', access);
  localStorage.setItem('sb_refresh_token', refresh);
}
function clearTokens() {
  localStorage.removeItem('sb_access_token');
  localStorage.removeItem('sb_refresh_token');
}

function showLogin(message) {
  document.getElementById('dashboard').style.display = 'none';
  document.getElementById('loginScreen').style.display = 'block';
  document.getElementById('loginError').textContent = message || '';
  document.getElementById('loginInfo').textContent = '';
  if (autoRefreshTimer) clearInterval(autoRefreshTimer);
}

function showDashboard() {
  document.getElementById('loginScreen').style.display = 'none';
  document.getElementById('dashboard').style.display = 'block';
}

async function login(email, password) {
  const resp = await fetch(`${SUPABASE_URL}/auth/v1/token?grant_type=password`, {
    method: 'POST',
    headers: { 'apikey': SUPABASE_ANON_KEY, 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  if (!resp.ok) throw new Error('Invalid email or password');
  const data = await resp.json();
  setTokens(data.access_token, data.refresh_token);
}

async function signUp(email, password) {
  const resp = await fetch(`${SUPABASE_URL}/auth/v1/signup`, {
    method: 'POST',
    headers: { 'apikey': SUPABASE_ANON_KEY, 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.msg || data.error_description || data.message || 'Could not create the account');
  if (data.access_token) {          // email confirmation is off: signed in right away
    setTokens(data.access_token, data.refresh_token);
    return 'signed-in';
  }
  return 'confirm';                 // email confirmation is on: wait for the link
}

function currentUserId() {
  try {
    const payload = getTokens().access.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    return JSON.parse(atob(payload)).sub;
  } catch { return null; }
}

function currentUserEmail() {
  try {
    const payload = getTokens().access.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    return JSON.parse(atob(payload)).email || '';
  } catch { return ''; }
}

async function refreshSession() {
  const { refresh } = getTokens();
  if (!refresh) return false;
  try {
    const resp = await fetch(`${SUPABASE_URL}/auth/v1/token?grant_type=refresh_token`, {
      method: 'POST',
      headers: { 'apikey': SUPABASE_ANON_KEY, 'Content-Type': 'application/json' },
      body: JSON.stringify({ refresh_token: refresh }),
    });
    if (!resp.ok) return false;
    const data = await resp.json();
    setTokens(data.access_token, data.refresh_token);
    return true;
  } catch {
    return false;
  }
}

async function supaFetch(path, options = {}) {
  const doFetch = (token) => fetch(`${SUPABASE_URL}${path}`, {
    ...options,
    headers: {
      'apikey': SUPABASE_ANON_KEY,
      'Authorization': `Bearer ${token}`,
      'Content-Type': 'application/json',
      ...(options.headers || {}),
    },
  });

  let resp = await doFetch(getTokens().access);
  if (resp.status === 401) {
    const refreshed = await refreshSession();
    if (!refreshed) {
      clearTokens();
      showLogin('Session expired — please log in again.');
      throw new Error('Session expired');
    }
    resp = await doFetch(getTokens().access);
  }
  return resp;
}
