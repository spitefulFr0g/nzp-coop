// Owner panel: "Copy password" button. Served from the panel's own origin
// (CSP script-src 'self'); no inline script. Before reveal, the password is
// fetched through the same owner + Origin + CSRF protected POST as "Show
// password" and is never inserted into the page. After reveal, the visible
// text is copied.
(() => {
  'use strict';
  const button = document.getElementById('copy-password');
  const note = document.getElementById('copy-status');
  if (!button || !note) return;
  // The Clipboard API only exists in secure contexts (HTTPS or localhost). On a
  // plain-HTTP panel address, say so instead of offering a button that fails.
  if (!window.isSecureContext || !navigator.clipboard) {
    note.textContent = 'Copy needs HTTPS or localhost here; use Show password.';
    return;
  }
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
      if (shown) {
        await navigator.clipboard.writeText(shown.textContent);
      } else if (window.ClipboardItem && navigator.clipboard.write) {
        // Hand the clipboard a promise so the copy still counts as part of
        // the click while the password is being fetched (Safari requires it).
        const blob = fetchPassword().then((text) => new Blob([text], { type: 'text/plain' }));
        await navigator.clipboard.write([new ClipboardItem({ 'text/plain': blob })]);
      } else {
        await navigator.clipboard.writeText(await fetchPassword());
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
