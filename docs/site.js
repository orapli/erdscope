// Shared by the front page, the recipes and the manual: theme, copy buttons, wide tables.
// Loaded in the head so that a chosen theme is there before the first paint.
(() => {
  const KEY = 'erdscope-manual-theme', root = document.documentElement;
  const MODES = ['auto', 'light', 'dark'], ICONS = {
    auto: '<circle cx="12" cy="12" r="9" fill="none"/><path d="M12 3a9 9 0 0 1 0 18z" stroke="none"/>',
    light: '<circle cx="12" cy="12" r="4.5"/><path d="M12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.4 1.4M17.6 17.6L19 19M5 19l1.4-1.4M17.6 6.4L19 5"/>',
    dark: '<path d="M20 14.5A8.5 8.5 0 0 1 9.5 4 8.5 8.5 0 1 0 20 14.5z"/>',
  };
  const ja = root.lang === 'ja';
  const NAMES = ja ? {auto: '自動', light: 'ライト', dark: 'ダーク'} : {auto: 'auto', light: 'light', dark: 'dark'};
  let mode = localStorage.getItem(KEY);
  if (!MODES.includes(mode)) mode = 'auto';

  function applyTheme() {
    if (mode === 'auto') delete root.dataset.theme; else root.dataset.theme = mode;
    const button = document.getElementById('theme');
    if (!button) return;
    button.innerHTML = `<svg viewBox="0 0 24 24">${ICONS[mode]}</svg>`;
    button.title = (ja ? 'テーマ: ' : 'Theme: ') + NAMES[mode];
    button.setAttribute('aria-label', button.title);
  }

  async function copy(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch { /* no permission, or an old browser */ }
    const area = Object.assign(document.createElement('textarea'), {value: text});
    area.style.cssText = 'position:fixed;opacity:0';
    document.body.append(area);
    area.select();
    const done = document.execCommand('copy');
    area.remove();
    return done;
  }

  function addCopyButton(box) {
    const text = (box.querySelector('code') || box).textContent.trim().replace(/^\$\s*/, '');
    const label = ja ? 'コピー' : 'Copy', button = document.createElement('button');
    button.type = 'button';
    button.className = 'copy';
    button.textContent = label;
    button.onclick = async () => {
      if (!await copy(text)) return;
      button.textContent = ja ? 'コピーしました' : 'Copied';
      setTimeout(() => { button.textContent = label; }, 1500);
    };
    box.append(button);
  }

  applyTheme();
  document.addEventListener('DOMContentLoaded', () => {
    applyTheme();
    document.getElementById('theme').onclick = () => {
      // the first click always changes something: away from the system's theme, then to it
      const system = matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
      const order = ['auto', system === 'dark' ? 'light' : 'dark', system];
      mode = order[(order.indexOf(mode) + 1) % 3];
      localStorage.setItem(KEY, mode);
      applyTheme();
    };
    document.querySelectorAll('pre, .command').forEach(addCopyButton);
    for (const table of document.querySelectorAll('table')) {
      const box = document.createElement('div');
      box.className = 'table-scroll';
      table.replaceWith(box);
      box.append(table);
    }
  });
})();
