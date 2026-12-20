'use strict';
const el = id => document.getElementById(id);
const isId = value => /^[a-f0-9]{12}$/.test(value);
const targetLabels = {clipboard: 'буфер обмена', telegram: 'Telegram', journal: 'журнал'};
const stateLabels = {
  draft: 'черновик', processing: 'обработка', pending: 'доставка',
  failed: 'сбой', uncertain: 'исход неизвестен', delivered: 'доставлено'
};
let current = null;
let cardToken = null;
let pendingRead = null;
let busy = false;
let recentCards = [];
let pendingRecentCards = null;
let recentRequest = 0;
const pendingPosts = new Map();

async function api(path, method = 'GET', body, key) {
  const headers = {Authorization: `Bearer ${el('token').value}`};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (key) headers['Idempotency-Key'] = key;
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
    error.id = data?.id;
    error.stage = data?.stage;
    throw error;
  }
  return data;
}

function status(message) {
  el('status').textContent = message;
}

function activeId() {
  return pendingRead?.id ?? current?.id;
}

function matchesActive() {
  return cardToken === el('token').value && activeId() === el('did').value;
}

function canEdit() {
  return !busy && current !== null && !pendingRead && matchesActive();
}

function dirty(field) {
  return current !== null && el(field).value !== (current[field] ?? '');
}

function resendTargets() {
  return current?.resend?.targets ?? [];
}

function updateControls() {
  const editing = canEdit();
  for (const id of ['raw', 'text']) el(id).readOnly = !editing;
  for (const id of ['rewrite', 'save', 'send', 'baseline', 'alternate-mode']) el(id).disabled = !editing;
  el('alternate').disabled = !editing || !current.raw;
  el('resend').disabled = !editing || !resendTargets().length;
  el('refresh').disabled = busy || !matchesActive();
  for (const id of ['open-card', 'recent-card', 'versions', 'recent-load']) el(id).disabled = busy;
  for (const id of ['token', 'did']) el(id).readOnly = busy;
  document.querySelectorAll('[name=target]').forEach(node => { node.disabled = !editing; });
  updateDifferenceControls(editing);
}

async function act(action) {
  if (busy) return;
  busy = true;
  updateControls();
  status('Выполняется…');
  try { await action(); }
  catch (error) { status(error.message); }
  finally {
    busy = false;
    if (pendingRecentCards !== null) {
      const cards = pendingRecentCards;
      pendingRecentCards = null;
      showCardLists(cards);
    }
    updateControls();
  }
}

function edit(action) {
  if (canEdit()) return act(action);
}

function showDelivery() {
  const error = pendingRead ? null : current?.error;
  el('stage-error').hidden = !error;
  el('stage-error').textContent = error ? `${error.stage}: ${error.detail}` : '';
  if (pendingRead) {
    el('delivery').textContent = 'Прочитайте состояние созданной версии с помощью «Обновить статус».';
    el('resend-details').hidden = true;
    return;
  }
  const lines = Object.entries(current.delivery).map(([key, result]) => `${targetLabels[key] ?? key}: ${result}`);
  lines.push(`Telegram: подтверждено частей ${current.telegram.sent}${
    current.telegram.uncertain ? ', исход следующей части неизвестен' : ''}`);
  if (!resendTargets().length) lines.push('Доступных назначений для досылки нет.');
  el('delivery').textContent = lines.join('\n');
  el('resend-details').hidden = !resendTargets().length;
  el('resend-targets').textContent = `Назначения: ${resendTargets().map(target => targetLabels[target]).join(', ')}`;
  el('resend-text').textContent = current.delivery_text ?? '';
}

function setAddress(id) {
  el('active-id').textContent = id;
  el('did').value = id;
  history.replaceState(null, '', `/vtc/${id}/review`);
}

function showCard(card, carriedRaw) {
  const changed = current?.id !== card.id;
  current = card;
  cardToken = el('token').value;
  pendingRead = null;
  setAddress(card.id);
  if (changed) clearAlternate();
  el('raw').value = carriedRaw ?? card.raw ?? '';
  el('text').value = card.text ?? '';
  el('editor').hidden = false;
  showDelivery();
  showVersions();
  if (el('comparison').open) compare();
}

