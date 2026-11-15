'use strict';
const el = id => document.getElementById(id);
let current = null;
let busy = false;
const pathId = location.pathname.match(/^\/vtc\/([a-f0-9]{12})\/review$/);
if (pathId) el('did').value = pathId[1];

async function api(path, method = 'GET', body) {
  const headers = {Authorization: `Bearer ${el('token').value}`};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch(path, {method, headers, cache: 'no-store',
    body: body === undefined ? undefined : JSON.stringify(body)});
  let data;
  try { data = await response.json(); }
  catch {
    if (response.ok) throw new Error(`Некорректный ответ сервера (HTTP ${response.status}): ожидается JSON.`);
    data = {};
  }
  if (!response.ok) {
    const error = new Error(data?.detail || data?.error || `HTTP ${response.status}`);
    error.status = response.status;
    error.detail = data?.detail;
    throw error;
  }
  return data;
}

async function load(id, replaceText = true) {
  const card = await api(`/vtc/${encodeURIComponent(id)}`);
  current = card;
  el('did').value = card.id;
  if (replaceText) {
    el('raw').value = card.raw || '';
    el('text').value = card.text || '';
  }
  el('delivery').textContent = Object.entries(card.delivery).map(([k, v]) => `${k}: ${v}`).join('\n') +
    `\nTelegram: подтверждено частей ${card.telegram.sent}` +
    (card.telegram.uncertain ? ', исход следующей части неизвестен' : '');
  el('editor').hidden = false;
}

async function act(action) {
  if (busy) return;
  busy = true;
  document.querySelectorAll('button').forEach(button => { button.disabled = true; });
  el('status').textContent = 'Выполняется…';
  try { await action(); }
  catch (error) { el('status').textContent = error.message; }
  finally {
    busy = false;
    document.querySelectorAll('button').forEach(button => { button.disabled = false; });
  }
}

el('open').addEventListener('submit', event => {
  event.preventDefault();
  act(async () => { await load(el('did').value); el('status').textContent = 'Диктовка открыта.'; });
});

async function revise(field, targets = '') {
  const reply = await api(`/vtc/${current.id}/revise?to=${encodeURIComponent(targets)}`, 'POST',
    {[field]: el(field).value});
  await load(reply.id);
}

el('rewrite').addEventListener('click', () => act(async () => {
  await revise('raw'); el('status').textContent = 'Новая версия готова к проверке. Доставка не запущена.';
}));
el('save').addEventListener('click', () => act(async () => {
  await revise('text'); el('status').textContent = 'Новая версия сохранена. Доставка не запущена.';
}));
el('send').addEventListener('click', () => act(async () => {
  const targets = Array.from(document.querySelectorAll('[name=target]:checked'), node => node.value).join(',');
  if (!targets) throw new Error('Выберите хотя бы одно назначение.');
  await revise('text', targets); el('status').textContent = 'Доставка запущена.';
}));
el('refresh').addEventListener('click', () => act(async () => {
  await load(current.id, false); el('status').textContent = 'Статус обновлён.';
}));
el('resend').addEventListener('click', () => act(async () => {
  try { await api(`/vtc/${current.id}/resend`, 'POST'); }
  catch (error) {
    if (error.status !== 409 || !String(error.detail).includes('confirm_uncertain')) throw error;
    if (!confirm('Ответ прошлой доставки потерян. Повтор может создать дубли. Дослать?')) {
      el('status').textContent = 'Досылка отменена.';
      return;
    }
    await api(`/vtc/${current.id}/resend?confirm_uncertain=1`, 'POST');
  }
  await load(current.id, false); el('status').textContent = 'Запрос досылки выполнен.';
}));
