// Selection is scoped to the scan and this tab. Only the review page can
// forward hidden selections to a plan or a backlog preview.
(() => {
  const state = document.getElementById('candidate-state');
  const form = document.getElementById('candidate-selection');
  if (!state || !form) return;
  const key = 'music-upgrader-candidates-' + state.dataset.scanId;
  const boxes = Array.from(form.querySelectorAll('input[name="album_ids"]'));
  const visible = new Set(boxes.map(box => box.value));
  const eligible = new Set(state.dataset.eligible.split(',').filter(Boolean));
  const count = document.getElementById('selection-count');
  const review = document.getElementById('selection-review');
  const clear = document.getElementById('selection-clear');
  let selected = new Set();
  let storage = true;

  function update() {
    const shown = boxes.filter(box => box.checked).length;
    const hidden = selected.size - shown;
    count.textContent = storage
      ? `${selected.size} selected · ${hidden} hidden by filters · ${boxes.length} selectable here`
      : `${shown} selected on this page only · ${boxes.length} selectable here`;
    review.disabled = !selected.size;
    clear.hidden = !selected.size;
  }

  function save() {
    for (const box of boxes) {
      if (box.checked) selected.add(box.value);
      else selected.delete(box.value);
    }
    if (storage) {
      try {
        if (selected.size) sessionStorage.setItem(key, JSON.stringify(Array.from(selected)));
        else sessionStorage.removeItem(key);
      } catch (_) {
        storage = false;
        selected = new Set(boxes.filter(box => box.checked).map(box => box.value));
      }
    }
    update();
  }

  // The server excludes successfully planned or resolved albums on the next
  // render. Preserve selections after cancellation, validation errors and Back.
  try {
    const saved = JSON.parse(sessionStorage.getItem(key) || '[]');
    selected = new Set(saved.filter(id => eligible.has(id)));
    boxes.forEach(box => { box.checked = selected.has(box.value); });
  } catch (_) { storage = false; }
  save();
  form.addEventListener('change', save);
  clear.addEventListener('click', () => {
    selected.clear();
    boxes.forEach(box => { box.checked = false; });
    save();
  });
  form.addEventListener('formdata', event => {
    for (const id of selected) {
      if (!visible.has(id)) event.formData.append('album_ids', id);
    }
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
    const controls = group.querySelector('.backlog-group-actions');
    if (controls) controls.hidden = false;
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

// Mixed selections may be reviewed together. Never silently omit rows from a plan.
(() => {
  const form = document.getElementById('review-selection');
  const create = document.getElementById('create-selected-plan');
  if (!form || !create) return;
  function update() {
    const checked = form.querySelectorAll('input[name="album_ids"]:checked');
    create.disabled = !checked.length || checked.length > 20 || !!form.querySelector('[data-review-only]:checked');
  }
  form.addEventListener('change', update);
  update();
})();
