/* Copy editable fields into a new form. Saving stays with its original editor. */
(() => {
  'use strict';

  function element(tag, text, css) {
    const el = document.createElement(tag);
    if (text) el.textContent = text;
    if (css) el.className = css;
    return el;
  }

  function endpoint(button, params) {
    const url = new URL(button.dataset.recordReuse, location.origin);
    if (button.dataset.reuseScope) {
      const scope = button.closest('form').elements.namedItem('line_type')?.value || button.dataset.reuseScope;
      url.searchParams.set('scope', scope);
    }
    Object.entries(params).forEach(([key, value]) => url.searchParams.set(key, value));
    return url;
  }

  async function fetchData(url, signal) {
    const response = await fetch(url, {signal, headers: {'Accept': 'application/json'}});
    if (!response.ok || response.redirected) {
      throw new Error(response.status === 403 ? '没有查看或带入该记录的权限。' : '无法读取记录，请刷新后重试。');
    }
    return response.json();
  }

  function setField(container, name, value, unavailable) {
    const input = [...container.querySelectorAll('input, select, textarea')].find(field => field.name === name);
    if (!input || input.disabled || input.readOnly || input.type === 'hidden') return;
    if (input instanceof HTMLSelectElement && value && ![...input.options].some(option => option.value === value)) {
      input.selectedIndex = [...input.options].findIndex(option => option.value === '');
      unavailable.add(input.labels?.[0]?.textContent.trim() || '选项');
    } else if (input.type === 'checkbox') {
      input.checked = value === 'True';
    } else {
      input.value = value;
    }
    input.dispatchEvent(new Event('change', {bubbles: true}));
    input.dispatchEvent(new Event('input', {bubbles: true}));
  }

  function apply(form, data, appendPrefix) {
    const prefix = appendPrefix || 'lines';
    let startIndex = 0;
    let rows = data.lines;
    const unavailable = new Set();
    let lineContainer;
    let lineTemplate;
    let total;
    if (data.lines !== null) {
      lineContainer = form.querySelector('[data-reuse-lines]');
      lineTemplate = form.querySelector('template[data-reuse-line]');
      total = form.elements.namedItem(`${prefix}-TOTAL_FORMS`);
      const initial = form.elements.namedItem(`${prefix}-INITIAL_FORMS`);
      const maximum = Number(form.elements.namedItem(`${prefix}-MAX_NUM_FORMS`)?.value || 1000);
      if (!lineContainer || !lineTemplate || !total || (!appendPrefix && initial?.value !== '0')) {
        throw new Error('当前明细已有业务关联，请打开独立新建页带入。');
      }
      if (appendPrefix) {
        startIndex = Number(total.value);
        const existing = new Set([...lineContainer.querySelectorAll('tr')]
          .filter(row => !row.querySelector('[name$="-DELETE"]:checked'))
          .map(row => row.querySelector('select[name$="-component"]')?.value));
        rows = rows.filter(row => !existing.has(row.component));
        if (!rows.length) return '这份配方的原料已在当前表单中。';
      } else if (!rows.length) {
        rows = [{}];
      }
      if (data.lines_truncated || startIndex + rows.length > maximum) {
        throw new Error('原单据明细超过该表单允许的行数，请分单填写。');
      }
    }
    for (const [name, value] of Object.entries(data.fields)) setField(form, name, value, unavailable);
    if (data.fields.supplier) setField(form, 'supplier_new', '', unavailable);
    if (data.lines !== null) {
      if (!appendPrefix) lineContainer.replaceChildren();
      total.value = startIndex + rows.length;
      rows.forEach((values, offset) => {
        const index = startIndex + offset;
        const template = element('template');
        template.innerHTML = lineTemplate.innerHTML.replaceAll('__prefix__', index);
        const row = template.content.firstElementChild;
        lineContainer.append(template.content);
        for (const [name, value] of Object.entries(values)) setField(row, `${prefix}-${index}-${name}`, value, unavailable);
      });
      document.dispatchEvent(new CustomEvent('jbr-line-added'));
      // Recompute totals even when the selected source has no lines.
      lineContainer.dispatchEvent(new Event('change', {bubbles: true}));
    }
    return unavailable.size ? `已带入 ${data.label}。部分选项当前不可用，请重新选择。` : `已带入 ${data.label}，核对后保存。`;
  }

  function picker(button) {
    const form = button.closest('form');
    if (!form) return;
    const popup = element('dialog', '', 'jbr-dialog');
    const header = element('div', '', 'jbr-dialog-header');
    const title = element('h2', '从已有记录带入');
    const close = element('button', '关闭', 'btn btn-ghost');
    close.type = 'button';
    close.onclick = () => popup.close();
    header.append(title, close);
    const filter = element('input');
    filter.type = 'search';
    filter.maxLength = 150;
    filter.placeholder = '搜索名称、编码、规格或单号';
    filter.setAttribute('aria-label', filter.placeholder);
    filter.style.width = '100%';
    const status = element('p', '', 'muted');
    status.role = 'status';
    const results = element('div');
    results.style.cssText = 'display:grid;gap:6px;max-height:50vh;overflow:auto';
    popup.append(header, filter, status, results);
    popup.setAttribute('aria-label', title.textContent);
    document.body.append(popup);
    popup.showModal();
    filter.focus();

    let request;
    let timer;
    let applying = false;
    popup.addEventListener('close', () => {
      clearTimeout(timer);
      request?.abort();
      popup.remove();
    });

    async function search() {
      request?.abort();
      request = new AbortController();
      const signal = request.signal;
      status.textContent = '正在查询…';
      results.replaceChildren();
      try {
        const data = await fetchData(endpoint(button, {q: filter.value}), signal);
        if (signal.aborted) return;
        status.textContent = !data.results.length ? '没有找到可带入的记录。' :
          data.more ? '仅显示前 30 条，请缩小搜索范围。' : '请选择一条记录。';
        for (const result of data.results) {
          const option = element('button', result.label, 'btn btn-ghost');
          option.style.cssText = 'justify-content:flex-start;text-align:left;white-space:normal';
          option.type = 'button';
          option.onclick = async () => {
            const action = button.dataset.reuseAppend ? '将追加当前表单中没有的原料。' : '将替换对应字段和明细。';
            if (applying || !window.confirm(`带入「${result.label}」？${action}核对后保存。`)) return;
            applying = true;
            filter.disabled = true;
            try {
              const selected = await fetchData(endpoint(button, {id: result.id}), signal);
              if (signal.aborted) return;
              const feedback = apply(form, selected, button.dataset.reuseAppend);
              button.parentNode.querySelector('[data-reuse-status]').textContent = feedback;
              popup.close();
            } catch (error) {
              if (error.name !== 'AbortError') status.textContent = error.message;
            } finally {
              applying = false;
              filter.disabled = false;
            }
          };
          results.append(option);
        }
      } catch (error) {
        if (error.name !== 'AbortError') status.textContent = error.message;
      }
    }
    filter.addEventListener('input', () => {
      clearTimeout(timer);
      request?.abort();
      results.replaceChildren();
      timer = setTimeout(search, 200);
    });
    search();
  }

  document.addEventListener('click', event => {
    const button = event.target.closest('[data-record-reuse]');
    if (button) picker(button);
  });
})();
