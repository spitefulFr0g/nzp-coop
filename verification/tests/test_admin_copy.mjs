import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const script = fs.readFileSync(new URL('../../web/admin_static/admin.js', import.meta.url), 'utf8');

function panel({ secure = false, shown = null, copyWorks = true } = {}) {
  const button = { hidden: true, focus() {}, addEventListener: (_, callback) => { button.click = callback; } };
  const note = {};
  const fields = [];
  const copied = [];
  const requests = [];
  const document = {
    getElementById: (id) => ({ 'copy-password': button, 'copy-status': note, 'password-value': shown }[id]),
    querySelector: () => ({ value: 'synthetic-csrf' }),
    body: { appendChild: (field) => fields.push(field) },
    createElement: () => ({
      setAttribute() {},
      select() {},
      remove() { fields.splice(fields.indexOf(this), 1); },
    }),
    execCommand: (command) => {
      assert.equal(command, 'copy');
      copied.push(fields.at(-1).value);
      return copyWorks;
    },
  };
  vm.runInNewContext(script, {
    document,
    window: { isSecureContext: secure },
    navigator: secure ? { clipboard: { writeText: async (text) => copied.push(text) } } : {},
    fetch: async (url, options) => {
      requests.push({ url, options });
      return { ok: true, json: async () => ({ password: 'synthetic-player-password' }) };
    },
  });
  return { button, note, fields, copied, requests };
}

test('plain HTTP shows Copy and copies the password through the protected reveal request', async () => {
  const p = panel();
  assert.equal(p.button.hidden, false);
  await p.button.click();
  assert.deepEqual(p.copied, ['synthetic-player-password']);
  assert.equal(p.requests[0].url, '/api/password/reveal');
  assert.equal(p.requests[0].options.method, 'POST');
  assert.equal(p.requests[0].options.headers['X-CSRF-Token'], 'synthetic-csrf');
  assert.equal(p.note.textContent, 'Copied to clipboard.');
  assert.equal(p.fields.length, 0);
  assert.equal(p.button.disabled, false);
});

test('copying an already revealed password preserves its exact text without fetching', async () => {
  const p = panel({ shown: { textContent: ' spaced synthetic password ' } });
  await p.button.click();
  assert.deepEqual(p.copied, [' spaced synthetic password ']);
  assert.equal(p.requests.length, 0);
});

test('a refused plain HTTP copy reports failure and removes the temporary field', async () => {
  const p = panel({ copyWorks: false });
  await p.button.click();
  assert.match(p.note.textContent, /Copy failed/);
  assert.equal(p.fields.length, 0);
  assert.equal(p.button.disabled, false);
});

test('secure contexts keep using the Clipboard API', async () => {
  const p = panel({ secure: true });
  await p.button.click();
  assert.deepEqual(p.copied, ['synthetic-player-password']);
  assert.equal(p.fields.length, 0);
  assert.equal(p.note.textContent, 'Copied to clipboard.');
});
