// Preserve ordinary navigation, links and forms when enhancements are unavailable.
(() => {
  const sidebar = document.getElementById('navigation');
  if (!sidebar) return;
  const opener = document.getElementById('menu-open');
  const closer = document.getElementById('menu-close');
  const shade = document.querySelector('.menu-shade');
  const mobile = window.matchMedia('(max-width: 900px)');
  const background = document.querySelectorAll('.topbar, .skip-link, #main-content');
  const search = document.querySelector('.search-link');
  const shortcut = search.querySelector('kbd');
  shortcut.textContent = /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘ K' : 'Ctrl K';
  const toggle = (open, restore = false) => {
    opener.setAttribute('aria-expanded', String(open));
    sidebar.classList.toggle('is-open', open);
    document.body.classList.toggle('menu-open', open);
    shade.hidden = !open;
    background.forEach(item => { item.inert = open; });
    if (open) closer.focus();
    else if (restore) opener.focus();
  };
  opener.addEventListener('click', () => toggle(true));
  closer.addEventListener('click', () => toggle(false, true));
  shade.addEventListener('click', () => toggle(false, true));
  mobile.addEventListener('change', () => {
    const inMenu = sidebar.contains(document.activeElement);
    toggle(false, mobile.matches && inMenu);
    if (!mobile.matches && inMenu) sidebar.querySelector('a[aria-current]')?.focus();
  });
  window.addEventListener('pageshow', () => toggle(false));
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && sidebar.classList.contains('is-open')) {
      toggle(false, true);
      return;
    }
    if (!(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== 'k' ||
        event.altKey || event.shiftKey || event.target.isContentEditable ||
        event.target.closest('input, textarea, select, dialog')) return;
    event.preventDefault();
    toggle(false);
    const input = document.getElementById('album-search');
    if (input) input.focus();
    else search.click();
  });
  document.documentElement.classList.add('has-navigation');
})();
