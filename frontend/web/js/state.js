// Shared mutable page state. Classic scripts share top-level `let`s, so every file reads/writes these directly.

let allJobs = [];      // jobs the server's my_jobs() returns for THIS user's keywords
let userKeywords = { role: [], field: [], exclude: [], location: [] };
let lastViewedAt = null;
let userExperience = null;   // this user's years of experience (null = don't filter by years)
let setupDone = false;
let sites = [];

let isAdmin = false;   // cosmetic gate: site-health report + new-company marker are owner-only
