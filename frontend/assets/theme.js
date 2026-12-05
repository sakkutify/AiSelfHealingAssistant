(() => {
  const preference = window.matchMedia('(prefers-color-scheme: dark)');
  const storageKey = 'healer-theme';
  const root = document.documentElement;
  let saved;
  try { saved = localStorage.getItem(storageKey); } catch {}

  function apply(theme) {
    root.dataset.theme = theme;
    const button = document.querySelector('[data-theme-toggle]');
    if (!button) return;
    const name = theme === 'dark' ? 'Light mode' : 'Dark mode';
    if (button.classList.contains('theme-icon')) {
      button.setAttribute('aria-label', name);
    } else {
      button.textContent = name;
    }
  }

  apply(saved === 'light' || saved === 'dark' ? saved : preference.matches ? 'dark' : 'light');
  document.addEventListener('DOMContentLoaded', () => {
    const button = document.querySelector('[data-theme-toggle]');
    if (!button) return;
    apply(root.dataset.theme);
    button.addEventListener('click', () => {
      apply(root.dataset.theme === 'dark' ? 'light' : 'dark');
      try { localStorage.setItem(storageKey, root.dataset.theme); } catch {}
      window.dispatchEvent(new Event('healer:themechange'));
    });
  });
})();
