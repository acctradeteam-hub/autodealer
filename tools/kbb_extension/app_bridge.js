/* Окно программы (127.0.0.1:8765) ↔ расширение: ссылки окна открываются соседней вкладкой в фоне —
   вы остаётесь в окне программы.
   Окно каждые несколько секунд спрашивает «ping»; отвечает только живая связь. После обновления расширения (⟳)
   старая связь в открытом окне «мёртвая» (chrome.runtime недоступен) и молчит, а новая (её подключает фон
   расширения) отвечает и открывает вкладки. Нет ответа — окно открывает ссылки само, обычной вкладкой. */
(function () {
  var alive = function () { try { return !!(chrome.runtime && chrome.runtime.id); } catch (e) { return false; } };
  var mark = function () {
    if (!alive()) { return; }
    document.documentElement.setAttribute('data-la-ext', '1');
    document.documentElement.setAttribute('data-la-ext-v', chrome.runtime.getManifest().version);
    window.dispatchEvent(new Event('la-ext'));
  };
  mark();
  window.addEventListener('message', function (e) {
    if (e.source !== window || !e.data || e.data.source !== 'lot-analyzer' || !alive()) { return; }
    if (e.data.type === 'ping') {
      window.postMessage({ source: 'lot-analyzer-ext', type: 'pong', v: chrome.runtime.getManifest().version }, '*');
      return;
    }
    /* Автосбор CarMax: состояние для окна и кнопка «Собрать сейчас». */
    if (e.data.type === 'auto-status' || e.data.type === 'auto-run' || e.data.type === 'join-status' || e.data.type === 'join-run' || e.data.type === 'join-enable' ||
        e.data.type === 'kbbweek-run' || e.data.type === 'kbbweek-status' || e.data.type === 'cm-retry' || e.data.type === 'cm-gate-status') {
      try {
        chrome.runtime.sendMessage({ type: e.data.type, which: String(e.data.which || ''), on: !!e.data.on }, function (a) {
          void chrome.runtime.lastError;
          window.postMessage({ source: 'lot-analyzer-ext', type: e.data.type, answer: a || null }, '*');
        });
      } catch (err) { /* связь умерла */ }
      return;
    }
    /* «📄 Carfax» у машины: заказ на vin-reports-pro.com (вкладка в фоне), отчёт — в программу. */
    if (e.data.type === 'carfax-order') {
      try { chrome.runtime.sendMessage({ type: 'carfax-order', vin: String(e.data.vin || '') }); } catch (err) { /* связь умерла */ }
      return;
    }
    /* «🤖 Muse сам»: задание в программе — расширение берёт его сразу (muse_auto.js), не дожидаясь минуты. */
    if (e.data.type === 'agent-tick') {
      var aid = String(e.data.id || '');
      if (aid && document.documentElement.getAttribute('data-la-done') === aid) { return; }
      if (aid) { document.documentElement.setAttribute('data-la-done', aid); }
      try { chrome.runtime.sendMessage({ type: 'agent-tick' }); } catch (err) { /* связь умерла — возьмёт по будильнику */ }
      return;
    }
    /* «🔑 Открыть Carfax»: показать вкладку входа Carfax (войти можете только вы). */
    if (e.data.type === 'carfax-login') {
      var lid = String(e.data.id || '');
      if (lid && document.documentElement.getAttribute('data-la-done') === lid) { return; }
      if (lid) { document.documentElement.setAttribute('data-la-done', lid); }
      try { chrome.runtime.sendMessage({ type: 'carfax-login' }); } catch (err) { /* связь умерла */ }
      return;
    }
    /* «✍ Заметки на CarMax фоном»: фон сам откроет карточки лотов и впишет заметки (вкладка в фоне, закроется сама). */
    if (e.data.type === 'notes-bg') {
      var nid = String(e.data.id || '');
      if (nid && document.documentElement.getAttribute('data-la-done') === nid) { return; }
      if (nid) { document.documentElement.setAttribute('data-la-done', nid); }
      try { chrome.runtime.sendMessage({ type: 'notes-bg', why: 'кнопка' }); } catch (err) { /* связь умерла */ }
      return;
    }
    /* «📷 Проверить фото»: фон сам откроет карточки лотов «без фото» на CarMax (вкладка в фоне, закроется сама). */
    if (e.data.type === 'photos-start') {
      /* Две живые связи в одной вкладке — одна проверка: первая отмечает запрос как выполненный. */
      var pid = String(e.data.id || '');
      if (pid && document.documentElement.getAttribute('data-la-done') === pid) { return; }
      if (pid) { document.documentElement.setAttribute('data-la-done', pid); }
      try { chrome.runtime.sendMessage({ type: 'photos-start', why: 'кнопка' }); } catch (err) { /* связь умерла */ }
      return;
    }
    if (e.data.type !== 'open-bg') { return; }
    /* Две живые связи в одной вкладке не должны открыть две вкладки: первая отмечает запрос как выполненный. */
    var id = String(e.data.id || '');
    if (id && document.documentElement.getAttribute('data-la-done') === id) { return; }
    if (id) { document.documentElement.setAttribute('data-la-done', id); }
    try { chrome.runtime.sendMessage({ type: 'open-bg', url: String(e.data.url || ''), cars: String(e.data.cars || '') }); } catch (err) { /* связь умерла — окно откроет само */ }
  });
})();
