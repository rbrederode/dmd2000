/* Shared by live status tables, detail panels and saved observations. */
(function () {
  const escape = value => value.replace(/[&<>"']/g, ch => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[ch]);

  function preview(message) {
    // Bound work even for a multi-megabyte model dump. Preserve surrogate pairs.
    const chars = Array.from(message.slice(0, 1002));
    return chars.length > 500 ? chars.slice(0, 499).join('') + '…' : message;
  }

  function html(value) {
    const message = String(value);
    const short = preview(message);
    // Keep the original with this particular rendering across live updates.
    // JSON preserves line endings and control characters through the HTML parser.
    return '<span class="error-preview" data-error-message="' + escape(JSON.stringify(message)) + '">'
      + '<span class="error-preview-text">' + escape(short).replaceAll('\r', '&#13;') + '</span>'
      + '<button type="button" class="zk-icon-btn" data-error-action="copy" title="Copy full error" aria-label="Copy full error">'
      + '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><rect x="8" y="8" width="13" height="13" rx="2"/><path d="M15 5V4a1 1 0 0 0-1-1H4a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h1"/></svg></button>'
      + (short !== message ? '<button type="button" class="error-view" data-error-action="view" aria-label="View full error">View</button>' : '')
      + '</span>';
  }

  function append(node, value) {
    if (value) node.insertAdjacentHTML('beforeend', html(value));
  }

  function init(doc, win) {
    const dialog = doc.getElementById('error-dialog');
    const text = doc.getElementById('error-full');
    const notice = doc.getElementById('error-copy-notice');
    let timer;
    function show(message, blocked) {
      text.value = message;
      doc.getElementById('error-copy-help').hidden = !blocked;
      dialog.showModal();
      text.focus();
      if (blocked) text.select();
    }
    dialog.addEventListener('close', () => { text.value = ''; });

    // Handle nested buttons before the selectable table rows see these events.
    doc.addEventListener('keydown', event => {
      if ((event.key === 'Enter' || event.key === ' ') && event.target.closest('[data-error-action]')) {
        event.stopPropagation();
      }
    }, true);
    doc.addEventListener('click', async event => {
      const button = event.target.closest('[data-error-action]');
      if (!button) return;
      event.stopPropagation();
      const message = JSON.parse(button.closest('[data-error-message]').dataset.errorMessage);
      if (button.dataset.errorAction === 'view') return show(message, false);
      try {
        await win.navigator.clipboard.writeText(message);
      } catch {
        show(message, true);
        return;
      }
      notice.textContent = 'Full error copied';
      win.clearTimeout(timer);
      timer = win.setTimeout(() => { notice.textContent = ''; }, 2000);
    }, true);
  }

  if (typeof module !== 'undefined' && module.exports) module.exports = {html, append, init, preview};
  else {
    window.DmdLastError = {html, append};
    init(document, window);
  }
})();
