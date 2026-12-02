// Shared theme, scope switcher (DL30 | All 7.42 | Pre-DL30 | 7.41), and live JSON loader
(function () {
  try {
    const t = localStorage.getItem('dl30_theme');
    if (t === 'light' || t === 'dark') document.documentElement.setAttribute('data-theme', t);
  } catch (e) {}
})();

window.DL30 = {
  SCOPE_FILES: {
    dl30: './dl30.json',
    all: './all_742.json',
    pre: './pre_dl30.json',
    p741: './p741.json',
  },
  SCOPE_LABELS: {
    dl30: 'DL30',
    all: 'All 7.42',
    pre: 'Pre-DL30',
    p741: '7.41',
  },
  _cache: {},
  _icons: null,
  _logos: null,
  _scope: 'all',

  esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  },
  slugify(s) {
    return String(s ?? '').toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '');
  },
  teamLogo(idOrName, tag = '', sizeCls = 'w-6 h-6') {
    const slug = this.slugify(idOrName);
    const src = this._logos && this._logos[slug];
    const lbl = (tag || idOrName || '?').trim();
    if (src) {
      return `<span class="inline-flex items-center justify-center ${sizeCls} rounded-md bg-[#101520] border border-[var(--border)] p-0.5 shrink-0 overflow-hidden"><img src="${src}" alt="${this.esc(lbl)}" class="w-full h-full object-contain" loading="lazy" /></span>`;
    }
    const abbr = lbl.replace(/[^A-Za-z0-9]/g, '').slice(0, 3).toUpperCase() || '?';
    return `<span class="inline-flex items-center justify-center ${sizeCls} rounded-md bg-[#101520] border border-[var(--border)] text-[9px] font-mono font-bold text-[var(--primary)] shrink-0 select-none">${this.esc(abbr)}</span>`;
  },
  pct(n, d) {
    return d ? Math.round((n / d) * 100) : 0;
  },
  fmtDur(sec) {
    if (!sec) return '—';
    const m = Math.floor(sec / 60), s = sec % 60;
    return `${m}:${String(s).padStart(2, '0')}`;
  },
  fmtUpdated(iso) {
    if (!iso) return 'pending';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    const mins = Math.max(0, Math.round((Date.now() - d.getTime()) / 60000));
    const hh = String(d.getUTCHours()).padStart(2, '0');
    const mm = String(d.getUTCMinutes()).padStart(2, '0');
    return mins < 60 ? `${mins}m ago` : `${hh}:${mm} UTC`;
  },
  getScope() {
    return this._scope;
  },
  getUrlParams() {
    const raw = (typeof window !== 'undefined' && typeof window.__QS === 'string') ? window.__QS : location.search;
    return new URLSearchParams(raw || '');
  },
  setUrlParams(updates) {
    const p = this.getUrlParams();
    for (const [k, v] of Object.entries(updates || {})) {
      if (v === null || v === undefined || v === '') p.delete(k);
      else p.set(k, String(v));
    }
    const qs = p.toString();
    if (typeof window !== 'undefined' && typeof window.__QS === 'string') {
      window.__QS = qs ? `?${qs}` : '';
    }
    try {
      const nextUrl = qs ? `${location.pathname}?${qs}` : location.pathname;
      history.replaceState(null, '', nextUrl);
    } catch (e) {}
  },
  syncNavScopeLinks() {
    const sc = this._scope;
    document.querySelectorAll('nav a[href]').forEach(a => {
      const raw = a.getAttribute('href') || '';
      if (!/^\.\/(index|simulator|meta)\.html/.test(raw)) return;
      const [base, qStr = ''] = raw.split('?');
      const p = new URLSearchParams(qStr);
      p.set('scope', sc);
      a.setAttribute('href', `${base}?${p.toString()}`);
    });
  },
  resolveInitialScope() {
    const q = this.getUrlParams().get('scope');
    if (q && this.SCOPE_FILES[q]) return q;
    try {
      const saved = localStorage.getItem('dl30_scope');
      if (saved && this.SCOPE_FILES[saved]) return saved;
    } catch (e) {}
    return 'all';
  },
  syncScopeButtons() {
    document.querySelectorAll('#dl30-scope-switch .scope-btn').forEach(b => {
      b.dataset.active = (b.dataset.scope === this._scope) ? 'true' : 'false';
    });
    this.syncNavScopeLinks();
  },
  updateLivePill(data) {
    const pill = document.getElementById('dl30-live-pill');
    if (!pill || !data || !data.meta) return;
    const n = data.meta.total_maps || 0;
    const lbl = this.SCOPE_LABELS[this._scope] || 'DL30';
    pill.textContent = `${lbl} • ${n}m • ${this.fmtUpdated(data.meta.updated_at)}`;
    pill.title = `${data.meta.scope_desc || lbl} — updated ${data.meta.updated_at || ''}`;
  },
  initThemeToggle() {
    const btn = document.getElementById('dl30-theme-toggle');
    if (!btn || btn.dataset.themeBound) return;
    btn.dataset.themeBound = '1';
    const sync = () => {
      const isLight = document.documentElement.getAttribute('data-theme') === 'light';
      btn.textContent = isLight ? '☾ Dark' : '☀ Light';
    };
    sync();
    btn.addEventListener('click', () => {
      const next = document.documentElement.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
      document.documentElement.setAttribute('data-theme', next);
      try { localStorage.setItem('dl30_theme', next); } catch (e) {}
      sync();
    });
  },
  async loadScope(scope) {
    const key = this.SCOPE_FILES[scope] ? scope : 'all';
    this._scope = key;
    try { localStorage.setItem('dl30_scope', key); } catch (e) {}
    this.setUrlParams({ scope: key });
    this.syncScopeButtons();
    if (!this._cache[key]) {
      const bust = (key === 'pre' || key === 'p741') ? '1' : String(Math.floor(Date.now() / 60000));
      const resp = await fetch(`${this.SCOPE_FILES[key]}?v=${bust}`);
      if (!resp.ok) throw new Error(`Failed to load ${this.SCOPE_FILES[key]}`);
      this._cache[key] = await resp.json();
    }
    this.updateLivePill(this._cache[key]);
    return this._cache[key];
  },
  async loadIcons() {
    if (!this._icons) {
      this._icons = await fetch('./hero_icons.json').then(r => r.ok ? r.json() : {}).catch(() => ({}));
    }
    return this._icons;
  },
  async loadLogos() {
    if (!this._logos) {
      this._logos = await fetch('./team_logos.json').then(r => r.ok ? r.json() : {}).catch(() => ({}));
    }
    return this._logos;
  },
  async initApp(onData) {
    this.initThemeToggle();
    this._scope = this.resolveInitialScope();
    this.syncScopeButtons();

    document.querySelectorAll('#dl30-scope-switch .scope-btn').forEach(btn => {
      btn.addEventListener('click', async () => {
        const next = btn.dataset.scope;
        if (next === this._scope) return;
        try {
          const data = await this.loadScope(next);
          onData(data, this._icons || {}, next);
        } catch (err) {
          console.error(err);
        }
      });
    });

    const [data, icons] = await Promise.all([this.loadScope(this._scope), this.loadIcons(), this.loadLogos()]);
    onData(data, icons, this._scope);
  },
};
