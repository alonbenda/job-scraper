// Wiring: per-user reset, admin gating, refresh loop, button handlers and boot.

function resetUserData() {
  setupDone = false;
  allJobs = []; lastViewedAt = null;
  userKeywords = { role: [], field: [], exclude: [], location: [] };
  userExperience = null;
  isAdmin = false; sites = [];
  applyRole();
  document.getElementById('kwCard').open = false;
}

function applyRole() {
  document.querySelectorAll('.admin-only').forEach(el => el.style.display = isAdmin ? '' : 'none');
}

async function refreshAll() {
  isAdmin = currentUserEmail() === ADMIN_EMAIL;
  applyRole();
  await ensureUserSetup();
  await Promise.all([loadJobs(), isAdmin ? loadSites() : Promise.resolve()]);
  document.getElementById('lastRefreshed').textContent = 'Last refreshed: ' + new Date().toLocaleTimeString();
  try {
    await markViewed();
  } catch {
    // supaFetch already switched to the login screen if the session expired
  }
}

let autoRefreshTimer = null;
function scheduleAutoRefresh() {
  if (autoRefreshTimer) clearInterval(autoRefreshTimer);
  if (document.getElementById('autoRefresh').checked) {
    autoRefreshTimer = setInterval(refreshAll, 60000);
  }
}

document.getElementById('refreshBtn').onclick = refreshAll;
document.getElementById('autoRefresh').onchange = scheduleAutoRefresh;
document.getElementById('searchBox').oninput = renderJobs;
document.getElementById('categoryFilter').onchange = renderJobs;
document.getElementById('timeFilter').onchange = renderJobs;
document.getElementById('sortBy').onchange = renderJobs;

document.getElementById('logoutBtn').onclick = () => {
  clearTokens();
  resetUserData();
  showLogin();
};

document.getElementById('loginForm').onsubmit = async (e) => {
  e.preventDefault();
  resetUserData();
  const email = document.getElementById('loginEmail').value.trim();
  const password = document.getElementById('loginPassword').value;
  document.getElementById('loginError').textContent = '';
  try {
    await login(email, password);
    showDashboard();
    await refreshAll();
    scheduleAutoRefresh();
  } catch (err) {
    document.getElementById('loginError').textContent = err.message || 'Login failed';
  }
};

document.getElementById('signupBtn').onclick = async () => {
  const email = document.getElementById('loginEmail').value.trim();
  const password = document.getElementById('loginPassword').value;
  const err = document.getElementById('loginError'), info = document.getElementById('loginInfo');
  err.textContent = ''; info.textContent = '';
  if (!email || password.length < 6) { err.textContent = 'Enter an email and a password of at least 6 characters.'; return; }
  try {
    resetUserData();
    if (await signUp(email, password) === 'signed-in') {
      showDashboard();
      await refreshAll();
      scheduleAutoRefresh();
    } else {
      info.textContent = 'Account created — check your email for the confirmation link, then log in.';
    }
  } catch (e) {
    err.textContent = e.message || 'Could not create the account';
  }
};

// -- boot --

(async function init() {
  const { access } = getTokens();
  if (!access) {
    showLogin();
    return;
  }
  try {
    showDashboard();
    await refreshAll();
    scheduleAutoRefresh();
  } catch {
    // supaFetch already switched to the login screen on auth failure
  }
})();
