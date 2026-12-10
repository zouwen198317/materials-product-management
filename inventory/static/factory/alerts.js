(() => {
  const bar = document.getElementById('jbr-alerts');
  if (!bar || window.self !== window.top) return;
  const text = bar.querySelector('a');
  const popup = document.getElementById('jbr-alert-dialog');
  const csrf = bar.querySelector('input').value;
  const seen = new Set();
  const queue = [];
  let nextCard, stopBar, busy = false;

  function stop() {
    clearInterval(nextCard);
    clearTimeout(stopBar);
    queue.length = 0;
    bar.hidden = true;
  }
  function showNext() {
    if (!queue.length) return stop();
    const notice = queue.shift();
    text.textContent = `${notice.kind}：${notice.title}`;
    text.href = notice.url;
    text.title = text.textContent;
    bar.dataset.important = String(notice.important);
    if (!matchMedia('(prefers-reduced-motion: reduce)').matches) {
      text.animate([{transform: 'translateX(18px)', opacity: 0}, {transform: 'translateX(0)', opacity: 1}], 350);
    }
  }
  async function poll() {
    if (busy || document.hidden) return;
    busy = true;
    try {
      const response = await fetch(bar.dataset.url, {cache: 'no-store', headers: {'X-Requested-With': 'XMLHttpRequest'}});
      if (!response.ok || response.redirected) return;
      const {notices, popup: candidate, message_counts: counts} = await response.json();
      if (counts) {
        document.querySelectorAll('[data-message-count]').forEach(node => {
          const scope = node.closest('[data-message-scope]');
          if (!scope) return;
          const values = scope.dataset.messageScope === 'department'
            ? counts.departments[scope.dataset.messageDepartment]
            : counts.personal;
          node.textContent = `（${values?.[node.dataset.messageCount] ?? 0}）`;
        });
      }
      const fresh = notices.filter(n => !seen.has(n.id));
      fresh.forEach(n => seen.add(n.id));
      if (fresh.length) {
        queue.push(...fresh);
        if (bar.hidden) {
          bar.hidden = false;
          showNext();
          nextCard = setInterval(showNext, 5500);
          stopBar = setTimeout(stop, 45000);
        }
      }
      if (candidate && !popup.open && document.hasFocus() && !document.querySelector('dialog[open]')) {
        const claim = await fetch(`${bar.dataset.url}${candidate}/`, {
          method: 'POST', headers: {'X-CSRFToken': csrf}, cache: 'no-store'
        });
        if (!claim.ok || claim.redirected) return;
        const {message} = await claim.json();
        if (message) {
          popup.querySelector('p').textContent = `${message.kind}：${message.title}`;
          popup.querySelector('a').href = message.url;
          popup.showModal();
        }
      }
    } catch (_) {
      // A temporary connection failure should not interrupt the current work.
    } finally {
      busy = false;
    }
  }
  bar.querySelector('button').addEventListener('click', stop);
  popup.querySelector('button').addEventListener('click', () => popup.close());
  popup.addEventListener('close', () => setTimeout(poll, 750));
  document.addEventListener('visibilitychange', poll);
  poll();
  setInterval(poll, 20000);
})();
