const test = require('node:test');
const assert = require('node:assert/strict');
const { html, init, preview } = require('../../ui/frontend_prototype/last_error.js');

test('last errors are limited to 500 Unicode characters including the ellipsis', () => {
  const limit = 'a'.repeat(498) + '🔭b';
  assert.equal(preview(limit), limit);
  assert.doesNotMatch(html(limit), /data-error-action="view"/);
  const long = limit + 'x'.repeat(100000);
  assert.equal(preview(long), 'a'.repeat(498) + '🔭…');
  assert.match(html(long), /<a [^>]*data-error-action="view"[^>]*>a+🔭…<\/a>/);
  assert.doesNotMatch(html(long), />View</);
  assert.match(html('short'), /aria-label="Copy full error"/);
  assert.doesNotMatch(html('"><img src=x> & <script>'), /<img|<script/);
});

function fixture(writeText) {
  const nodes = {}, listeners = {};
  const doc = {
    getElementById(id) { return nodes[id] ??= {}; },
    addEventListener(name, fn, capture) { assert.ok(capture); listeners[name] = fn; }
  };
  const dialog = doc.getElementById('error-dialog');
  dialog.addEventListener = (name, fn) => { listeners[name] = fn; };
  dialog.showModal = () => { dialog.open = true; };
  const text = doc.getElementById('error-full');
  text.focus = () => {};
  text.setSelectionRange = (start, end) => { text.selection = [start, end]; };
  init(doc, {navigator: {clipboard: {writeText}}, setTimeout() {}, clearTimeout() {}});
  const message = 'Failed\n' + 'data'.repeat(300) + '\r\nend';
  const button = {dataset: {}, closest: () => ({dataset: {errorMessage: JSON.stringify(message)}})};
  async function trigger(action, type = 'click') {
    button.dataset.errorAction = action;
    let stopped = false, prevented = false;
    await listeners[type]({key: 'Enter', target: {closest: () => button}, stopPropagation() { stopped = true; }, preventDefault() { prevented = true; }});
    assert.equal(prevented, type === 'click');
    assert.ok(stopped, 'buttons must not activate the enclosing row');
  }
  return {trigger, message, text, dialog, nodes, listeners};
}

test('copy keeps the entire original message and View opens a separate dialog', async () => {
  let copied;
  const f = fixture(async value => { copied = value; });
  await f.trigger('copy', 'keydown');
  await f.trigger('copy');
  assert.equal(copied, f.message);
  assert.equal(f.nodes['error-copy-notice'].textContent, 'Full error copied');
  await f.trigger('view');
  assert.equal(f.dialog.open, true);
  assert.equal(f.text.value, f.message);
  assert.equal(f.nodes['error-copy-help'].hidden, true);
  f.listeners.close();
  assert.equal(f.text.value, '');
});

test('denied clipboard access selects the full text for manual copying', async () => {
  const f = fixture(async () => { throw new Error('denied'); });
  await f.trigger('copy');
  assert.equal(f.nodes['error-copy-help'].hidden, false);
  assert.equal(f.text.value, f.message);
  assert.deepEqual(f.text.selection, [0, f.message.length]);
});

test('reopening starts at the first character and header Copy uses the original message', async () => {
  let copied;
  const f = fixture(async value => { copied = value; });
  await f.trigger('view');
  f.text.scrollTop = 1024;
  f.text.scrollLeft = 15;
  f.text.setSelectionRange(100, 100);
  f.dialog.open = false;
  f.listeners.close();
  await f.trigger('view');
  assert.deepEqual(f.text.selection, [0, 0]);
  assert.equal(f.text.scrollTop, 0);
  assert.equal(f.text.scrollLeft, 0);
  f.text.value = f.message.replaceAll('\r\n', '\n');
  await f.trigger('copy-dialog');
  assert.equal(copied, f.message);
  assert.equal(f.nodes['error-dialog-notice'].textContent, 'Full error copied');
  assert.equal(f.dialog.open, true);
});

test('blocked header Copy keeps the dialog open and selects the message', async () => {
  const f = fixture(async () => { throw new Error('denied'); });
  await f.trigger('view');
  f.dialog.showModal = () => assert.fail('dialog already open');
  await f.trigger('copy-dialog');
  assert.deepEqual(f.text.selection, [0, f.message.length]);
  assert.equal(f.nodes['error-copy-help'].hidden, false);
});
