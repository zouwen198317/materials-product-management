(() => {
  'use strict';
  const form = document.querySelector('.jbr-search-form');
  if (!form || window !== window.top) return;
  const input = form.elements.q;
  const popover = document.getElementById('jbr-search-suggestions');
  const status = document.getElementById('jbr-search-status');
  let timer, pending;

  function close() {
    clearTimeout(timer);
    pending?.abort();
    pending = null;
    popover.hidden = true;
    popover.replaceChildren();
    status.textContent = '';
  }

  function element(tag, text, cls) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }

  function group(title, matches) {
    if (!matches.length) return;
    const list = element('ul', '', 'jbr-search-links');
    matches.forEach(match => {
      const row = element('li');
      const link = element('a');
      link.href = match.url;
      link.append(element('strong', match.title),
        element('span', [match.type, match.detail].filter(Boolean).join(' · '),
          match.pending ? 'jbr-search-meta internal-red' : 'jbr-search-meta'));
      row.append(link);
      list.append(row);
    });
    popover.append(element('h2', title, 'jbr-search-group'), list);
  }

  function schedule() {
    close();
    const q = input.value.trim();
    if (!q || document.activeElement !== input) return;
    timer = setTimeout(async () => {
      const controller = new AbortController();
      pending = controller;
      const params = new URLSearchParams({q});
      try {
        const response = await fetch(`${form.dataset.suggest}?${params}`, {
          signal: controller.signal, headers: {Accept: 'application/json'},
        });
        if (!response.ok) throw new Error('Search request failed');
        const data = await response.json();
        if (pending !== controller || input.value.trim() !== q) return;
        const messages = data.notices || [];
        group('页面入口与新建表单', data.entries);
        group('通知与签核', messages);
        group('业务记录', data.records);
        const count = data.entries.length + data.records.length + messages.length;
        if (!count) popover.append(element('p', '没有匹配结果', 'jbr-search-group'));
        const more = element('a', '查看搜索结果', 'jbr-search-more');
        more.href = `${form.action}?${params}`;
        popover.append(more);
        popover.hidden = false;
        status.textContent = count ? `找到 ${count} 条建议` : '没有匹配结果';
      } catch (error) {
        if (error.name !== 'AbortError' && pending === controller) status.textContent = '即时搜索暂不可用';
      }
    }, 220);
  }

  input.addEventListener('input', event => { if (!event.isComposing) schedule(); });
  input.addEventListener('compositionend', schedule);
  input.addEventListener('focus', () => { if (popover.hidden) schedule(); });
  form.addEventListener('submit', event => {
    input.value = input.value.trim();
    if (!input.value) event.preventDefault();
    close();
  });
  form.addEventListener('focusout', event => { if (!form.contains(event.relatedTarget)) close(); });
  document.addEventListener('pointerdown', event => { if (!form.contains(event.target)) close(); });
  form.addEventListener('keydown', event => {
    if (event.isComposing) return;
    if (event.key === 'Escape' && !popover.hidden) {
      event.preventDefault();
      input.focus();
      close();
    }
    if (popover.hidden || !['ArrowDown', 'ArrowUp'].includes(event.key)) return;
    const links = Array.from(popover.querySelectorAll('a'));
    const index = links.indexOf(document.activeElement);
    const next = index + (event.key === 'ArrowDown' ? 1 : -1);
    event.preventDefault();
    if (next < 0) input.focus();
    else links[Math.min(next, links.length - 1)]?.focus();
  });
  document.addEventListener('keydown', event => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k' && !document.querySelector('dialog[open]')) {
      event.preventDefault();
      input.focus();
      input.select();
    }
  });
})();