function readCard(id) {
  return api(`/vtc/${encodeURIComponent(id)}`);
}

async function recoverRead() {
  const {id, carriedRaw, message} = pendingRead;
  try {
    showCard(await readCard(id), carriedRaw);
    status(message);
  } catch (error) {
    status(`${message} Диктовка ${id}. Не удалось прочитать состояние: ${error.message}`);
  }
}

async function openCard(id) {
  if (!isId(id)) return;
  if (id === pendingRead?.id && matchesActive()) return act(recoverRead);
  if ((dirty('raw') || dirty('text')) &&
      !confirm('При открытии карточки несохранённые правки будут потеряны. Открыть?')) return;
  el('did').value = id;
  return act(async () => {
    showCard(await readCard(id));
    status('Диктовка открыта.');
    void refreshRecent();
  });
}

async function keyedPost(path, body) {
  const signature = JSON.stringify([el('token').value, path, body]);
  let key = pendingPosts.get(signature);
  if (!key) {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    key = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
    pendingPosts.set(signature, key);
  }
  try {
    const reply = await api(path, 'POST', body, key);
    if (!isId(reply?.id)) throw new Error('В ответе сервера отсутствует номер версии.');
    pendingPosts.delete(signature);
    return reply;
  } catch (error) {
    if (isId(error.id) || error.status >= 400 && error.status < 500) pendingPosts.delete(signature);
    throw error;
  }
}

async function revise(field, targets, message) {
  const carriedRaw = field === 'text' && dirty('raw') ? el('raw').value : undefined;
  let id;
  try {
    ({id} = await keyedPost(`/vtc/${current.id}/revise?to=${encodeURIComponent(targets)}`,
      {[field]: el(field).value}));
  } catch (error) {
    if (!isId(error.id)) throw error;
    id = error.id;
    message = `Диктовка ${id}. ${error.stage ? `${error.stage}: ` : ''}${error.message}`;
  }
  pendingRead = {id, carriedRaw, message};
  setAddress(id);
  showDelivery();
  await recoverRead();
  void refreshRecent();
}

async function resend() {
  const previous = resendTargets().join(',');
  current = await readCard(current.id);
  showDelivery();
  const {targets = [], uncertain} = current.resend ?? {};
  if (!targets.length) {
    status('Доступных назначений для досылки нет.');
    return;
  }
  const names = targets.map(target => targetLabels[target]).join(', ');
  if ((uncertain || targets.join(',') !== previous) && !confirm(
    `Дослать сохранённый текст в следующие назначения: ${names}?${uncertain
      ? ' Исход прошлой доставки неизвестен. Возможны дубли.' : ''}`)) {
    status('Досылка отменена.');
    return;
  }
  current = await api(`/vtc/${current.id}/resend${uncertain ? '?confirm_uncertain=1' : ''}`, 'POST');
  showDelivery();
  status('Запрос досылки выполнен.');
  void refreshRecent();
}

function ageLabel(seconds) {
  if (seconds < 60) return `${Math.floor(seconds)} с`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} мин`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} ч`;
  return `${Math.floor(seconds / 86400)} дн`;
}

function cardLabel({id, received, mode, state, expires_in_s}) {
  const expiry = expires_in_s == null ? '' : ` · срок ${ageLabel(expires_in_s)}`;
  return `${id} · ${new Date(received).toLocaleString('ru-RU')} · ${mode} · ${stateLabels[state] ?? state}${expiry}`;
}

function options(id, cards, prompt) {
  const select = el(id);
  const placeholder = document.createElement('option');
  placeholder.value = '';
  placeholder.textContent = prompt;
  select.replaceChildren(placeholder);
  for (const card of cards) {
    const option = document.createElement('option');
    option.value = card.id;
    option.textContent = cardLabel(card);
    select.append(option);
  }
  select.value = '';
}

function showRecent() {
  const filter = el('recent-filter').value;
  const items = recentCards.filter(card => !filter || card.state === filter);
  options('recent-card', items, items.length ? 'Выберите диктовку' : 'Нет диктовок');
}

