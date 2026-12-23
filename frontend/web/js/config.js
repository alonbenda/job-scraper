// Static configuration: Supabase project, admin account, timings.

// ---------------------------------------------------------------------------
// Supabase config — SUPABASE_URL matches the project db.py already uses.
// SUPABASE_ANON_KEY is the public/anon key (Project Settings → API), safe to
// ship in client code by design — never put the secret/service key here.
// ---------------------------------------------------------------------------
const SUPABASE_URL = "https://bopkycnbkgqhycevjutn.supabase.co";
const SUPABASE_ANON_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6ImJvcGt5Y25ia2dxaHljZXZqdXRuIiwicm9sZSI6ImFub24iLCJpYXQiOjE3NzU2NTg2NzUsImV4cCI6MjA5MTIzNDY3NX0.i571cyS3XqQ5W7M7nZ6AA7Xpemt4AExwIaV9g0ccHAo";

const NEW_BADGE_GRACE_MS = 2 * 60 * 1000; // jobs stay NEW for ~2 min after being found (see markViewed)

const ADMIN_EMAIL = 'bendaalon@gmail.com';
