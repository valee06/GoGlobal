/* Presentation only: no network requests, submissions or changes to task state. */
(() => {
  const links = [...document.querySelectorAll('[data-curator-toggle]')];
  const setExpanded = (link, expanded) => {
    const row = document.getElementById(link.getAttribute('aria-controls'));
    if (!row) return;
    row.hidden = !expanded;
    link.setAttribute('aria-expanded', String(expanded));
    row.classList.toggle('is-open', expanded);
  };
  links.forEach(link => {
    const row = document.getElementById(link.getAttribute('aria-controls'));
    if (!row) return;
    const selected = window.location.hash === `#${row.id}` || row.querySelector('.errorlist, .form-alert');
    setExpanded(link, Boolean(selected));
    link.addEventListener('click', event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      setExpanded(link, link.getAttribute('aria-expanded') !== 'true');
    });
  });
  const bell = document.querySelector('.curator-bell');
  if (bell) {
    document.addEventListener('click', event => {
      if (!bell.contains(event.target)) bell.open = false;
    });
    bell.addEventListener('keydown', event => {
      if (event.key === 'Escape' && bell.open) {
        bell.open = false;
        bell.querySelector('summary').focus();
      }
    });
  }
})();