function showVersions() {
  const here = activeId();
  if (!here) return;
  const relatives = new Map();
  function connect(id, related) {
    if (!relatives.has(id)) relatives.set(id, []);
    relatives.get(id).push(related);
  }
  for (const card of recentCards) {
    if (!card.source) continue;
    connect(card.id, card.source);
    connect(card.source, card.id);
  }
  if (current?.source) {
    connect(current.id, current.source);
    connect(current.source, current.id);
  }
  const family = new Set([here]);
  for (const id of family) {
    for (const related of relatives.get(id) ?? []) family.add(related);
  }
  const versions = recentCards.filter(card => family.has(card.id));
  el('versions-label').hidden = versions.every(card => card.id === here);
  options('versions', versions, 'Выберите версию');
  if (versions.some(card => card.id === here)) el('versions').value = here;
}

function showCardLists(cards) {
  recentCards = cards;
  showRecent();
  showVersions();
}

async function refreshRecent() {
  const request = ++recentRequest;
  el('recent-status').textContent = 'Загрузка списка…';
  const [recents, stats] = await Promise.allSettled([api('/vtc/recent'), api('/vtc/stats')]);
  if (request !== recentRequest) return;
  const notes = [];
  if (recents.status === 'fulfilled' && Array.isArray(recents.value?.items)) {
    if (busy) pendingRecentCards = recents.value.items;
    else showCardLists(recents.value.items);
  } else {
    notes.push(`Список недоступен: ${recents.reason?.message ?? 'некорректный ответ сервера'}.`);
  }
  if (stats.status === 'fulfilled') {
    const {storage, clipboard_queue: queue} = stats.value ?? {};
    if (storage && queue) {
      notes.push(`Хранилище: ${storage.used} из ${storage.max} (${Math.round(storage.fill_ratio * 100)}%).`);
      notes.push(`В очереди буфера: ${queue.size}.`);
      if (queue.oldest_age_s != null) notes.push(`Самая старая запись ждёт ${ageLabel(queue.oldest_age_s)}.`);
    }
  } else {
    notes.push(`Состояние очереди недоступно: ${stats.reason.message}.`);
  }
  el('recent-status').textContent = notes.join(' ');
}

function registerActions() {
  el('open').addEventListener('submit', event => {
    event.preventDefault();
    return openCard(el('did').value);
  });
  el('did').addEventListener('input', updateControls);
  el('token').addEventListener('input', () => {
    recentRequest++;
    pendingRecentCards = null;
    el('recent-status').textContent = '';
    showCardLists([]);
    updateControls();
  });
  el('token').addEventListener('change', () => {
    el('recent').open = true;
    return refreshRecent();
  });
  el('recent-load').addEventListener('click', refreshRecent);
  el('recent-filter').addEventListener('change', showRecent);
  for (const id of ['recent-card', 'versions']) {
    el(id).addEventListener('change', () => openCard(el(id).value));
  }

  el('rewrite').addEventListener('click', () => {
    if (!canEdit() || (dirty('text') &&
      !confirm('Обработка заменит несохранённую правку готового текста. Продолжить?'))) return;
    return edit(() => revise('raw', '', 'Новая версия готова к проверке.'));
  });
  el('save').addEventListener('click', () => edit(() => revise('text', '', 'Новая версия сохранена.')));
  el('send').addEventListener('click', () => edit(async () => {
    const targets = Array.from(document.querySelectorAll('[name=target]:checked'), node => node.value).join(',');
    if (!targets) throw new Error('Выберите хотя бы одно назначение.');
    await revise('text', targets, 'Доставка запущена.');
  }));
  el('refresh').addEventListener('click', () => {
    if (!matchesActive()) return;
    return act(async () => {
      if (pendingRead) return recoverRead();
      current = await readCard(current.id);
      showDelivery();
      status('Статус обновлён.');
      void refreshRecent();
    });
  });
  el('resend').addEventListener('click', () => edit(resend));
}

