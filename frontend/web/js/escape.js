// HTML-escaping helpers. Everything scraped from third-party sites (titles, companies, links)
// is untrusted and must go through these before being placed into innerHTML.

// Escape for HTML text AND quoted attribute values.
function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// Only allow http(s) links; blocks javascript:, data:, etc. Returns an escaped, attribute-safe URL or ''.
function safeUrl(u) {
  try {
    const p = new URL(String(u));
    return (p.protocol === 'http:' || p.protocol === 'https:') ? esc(p.href) : '';
  } catch {
    return '';
  }
}
