// Ready-made keyword library + search-as-you-type suggestions (pure data/logic, no DOM).

// Library of ready-made keywords per group. Typing in an "Add…" box searches it; anything not in it can still be added by hand.
const KW_LIBRARY = {
  role: [
    'student', 'students', 'intern', 'internship', 'junior', 'entry level', 'entry-level', 'early career', 'new grad',
    'graduate', 'graduates', 'trainee', 'apprentice', 'associate', 'working student', 'student position', 'mid-level', 'mid level',
    'סטודנט', 'סטודנטית', 'משרת סטודנט', 'מתמחה', 'התמחות', "ג'וניור", 'זוטר', 'בוגר', 'בוגרים', 'ללא ניסיון',
  ],
  field: [
    // development
    'software', 'sw', 'developer', 'development', 'engineer', 'engineering', 'programmer', 'backend', 'back-end', 'frontend', 'front-end',
    'full stack', 'full-stack', 'fullstack', 'web', 'mobile', 'ios', 'android', 'application', 'api', 'platform', 'r&d', 'embedded', 'firmware', 'game',
    // languages & tech
    'python', 'java', 'c++', 'c#', 'rust', 'golang', 'javascript', 'typescript', 'react', 'node', 'flutter', 'linux', 'kubernetes', 'sap',
    // data & AI
    'data', 'data science', 'data scientist', 'data analyst', 'data engineer', 'analytics', 'bi', 'ai', 'ml', 'machine learning', 'deep learning',
    'llm', 'nlp', 'computer vision', 'vision', 'algorithm', 'algorithms', 'research', 'researcher', 'scientist',
    // infrastructure & security
    'devops', 'sre', 'cloud', 'aws', 'infrastructure', 'network', 'networking', 'storage', 'security', 'cyber', 'offensive', 'red team', 'threat', 'it', 'systems',
    // testing
    'qa', 'automation', 'test', 'testing', 'validation', 'verification', 'quality',
    // hardware & chips
    'hardware', 'hw', 'chip', 'asic', 'fpga', 'vlsi', 'rtl', 'dft', 'physical design', 'design verification', 'silicon', 'soc', 'cpu', 'gpu',
    'analog', 'digital', 'rf', 'electronics', 'electrical', 'board design', 'signal processing', 'radar', 'modem', '5g',
    // other
    'mechanical', 'optics', 'integration', 'solutions', 'support engineer', 'technical',
    // Hebrew
    'תוכנה', 'מפתח', 'מפתחת', 'פיתוח', 'מהנדס', 'מהנדסת', 'הנדסה', 'הנדסת תוכנה', 'אלגוריתם', 'דאטה', 'נתונים', 'ענן', 'סייבר', 'אבטחה',
    'אוטומציה', 'בדיקות', 'אמבדד', 'חומרה', 'שבבים', 'אלקטרוניקה', 'למידת מכונה', 'בינה מלאכותית', 'תשתיות',
  ],
  exclude: [
    'senior', 'sr', 'sr.', 'staff', 'principal', 'lead', 'team lead', 'tech lead', 'leader', 'manager', 'management', 'director', 'head of',
    'vp', 'chief', 'president', 'executive', 'architect', 'expert', 'advisor', 'consultant', 'experienced',
    'sales', 'marketing', 'recruiter', 'hr', 'finance', 'legal', 'account', 'representative', 'business development',
    'product manager', 'program manager', 'project manager', 'technician', 'customer success', 'procurement',
    'בכיר', 'בכירה', 'מנהל', 'מנהלת', 'ניהול', 'מוביל', 'סמנכ"ל', 'ראש צוות', 'מומחה', 'יועץ', 'איש מכירות', 'גיוס', 'טכנאי',
  ],
  location: [
    'israel', 'remote', 'hybrid',
    'tel aviv', 'tel-aviv', 'tlv', 'ramat gan', 'givatayim', 'bnei brak', 'holon', 'bat yam', 'rishon lezion', 'rehovot', 'ness ziona', 'yavne', 'lod', 'ramla',
    'modiin', 'petah tikva', 'petach tikva', 'rosh haayin', 'or yehuda', 'kfar saba', 'raanana', 'hod hasharon', 'herzliya', 'netanya', 'hadera', 'caesarea',
    'haifa', 'yokneam', 'tirat carmel', 'nesher', 'kiryat ata', 'nazareth', 'afula', 'migdal haemek', 'karmiel', 'jerusalem', 'beer sheva', 'ashdod',
    'ashkelon', 'kiryat gat', 'kiryat shmona', 'eilat', 'shoham', 'kadima', 'azor',
    'north', 'center', 'south', 'sharon', 'shfela', 'gush dan', 'haifa district', 'tel aviv district', 'center district',
    'united states', 'europe', 'india', 'ireland', 'germany', 'netherlands',
  ],
};

