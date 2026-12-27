/* Доступ к CarMax — один «замок» на все фоновые задачи (27.12).
   Нет доступа к carmaxauctions.com (просит войти, «Access denied», аккаунт закрыт) — после ПЕРВОЙ неудачи
   автосбор площадок, заметки фоном, проверка фото и запись торгов больше сами на CarMax не ходят: окна и вкладки
   не появляются снова и снова. В окне программы висит плашка «🔒 Нет доступа к CarMax» с кнопкой
   «🔄 Попробовать снова» — она снимает замок; снимает его и любая кнопка этих задач в окне программы
   («Собрать», «✍ записать сейчас», «📷 Проверить фото», «▶ Запустить сейчас»). Не вышло снова — замок опять. */
var CM_GATE_KEY = 'cm-gate';
var CM_GATE_APP = 'http://127.0.0.1:8765';
/* Признаки страницы «нет доступа» (заголовок и начало текста страницы). */
var CM_GATE_DENIED = /access denied|forbidden|not authori[sz]ed|unauthori[sz]ed|you (?:do not|don't) have (?:access|permission)|request (?:was )?blocked|account (?:is )?(?:locked|suspended|inactive|disabled|pending)|membership (?:is )?(?:inactive|expired)|sign in to continue|please (?:sign|log) in/i;

function cmGateGet(cb) {
  chrome.storage.local.get(CM_GATE_KEY, function (got) { cb((got || {})[CM_GATE_KEY] || null); });
}

function cmGateReport(gate) {
  fetch(CM_GATE_APP + '/api/carmax_access', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-LA': '1' },
    body: JSON.stringify(gate ? { blocked: true, at: gate.at, job: gate.job, why: gate.why, url: gate.url || '', title: gate.title || '' } : { blocked: false, at: Date.now() }) })
    .catch(function () {});
}

/* Закрыть доступ: job — какая задача упёрлась («автосбор», «заметки», «фото», «запись торгов»), info — что показал CarMax. */
function cmGateBlock(job, info) {
  info = info || {};
  cmGateGet(function (old) {
    var gate = old || { at: Date.now(), job: job, why: String(info.why || 'нет доступа').slice(0, 200), url: String(info.url || '').slice(0, 300),
                        title: String(info.title || '').slice(0, 200) };
    chrome.storage.local.set({ [CM_GATE_KEY]: gate });
    cmGateReport(gate);
  });
}

function cmGateClear(cb) {
  chrome.storage.local.remove(CM_GATE_KEY, function () { cmGateReport(null); if (cb) { cb(); } });
}

/* Фоновой задаче можно на CarMax? manual — кнопка в окне программы: замок снимается, пробуем ещё раз. */
function cmGateAllow(manual, cb) {
  if (manual) { cmGateClear(function () { cb(true); }); return; }
  cmGateGet(function (gate) { cb(!gate); });
}

chrome.runtime.onMessage.addListener(function (msg, sender, reply) {
  if (!msg) { return false; }
  if (msg.type === 'cm-gate-status') { cmGateGet(function (gate) { reply({ gate: gate }); }); return true; }
  if (msg.type === 'cm-retry') { cmGateClear(function () { reply({ ok: true }); }); return true; }
  return false;
});
/* Программу перезапустили — пусть снова знает, что доступа нет. */
chrome.runtime.onStartup.addListener(function () { cmGateGet(function (gate) { if (gate) { cmGateReport(gate); } }); });
