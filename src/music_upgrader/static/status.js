// Only replace saved metrics. Never start provider checks or interrupt reading.
(() => {
  const note = document.getElementById('monitor-note');
  const panel = document.getElementById('monitor-data');
  if (!note || !panel) return;
  let busy = false;
  const paused = () => document.hidden || panel.contains(document.activeElement) ||
    !window.getSelection().isCollapsed || panel.querySelector('details[open]');
  note.textContent = 'Saved activity updates every 30 seconds. Opening details pauses updates.';
  setInterval(async () => {
    if (busy || paused()) return;
    busy = true;
    try {
      const response = await fetch(location.href, {redirect: 'error', cache: 'no-store'});
      if (!response.ok) throw new Error();
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      const latest = doc.getElementById('monitor-data');
      if (!latest) throw new Error();
      if (!paused() && latest.innerHTML !== panel.innerHTML) {
        panel.replaceChildren(...latest.childNodes);
      }
      note.textContent = 'Saved activity updates every 30 seconds. Opening details pauses updates.';
    } catch {
      note.textContent = 'Update unavailable. Last saved values are still shown. Refresh to retry.';
    } finally {
      busy = false;
    }
  }, 30000);
})();
