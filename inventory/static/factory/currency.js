(() => {
  'use strict';
  const bar = document.querySelector('#jbr-fx');
  if (!bar) return;
  const select = bar.querySelector('select');
  const status = bar.querySelector('[role=status]');
  const content = bar.closest('.wrap');
  if (!content) return;
  const storageKey = 'factory-display-currency';
  let snapshot, receivedAt = 0, loading, queued = false;
  try {
    const saved = sessionStorage.getItem(storageKey);
    if ([...select.options].some(option => option.value === saved)) select.value = saved;
  } catch (_) {}

  const format = new Intl.NumberFormat('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 4});
  const update = () => {
    const amounts = content.querySelectorAll('[data-cny]');
    bar.hidden = !amounts.length;
    if (!amounts.length) return;
    const code = select.value;
    if (code !== 'CNY' && !loading && Date.now() - receivedAt >= 15 * 60 * 1000) {
      loading = fetch(bar.dataset.url, {headers: {'Accept': 'application/json'}})
        .then(response => {
          if (!response.ok) throw new Error('FX unavailable');
          return response.json();
        }).then(data => { snapshot = data; }).catch(() => { snapshot = null; })
        .finally(() => { receivedAt = Date.now(); loading = null; update(); });
    }
    const quote = code === 'CNY' ? null : snapshot?.rates?.[code];
    const rate = Number(quote?.rate);
    const usable = quote && Number.isFinite(rate) && rate > 0;
    let hint = '';
    if (code !== 'CNY') {
      if (loading && !quote) hint = '正在获取参考汇率…';
      else if (usable) hint = `1 CNY ≈ ${quote.rate} ${code} · ${quote.date} · ${snapshot.source}${snapshot.stale ? '（缓存）' : ''} · 仅供参考`;
      else hint = !snapshot || snapshot.stale ? '暂时无法获取汇率，显示人民币' : `暂无 ${code} 报价，显示人民币`;
    }
    if (status.textContent !== hint) status.textContent = hint;
    for (const element of amounts) {
      let converted = element.querySelector('.jbr-fx-value');
      const original = Number(element.dataset.cny);
      if (!usable || !Number.isFinite(original)) {
        if (converted) converted.remove();
        continue;
      }
      const value = ` ≈ ${code} ${format.format(original * rate)}`;
      if (!converted) {
        converted = document.createElement('span');
        converted.className = 'jbr-fx-value no-print';
        element.append(converted);
      }
      if (converted.textContent !== value) converted.textContent = value;
    }
  };
  const schedule = () => {
    if (queued) return;
    queued = true;
    requestAnimationFrame(() => { queued = false; update(); });
  };
  select.addEventListener('change', () => {
    try { sessionStorage.setItem(storageKey, select.value); } catch (_) {}
    update();
  });
  new MutationObserver(schedule).observe(content, {childList: true, subtree: true});
  window.setInterval(() => { if (!document.hidden && !bar.hidden && select.value !== 'CNY') update(); }, 60_000);
  update();
})();
