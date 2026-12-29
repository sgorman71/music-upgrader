// Run before styles load. Respect explicit choices, including an existing System preference.
(() => {
  const key = 'music-upgrader-theme';
  const system = window.matchMedia('(prefers-color-scheme:dark)');
  let choice = 'dark';
  const apply = value => {
    choice = ['dark', 'light', 'system'].includes(value) ? value : 'dark';
    document.documentElement.dataset.theme =
      choice === 'system' ? (system.matches ? 'dark' : 'light') : choice;
  };
  try { apply(localStorage.getItem(key)); } catch (_) { apply('dark'); }
  system.addEventListener('change', () => apply(choice));
  document.addEventListener('DOMContentLoaded', () => {
    const select = document.getElementById('theme-choice');
    if (!select) return;
    select.value = choice;
    select.addEventListener('change', () => {
      apply(select.value);
      try { localStorage.setItem(key, choice); } catch (_) { /* Apply for this page. */ }
    });
    window.addEventListener('storage', event => {
      if (event.key === key) {
        apply(event.newValue);
        select.value = choice;
      }
    });
  });
})();
