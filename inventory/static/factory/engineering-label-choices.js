(() => {
  'use strict';
  const form = document.querySelector('[data-label-editor]');
  const dialog = document.querySelector('[data-label-picker]');
  if (!form || !dialog || typeof dialog.showModal !== 'function') return;

  const title = dialog.querySelector('h3');
  const source = dialog.querySelector('[data-picker-source]');
  const kind = source.querySelector('select');
  const search = dialog.querySelector('input');
  const status = dialog.querySelector('[data-picker-status]');
  const results = dialog.querySelector('[data-picker-results]');
  let field = '';
  let opener;
  let timer;
  let pending;

  function stopSearch() {
    window.clearTimeout(timer);
    if (pending) pending.abort();
  }

  function choose(option) {
    const values = option.fill || { [field]: option.value };
    for (const [name, value] of Object.entries(values)) {
      const input = form.elements.namedItem(name);
      if (input) input.value = value;
    }
    dialog.close();
  }

  async function lookup() {
    const request = new AbortController();
    pending = request;
    const query = new URLSearchParams({ field, kind: kind.value, q: search.value.trim() });
    try {
      const response = await fetch(`${form.dataset.choiceUrl}?${query}`, {
        headers: { Accept: 'application/json' }, signal: request.signal,
      });
      if (!response.ok) throw new Error('Catalog lookup failed');
      const { options, more } = await response.json();
      if (request.signal.aborted || !dialog.open) return;
      status.textContent = !options.length ? '没有匹配项，可关闭后手填。' : (more ? '显示前 30 项，请缩小搜索范围。' : '');
      results.replaceChildren(...options.map(option => {
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = option.value;
        if (option.description) {
          const caption = document.createElement('small');
          caption.textContent = option.description;
          button.append(caption);
        }
        button.addEventListener('click', () => choose(option));
        return button;
      }));
    } catch (error) {
      if (!request.signal.aborted) status.textContent = '暂时无法读取档案，请重新搜索或手填。';
    }
  }

  function schedule(delay = 0) {
    stopSearch();
    results.replaceChildren();
    status.textContent = '正在查询…';
    timer = window.setTimeout(lookup, delay);
  }

  for (const button of form.querySelectorAll('[data-label-choice]')) {
    button.hidden = false;
    button.addEventListener('click', () => {
      field = button.dataset.labelChoice;
      opener = button;
      source.hidden = ['customer', 'supplier'].includes(field);
      title.textContent = button.dataset.choiceTitle;
      search.value = '';
      dialog.showModal();
      schedule();
    });
  }
  search.addEventListener('input', event => { if (!event.isComposing) schedule(180); });
  search.addEventListener('compositionend', () => schedule(180));
  kind.addEventListener('change', () => schedule());
  dialog.querySelector('[data-picker-close]').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => { stopSearch(); opener.focus(); });
})();
