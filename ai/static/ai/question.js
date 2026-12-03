(() => {
  document.querySelectorAll('[data-ai-form]').forEach((form) => {
    const button = form.querySelector('[data-ai-submit]');
    const notice = form.querySelector('[data-ai-wait]');
    if (!button || !notice) return;
    const label = button.textContent;
    let pending = false;
    form.addEventListener('submit', (event) => {
      if (event.defaultPrevented) return;
      if (pending) { event.preventDefault(); return; }
      pending = true;
      button.disabled = true;
      button.textContent = button.dataset.waitLabel;
      form.setAttribute('aria-busy', 'true');
      notice.hidden = false;
    });
    window.addEventListener('pageshow', () => {
      pending = false;
      button.disabled = false;
      button.textContent = label;
      form.removeAttribute('aria-busy');
      notice.hidden = true;
    });
  });
})();
