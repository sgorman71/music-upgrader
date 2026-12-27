// Preserve checked albums across explicit navigation and manual refresh.
(() => {
  const state = document.getElementById('candidate-state');
  const form = document.getElementById('candidate-selection');
  if (!state || !form) return;
  const key = 'music-upgrader-candidates-' + state.dataset.scanId;
  const boxes = Array.from(form.querySelectorAll('input[name="album_ids"]'));
  try {
    const selected = new Set(JSON.parse(sessionStorage.getItem(key) || '[]'));
    boxes.forEach(box => { box.checked = selected.has(box.value); });
  } catch (_) { /* Selection still works without browser storage. */ }
  form.addEventListener('change', event => {
    try {
      const selected = new Set(JSON.parse(sessionStorage.getItem(key) || '[]'));
      boxes.forEach(box => { if (box.checked) selected.add(box.value); else selected.delete(box.value); });
      sessionStorage.setItem(key, JSON.stringify(Array.from(selected)));
    }
    catch (_) { /* No persistent selection when storage is unavailable. */ }
  });
  form.addEventListener('submit', event => {
    if (event?.submitter?.getAttribute('formaction')?.includes('/backlog/')) return;
    try { sessionStorage.removeItem(key); } catch (_) { /* Optional browser storage. */ }
  });
})();

// Group controls apply only to enabled resolution checkboxes on the preview.
(() => {
  const resolution = document.getElementById('backlog-resolution');
  const updateSelection = () => {
    if (!resolution) return;
    const selected = Array.from(resolution.querySelectorAll('input[name="album_ids"]:checked'));
    const count = document.getElementById('backlog-selected-count');
    if (count) count.textContent = `${selected.length} albums selected.`;
    const recommended = resolution.querySelector('button[value="recommended"]');
    const keep = resolution.querySelector('button[value="keep_current"]');
    if (recommended) recommended.disabled = !selected.length || selected.some(box => box.dataset.recommended !== 'true');
    if (keep) keep.disabled = !selected.length;
  };
  if (resolution) resolution.addEventListener('change', updateSelection);
  document.querySelectorAll('[data-backlog-group]').forEach(group => {
    group.querySelectorAll('[data-select-group]').forEach(button => {
      button.addEventListener('click', () => {
        group.querySelectorAll('input[name="album_ids"]:not(:disabled)').forEach(box => {
          box.checked = button.dataset.selectGroup === 'all';
        });
        updateSelection();
      });
    });
  });
  updateSelection();
})();