const tokenPattern = /(?<path>(?:[A-Za-z]:[\\/]|\\\\|https?:\/\/|\.{0,2}\/)[^\s<>"'«»;,!?()]+|[\p{L}_][\p{L}\d_.-]*[\\/][^\s<>"'«»;,!?()]+)|(?<number>[+−-]?\d+(?:[.,:/-]\d+)*)|(?<word>°?[\p{L}_][\p{L}\d_.-]*(?:['’][\p{L}]+)?|[%₽$€£])/gu;
const negation = /^(?:не|ни|нет|без|нельзя|no|not|never|without|.*n['’]t)$/u;
const unit = /^(?:%|[₽$€£]|°?[cfс]|градус(?:а|ов)?|руб(?:ль|ля|лей)?|коп(?:ейка|ейки|еек)?|сек(?:унд[ауы]?)?|мин(?:ут[ауы]?)?|час(?:а|ов)?|дн(?:я|ей)|мс|к?м|метр(?:а|ов)?|с[м]|мм|к?г|килограмм(?:а|ов)?|грамм(?:а|ов)?|м?л|литр(?:а|ов)?|[кмгт][бв](?:ит)?|[kmgt]i?b|ms|sec|min|h|km|mm|cm|kg|mg|m|l|g|s|kbps|mbps)$/u;
const dateWord = /^(?:сегодня|завтра|послезавтра|вчера|позавчера|январ[ья]|феврал[ья]|март[а]?|апрел[ья]|ма[йя]|июн[ья]|июл[ья]|август[а]?|сентябр[ья]|октябр[ья]|ноябр[ья]|декабр[ья])$/u;
let alternate = null;
let differences = [];
let differenceIndex = 0;
let comparedSource = '';
let comparedTarget = '';

function reviewTokens(text) {
  const tokens = [];
  for (const match of text.matchAll(tokenPattern)) {
    const start = match.index;
    const {number, path, word} = match.groups;
    const spelling = word?.replace(/(?<=[\p{L}\d_])[.-]+$/u, '') ?? match[0];
    const end = start + spelling.length;
    const key = path ?? number?.replace('−', '-') ?? spelling.toLowerCase();
    const previous = tokens.at(-1);
    const sensitive = Boolean(number || path || negation.test(key) || dateWord.test(key) || /^[%₽$€£]$/u.test(key) ||
      (previous?.number && unit.test(key) && !text.slice(previous.end, start).trim()));
    tokens.push({key, sensitive, start, end, number});
  }
  return tokens;
}

// Align nearby equal words so a removed "не" can be restored beside its verb.
// Bound the search and anchor a distant edit to any common suffix.
function nextAnchor(left, a, right, b) {
  for (let distance = 1; distance <= 24; distance++) {
    for (let skipLeft = 0; skipLeft <= distance; skipLeft++) {
      const x = a + skipLeft, y = b + distance - skipLeft;
      if (x < left.length && y < right.length && left[x].key === right[y].key) return [x, y];
    }
  }
  let x = left.length, y = right.length;
  while (x > a && y > b && left[x - 1].key === right[y - 1].key) {
    x--;
    y--;
  }
  return [x, y];
}

function fragmentRange(tokens, from, to, includeSpacing) {
  const start = tokens[from]?.start ?? tokens.at(-1)?.end ?? 0;
  if (from === to) return [start, start];
  const end = tokens[to - 1].end;
  if (!includeSpacing) return [start, end];
  if (tokens[to]) return [start, tokens[to].start];
  return [tokens[from - 1]?.end ?? start, end];
}

function semanticDifferences(source, target) {
  if (source === target) return [];
  const left = reviewTokens(source), right = reviewTokens(target);
  const changes = [];
  let a = 0, b = 0;
  while (a < left.length || b < right.length) {
    if (left[a] && right[b] && left[a].key === right[b].key) {
      a++;
      b++;
      continue;
    }
    const [x, y] = nextAnchor(left, a, right, b);
    if (left.slice(a, x).some(t => t.sensitive) || right.slice(b, y).some(t => t.sensitive)) {
      changes.push({before: fragmentRange(left, a, x, b === y), after: fragmentRange(right, b, y, a === x)});
    }
    a = x;
    b = y;
  }
  return changes;
}

function paintExcerpt(id, text, [start, end]) {
  const mark = document.createElement('mark');
  mark.textContent = text.slice(start, end) || '∅';
  const prefix = text.slice(Math.max(start - 48, 0), start);
  const suffix = text.slice(end, end + 48);
  el(id).replaceChildren(document.createTextNode((start > 48 ? '…' : '') + prefix),
    mark, document.createTextNode(suffix + (end + 48 < text.length ? '…' : '')));
}

function updateDifferenceControls(editing = canEdit()) {
  el('previous-difference').disabled = !editing || differenceIndex <= 0;
  el('next-difference').disabled = !editing || differenceIndex + 1 >= differences.length;
  el('restore-fragment').disabled = !editing || !differences.length;
}

function showDifference() {
  const change = differences[differenceIndex];
  el('difference').hidden = !change;
  el('difference-status').textContent = change ? `Изменение ${differenceIndex + 1} из ${differences.length}.`
    : 'Изменения отрицаний, чисел, единиц, дат и путей не найдены.';
  if (change) {
    paintExcerpt('before', comparedSource, change.before);
    paintExcerpt('after', comparedTarget, change.after);
  }
  updateDifferenceControls();
}

function compare(preferredIndex = 0) {
  comparedSource = el('baseline').value === 'alternate' ? alternate.text : el('raw').value;
  comparedTarget = el('text').value;
  differences = semanticDifferences(comparedSource, comparedTarget);
  differenceIndex = Math.max(0, Math.min(preferredIndex, differences.length - 1));
  showDifference();
}

function clearAlternate() {
  alternate = null;
  el('baseline').value = 'raw';
  el('alternate-option').hidden = true;
}

async function generateAlternate() {
  if (dirty('raw')) throw new Error('Сначала сохраните исправления распознавания кнопкой «Исправить распознавание и обработать».');
  const mode = el('alternate-mode').value;
  const path = `/vtc/${current.id}/redo?mode=${encodeURIComponent(mode)}&to=&edit=1`;
  try {
    const version = await keyedPost(path);
    alternate = {id: version.id, text: version.text ?? ''};
  } catch (error) {
    if (isId(error.id)) throw new Error(`Диктовка ${error.id}. ${error.stage ?? 'Обработка'}: ${error.message}`);
    throw error;
  }
  el('alternate-option').textContent = `вариантом ${mode} · ${alternate.id}`;
  el('alternate-option').hidden = false;
  el('baseline').value = 'alternate';
  compare();
  status(`Вариант ${alternate.id} готов к сравнению.`);
  void refreshRecent();
}

function registerComparison() {
  el('comparison').addEventListener('toggle', () => { if (el('comparison').open) compare(); });
  el('baseline').addEventListener('change', () => compare());
  el('alternate').addEventListener('click', () => edit(generateAlternate));
  for (const id of ['raw', 'text']) {
    el(id).addEventListener('input', () => { if (el('comparison').open) compare(differenceIndex); });
  }
  for (const [id, offset] of [['previous-difference', -1], ['next-difference', 1]]) {
    el(id).addEventListener('click', () => {
      const next = differenceIndex + offset;
      if (!canEdit() || next < 0 || next >= differences.length) return;
      differenceIndex = next;
      showDifference();
    });
  }
  el('restore-fragment').addEventListener('click', () => {
    if (!canEdit() || !differences[differenceIndex] || el('text').value !== comparedTarget) return;
    const {before: [from, to], after: [start, end]} = differences[differenceIndex];
    const editor = el('text');
    const fragment = comparedSource.slice(from, to);
    const updated = comparedTarget.slice(0, start) + fragment + comparedTarget.slice(end);
    if (updated.length > editor.maxLength) {
      status('После замены готовый текст превысит допустимую длину.');
      return;
    }
    editor.value = updated;
    editor.focus();
    editor.setSelectionRange(start, start + fragment.length);
    compare(differenceIndex);
  });
}

const pathId = location.pathname.match(/^\/vtc\/([a-f0-9]{12})\/review$/);
if (pathId) el('did').value = pathId[1];
registerActions();
registerComparison();
updateControls();
