(() => {
  'use strict';
  const form = document.querySelector('.internal-compose');
  const input = form?.querySelector('[data-message-files]');
  if (!input || typeof DataTransfer !== 'function') return;
  const limits = document.getElementById('message-file-limits');
  const list = form.querySelector('[data-file-list]');
  const status = form.querySelector('[data-file-status]');
  const allowed = new Set(input.accept.split(','));
  const maxBytes = Number(limits.dataset.mb) * 1024 * 1024;
  const maxCount = Number(limits.dataset.limit);
  let files = [];

  function display(errors = []) {
    const data = new DataTransfer();
    list.replaceChildren();
    files.forEach((file, index) => {
      data.items.add(file);
      const row = document.createElement('li');
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'btn btn-ghost btn-sm';
      remove.textContent = '移除';
      remove.setAttribute('aria-label', `移除 ${file.name}`);
      remove.addEventListener('click', () => {
        files.splice(index, 1);
        display();
        (list.querySelectorAll('button')[index] || input).focus();
      });
      row.append(`${file.name} (${Math.ceil(file.size / 1024)} KB) `, remove);
      list.append(row);
    });
    input.files = data.files;
    status.hidden = !errors.length;
    status.textContent = errors.join('；');
  }

  function add(incoming) {
    const errors = [];
    let bytes = files.reduce((total, file) => total + file.size, 0);
    incoming.forEach(file => {
      if (files.some(saved => saved.name === file.name && saved.size === file.size && saved.lastModified === file.lastModified)) return;
      const suffix = file.name.match(/\.[^.]+$/)?.[0].toLowerCase();
      if (!file.size || !allowed.has(suffix)) errors.push(`「${file.name}」为空或格式不支持`);
      else if (files.length >= maxCount) errors.push(`最多 ${maxCount} 个附件`);
      else if (bytes + file.size > maxBytes) errors.push(`附件合计不能超过 ${limits.dataset.mb} MB`);
      else { files.push(file); bytes += file.size; }
    });
    display([...new Set(errors)]);
    return files.length;
  }

  input.addEventListener('change', () => add(Array.from(input.files)));
  form.addEventListener('paste', event => {
    const clipboard = event.clipboardData;
    const fromItems = Array.from(clipboard?.items || []).filter(item => item.kind === 'file')
      .map(item => item.getAsFile()).filter(Boolean);
    const incoming = fromItems.length ? fromItems : Array.from(clipboard?.files || []);
    if (!incoming.length) return;
    add(incoming);
    if (!clipboard.getData('text/plain')) event.preventDefault();
  });
})();
