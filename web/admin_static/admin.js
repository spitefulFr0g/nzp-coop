// Owner panel: "Copy password" button. Served from the panel's own origin
// (CSP script-src 'self'); no inline script. Before reveal, the password is
// fetched through the same owner + Origin + CSRF protected POST as "Show
// password". Plain HTTP uses a temporary field, removed immediately after
// copying. After reveal, the visible text is copied.
(() => {
  'use strict';
  const button = document.getElementById('copy-password');
  const note = document.getElementById('copy-status');
  if (!button || !note) return;
  const clipboard = window.isSecureContext && navigator.clipboard;
  const shown = document.getElementById('password-value');
  const csrf = document.querySelector('input[name="csrf_token"]')?.value || '';

  async function fetchPassword() {
    const response = await fetch('/api/password/reveal', {
      method: 'POST',
      credentials: 'same-origin',
      cache: 'no-store',
      headers: { 'Accept': 'application/json', 'X-CSRF-Token': csrf },
    });
    if (!response.ok) throw new Error(`reveal failed (${response.status})`);
    const body = await response.json();
    if (typeof body.password !== 'string' || !body.password) throw new Error('no password');
    return body.password;
  }

  async function copy() {
    button.disabled = true;
    note.textContent = 'Copying…';
    try {
      if (!clipboard) {
        // The Clipboard API is unavailable on plain HTTP owner-panel origins.
        const text = shown ? shown.textContent : await fetchPassword();
        const field = document.createElement('textarea');
        field.value = text;
        field.setAttribute('readonly', '');
        document.body.appendChild(field);
        try {
          field.select();
          if (!document.execCommand('copy')) throw new Error('copy refused');
        } finally {
          field.remove();
        }
      } else if (shown) {
        await clipboard.writeText(shown.textContent);
      } else if (window.ClipboardItem && clipboard.write) {
        // Hand the clipboard a promise so the copy still counts as part of
        // the click while the password is being fetched (Safari requires it).
        const blob = fetchPassword().then((text) => new Blob([text], { type: 'text/plain' }));
        await clipboard.write([new ClipboardItem({ 'text/plain': blob })]);
      } else {
        await clipboard.writeText(await fetchPassword());
      }
      note.textContent = 'Copied to clipboard.';
    } catch (error) {
      note.textContent = 'Copy failed. Use Show password and copy it by hand.';
    } finally {
      button.disabled = false;
    }
  }

  button.hidden = false;
  button.addEventListener('click', copy);
})();

// Owner panel: full-screen co-op map picker. Without this script the picker
// still opens (it is a <details>), Confirm still submits and Cancel reloads.
(() => {
  'use strict';
  const picker = document.getElementById('map-picker');
  if (!picker) return;
  const form = picker.closest('form');
  const summary = picker.querySelector('summary');
  const selected = document.getElementById('map-selected');
  const confirm = document.getElementById('map-confirm');
  const cancel = document.getElementById('map-cancel');
  const checked = () => picker.querySelector('input[name="map"]:checked');

  function update() {
    const title = checked()?.dataset.title || '';
    selected.textContent = title ? `Selected: ${title}` : 'No map selected';
    confirm.textContent = title ? `Confirm ${title}` : 'Confirm map';
    confirm.disabled = !title;
  }

  function close() {
    form.reset();  // back to the saved choice
    picker.open = false;
    summary.focus();
  }

  picker.addEventListener('change', update);
  picker.addEventListener('toggle', () => {
    if (!picker.open) return;
    update();
    const current = checked();
    if (current) {
      current.closest('.map-card')?.scrollIntoView({ block: 'center' });
      current.focus({ preventScroll: true });
    }
  });
  cancel.addEventListener('click', (event) => { event.preventDefault(); close(); });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && picker.open) { event.preventDefault(); close(); }
  });
  form.addEventListener('submit', () => { confirm.disabled = true; confirm.textContent = 'Switching…'; });
})();
