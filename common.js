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
  _d2pt: null,
  _scope: 'all',

  esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  },
  slugify(s) {
    return String(s ?? '').toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '');
  },
  is742Scope() {
    return this._scope !== 'p741';
  },
  getD2pt(heroName, pos = null) {
    if (!this.is742Scope() || !this._d2pt || !this._d2pt.heroes) return null;
    const entry = this._d2pt.heroes[heroName];
    if (!entry) return null;
    const pStr = pos ? String(pos) : null;
    if (pStr && entry[pStr] && entry[pStr].m >= 20) {
      return { ...entry[pStr], pos: Number(pStr), roleLabel: `P${pStr}` };
    }
    if (entry.all && entry.all.m > 0) {
      return { ...entry.all, pos: 0, roleLabel: 'All' };
    }
    return null;
  },
  d2ptBadge(heroName, pos = null, opts = {}) {
    const d = this.getD2pt(heroName, pos);
    if (!d) return '';
    const wr = Number(d.wr);
    const wrCls = wr >= 52 ? 'text-[var(--success)]' : wr <= 48 ? 'text-[var(--error)]' : 'text-[var(--foreground)]';
    const rounded = `${Math.round(wr)}%`;
    const posAttr = d.pos ? ` data-d2pt-pos="${d.pos}"` : '';
    const dataAttrs = `data-d2pt-hero="${this.esc(heroName)}"${posAttr}`;
    if (opts.compact) {
      const sz = opts.tiny ? 'h-[13px] px-1 text-[8.5px]' : 'h-[16px] px-1 text-[9.5px]';
      return `<span class="d2pt-pill ${sz} rounded font-mono shrink-0" ${dataAttrs}><span class="${wrCls} font-bold">${rounded}</span></span>`;
    }
    const lbl = opts.showRole && d.pos ? `D2PT P${d.pos}` : 'D2PT';
    return `<span class="d2pt-pill h-[18px] gap-1 px-1.5 rounded font-mono text-[10px] shrink-0" ${dataAttrs}><span class="d2pt-lbl font-semibold">${lbl}</span><span class="${wrCls} font-bold">${opts.decimal ? wr.toFixed(1) + '%' : rounded}</span></span>`;
  },
  initD2ptTooltip() {
    if (this._d2ptTipBound || typeof document === 'undefined' || !document.body) return;
    this._d2ptTipBound = true;
    const tip = document.createElement('div');
    tip.id = 'dl30-d2pt-tip';
    tip.className = 'd2pt-tooltip hidden';
    document.body.appendChild(tip);

    let activeEl = null;
    const positionTip = (el) => {
      const r = el.getBoundingClientRect();
      const vw = window.innerWidth || 1280;
      const vh = window.innerHeight || 800;
      const tw = tip.offsetWidth || 220;
      const th = tip.offsetHeight || 56;
      let left = r.left + r.width / 2 - tw / 2;
      left = Math.max(8, Math.min(vw - tw - 8, left));
      let top = r.top - th - 8;
      if (top < 8) top = Math.min(vh - th - 8, r.bottom + 8);
      tip.style.left = `${Math.round(left)}px`;
      tip.style.top = `${Math.round(top)}px`;
    };

    const showFor = (el) => {
      if (el.closest && el.closest('.pool-chip, .sugg-chip')) return;
      const meta = (this._d2pt && this._d2pt.meta) || {};
      const mmr = meta.mmr || '7000-8500';
      const patch = meta.patch || '7.42a';
      const period = meta.period || '8d';

      if (el.dataset.d2ptLegend) {
        tip.innerHTML = `
          <div class="flex items-center justify-between gap-2 pb-1 mb-1 border-b border-[var(--border)]">
            <span class="d2pt-lbl font-mono font-bold text-[10px]">Dota2ProTracker</span>
            <span class="font-mono text-[10px] text-[var(--muted-foreground)]">${this.esc(mmr)} MMR • ${this.esc(patch)}</span>
          </div>
          <div class="text-[var(--foreground)]">Violet pills show <strong class="d2pt-lbl">&lt;8.5k MMR pub WR%</strong> (${this.esc(period)}, role-specific when ≥20 matches, else All) — distinct from Pro W–L.</div>`;
      } else {
        const hero = el.dataset.d2ptHero;
        const pos = el.dataset.d2ptPos ? Number(el.dataset.d2ptPos) : null;
        const d = this.getD2pt(hero, pos);
        if (!d) return;
        const wr = Number(d.wr);
        const wrCls = wr >= 52 ? 'text-[var(--success)]' : wr <= 48 ? 'text-[var(--error)]' : 'text-[var(--foreground)]';
        const allEntry = this._d2pt && this._d2pt.heroes && this._d2pt.heroes[hero] && this._d2pt.heroes[hero].all;
        const extraAll = (d.pos && allEntry && allEntry.m > 0)
          ? `<div class="font-mono text-[10px] text-[var(--muted-foreground)] mt-0.5">All roles: ${Number(allEntry.wr).toFixed(1)}% (${Number(allEntry.m).toLocaleString()} matches)</div>`
          : '';
        tip.innerHTML = `
          <div class="flex items-center justify-between gap-2 pb-1 mb-1 border-b border-[var(--border)]">
            <span class="d2pt-lbl font-mono font-bold text-[10px]">D2PT • ${this.esc(mmr)} MMR</span>
            <span class="font-mono text-[10px] text-[var(--muted-foreground)]">${this.esc(patch)} (${this.esc(period)})</span>
          </div>
          <div class="flex items-center justify-between gap-3">
            <span class="font-semibold truncate">${this.esc(hero)} <span class="font-mono text-[10px] text-[var(--muted-foreground)]">(${this.esc(d.roleLabel)})</span></span>
            <span class="font-mono font-bold shrink-0 ${wrCls}">${wr.toFixed(1)}% WR</span>
          </div>
          <div class="font-mono text-[10px] text-[var(--muted-foreground)]">${Number(d.m).toLocaleString()} matches (pub/ladder — not pro team W–L)</div>
          ${extraAll}`;
      }
      activeEl = el;
      tip.classList.remove('hidden');
      positionTip(el);
    };

    const hide = () => {
      activeEl = null;
      tip.classList.add('hidden');
    };

    document.addEventListener('mouseover', (ev) => {
      const target = ev.target && ev.target.closest ? ev.target.closest('.d2pt-pill[data-d2pt-hero], .d2pt-pill[data-d2pt-legend]') : null;
      if (!target) return;
      if (target !== activeEl) showFor(target);
    });
    document.addEventListener('mouseout', (ev) => {
      if (!activeEl) return;
      const rel = ev.relatedTarget;
      if (rel && activeEl.contains && activeEl.contains(rel)) return;
      if (!rel || !(rel.closest && rel.closest('.d2pt-pill[data-d2pt-hero], .d2pt-pill[data-d2pt-legend]') === activeEl)) {
        hide();
      }
    });
    document.addEventListener('scroll', hide, true);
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
  async loadD2pt() {
    if (!this._d2pt) {
      const bust = String(Math.floor(Date.now() / 3600000));
      this._d2pt = await fetch(`./d2pt.json?v=${bust}`).then(r => r.ok ? r.json() : null).catch(() => null);
    }
    return this._d2pt;
  },
  async initApp(onData) {
    this.initThemeToggle();
    this.initD2ptTooltip();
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

    const [data, icons] = await Promise.all([this.loadScope(this._scope), this.loadIcons(), this.loadLogos(), this.loadD2pt()]);
    onData(data, icons, this._scope);
  },
};