// Short explanations, only for words whose meaning isn't obvious. Shown next to the suggestion.
const KW_HINTS = {
  'associate': 'A level just below mid-level',
  'trainee': 'Company training programs',
  'early career': 'First 0–2 years of experience',
  'new grad': 'Recent graduates',
  'working student': 'Part-time student position',
  'mid-level': 'Around 3–5 years of experience',
  'sw': 'Short for software',
  'hw': 'Short for hardware',
  'sre': 'Site Reliability Engineering — keeping production systems reliable',
  'bi': 'Business Intelligence — dashboards and reporting',
  'r&d': 'Research & Development teams',
  'embedded': 'Software that runs on devices / chips',
  'firmware': 'Low-level software on hardware',
  'sap': 'SAP enterprise systems (ERP)',
  'llm': 'Large language models',
  'nlp': 'Natural language processing',
  'offensive': 'Offensive security / penetration testing',
  'red team': 'Simulated attackers for security testing',
  'it': 'Internal IT / system administration',
  'systems': 'Systems engineering',
  'asic': 'Custom chip design',
  'fpga': 'Programmable hardware',
  'vlsi': 'Chip design (very-large-scale integration)',
  'rtl': 'Chip logic design in Verilog/VHDL',
  'dft': 'Design for Test — testability in chip design',
  'physical design': 'Chip layout and implementation',
  'design verification': 'Verifying chip designs before manufacturing',
  'soc': 'System on Chip',
  'rf': 'Radio-frequency engineering',
  'analog': 'Analog circuit design',
  'board design': 'Printed circuit board design',
  'modem': 'Cellular/wireless communication chips',
  '5g': 'Cellular network technology',
  'integration': 'Integrating components or systems',
  'solutions': 'Customer-facing solutions roles',
  'sr': 'Short for senior', 'sr.': 'Short for senior',
  'staff': 'Staff-level (above senior)',
  'principal': 'Principal-level (above senior)',
  'head of': 'Department-head titles',
  'vp': 'Vice President',
  'architect': 'Architects (usually senior)',
  'expert': 'Expert-level roles',
  'experienced': 'Roles asking for experienced candidates',
  'account': 'Account managers / sales',
  'representative': 'Sales / customer representatives',
  'technician': 'Technician roles',
  'customer success': 'Customer support and success roles',
  'procurement': 'Purchasing roles',
  'tlv': 'Tel Aviv airport code',
  'gush dan': 'Greater Tel Aviv area',
  'sharon': 'Sharon region (Netanya–Herzliya–Kfar Saba)',
  'shfela': 'Lowlands region (Rehovot–Lod–Ramla)',
  'center': 'Central Israel',
  'hybrid': 'Hybrid work arrangement',
};

function kwSuggestions(kind, query, chosen) {
  const q = query.trim().toLowerCase();
  if (!q) return [];
  const starts = [], inside = [];
  for (const w of KW_LIBRARY[kind]) {
    if (chosen.includes(w)) continue;
    const i = w.toLowerCase().indexOf(q);
    if (i === 0 || (i > 0 && /[\s\-]/.test(w[i - 1]))) starts.push(w);   // start of the word / of a later word
    else if (i > 0) inside.push(w);
    else if (w.replace(/[\s\-]/g, '').toLowerCase().includes(q.replace(/[\s\-]/g, ''))) inside.push(w);  // "fullstack" finds "full stack"
  }
  if (!starts.length && !inside.length && q.length > 1) {
    for (const w of KW_LIBRARY[kind]) if (!chosen.includes(w) && w.replace(/[\s\-]/g, '').toLowerCase().includes(q.replace(/[\s\-]/g, ''))) inside.push(w);
  }
  return [...starts, ...inside].slice(0, 8);
}
