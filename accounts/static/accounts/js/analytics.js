/* No analytics SDK, cookies or hits are sent to Yandex before opt-in. */
(() => {
  const dataNode = document.getElementById('gg-metrika-data');
  const banner = document.getElementById('gg-analytics-choice');
  if (!dataNode || !banner) return;
  let data;
  try { data = JSON.parse(dataNode.textContent); } catch (_) { return; }
  const cookie = 'gg_analytics';
  const accepted = 'accepted-v1';
  let started = false;
  const readChoice = () => document.cookie.split('; ').find(x => x.startsWith(cookie + '='))?.split('=')[1];
  const storeChoice = value => {
    document.cookie = `${cookie}=${value}; Path=/; Max-Age=15552000; SameSite=Lax${location.protocol === 'https:' ? '; Secure' : ''}`;
  };
  const start = () => {
    if (started || readChoice() !== accepted) return;
    started = true;
    // Queue immediately; slow/ad-blocked analytics must never block the UI.
    window.ym = window.ym || function () { (window.ym.a = window.ym.a || []).push(arguments); };
    window.ym.l = Number(new Date());
    window.ym(data.counter, 'init', {
      defer: true, ssr: true, webvisor: false, clickmap: false,
      trackLinks: false, accurateTrackBounce: true
    });
    // Explicit pageview avoids leaking IDs/query values or a personal page title.
    window.ym(data.counter, 'hit', data.url, {
      title: 'GoGlobal — ' + data.page,
      referrer: 'https://goglobal-edu.ru/analytics/',
      params: { role: data.role, page: data.page, language: data.language }
    });
    for (const event of data.events) {
      window.ym(data.counter, 'reachGoal', event.goal, { ...event.params, role: event.role });
    }
    const script = document.createElement('script');
    script.async = true;
    script.src = `https://mc.yandex.ru/metrika/tag.js?id=${data.counter}`;
    document.head.appendChild(script);
  };
  banner.querySelector('[data-analytics-accept]').addEventListener('click', () => {
    storeChoice(accepted);
    banner.hidden = true;
    start();
  });
  banner.querySelector('[data-analytics-decline]').addEventListener('click', () => {
    const wasRunning = started;
    storeChoice('declined-v1');
    banner.hidden = true;
    if (wasRunning) {
      try { window.ym(data.counter, 'destruct'); } catch (_) { /* no UI interruption */ }
      // A new document prevents an already loaded SDK from continuing.
      location.reload();
    }
  });
  document.getElementById('gg-analytics-preferences').addEventListener('click', () => {
    banner.hidden = false;
    banner.querySelector('[data-analytics-accept]').focus();
  });
  if (readChoice() === accepted) start();
  else if (readChoice() !== 'declined-v1') banner.hidden = false;
})();
