// Shared theme, navigation, and live DL30 data loader
(function () {
  try {
    const t = localStorage.getItem('dl30_theme');
    if (t === 'light' || t === 'dark') document.documentElement.setAttribute('data-theme', t);
  } catch (e) {}
})();

window.DL30 = {
  esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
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
    return mins < 60 ? `${mins}m ago (${hh}:${mm} UTC)` : `${hh}:${mm} UTC`;
  },
  initThemeToggle() {
    const btn = document.getElementById('dl30-theme-toggle');
    if (!btn) return;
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
  async loadAll() {
    const bust = Math.floor(Date.now() / 60000);
    const [dl30, icons] = await Promise.all([
      fetch(`./dl30.json?v=${bust}`).then(r => { if (!r.ok) throw new Error('Failed to load data/dl30.json'); return r.json(); }),
      fetch(`./hero_icons.json`).then(r => r.ok ? r.json() : {}).catch(() => ({})),
    ]);
    const pill = document.getElementById('dl30-live-pill');
    if (pill && dl30.meta) {
      const n = dl30.meta.total_maps || 0;
      pill.textContent = `DL30 • ${n} map${n === 1 ? '' : 's'} • ${this.fmtUpdated(dl30.meta.updated_at)}`;
    }
    return { dl30, icons };
  },
};
