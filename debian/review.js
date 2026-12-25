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
const versionTexts = new Map();
let controller, compareTimer, tokenTimer, undo, recording, upload;
let selectionField = 'text';

function token() {
  const value = el('token').value;
  if (/[^!-~]/.test(value)) throw new Error('В токене допустимы только символы ASCII без пробелов.');
  return value;
}

async function api(path, method = 'GET', body, key, audio = false) {
  const headers = {Authorization: `Bearer ${token()}`};
  if (body !== undefined) headers['Content-Type'] = audio ? body.type : 'application/json';
  if (key) headers['Idempotency-Key'] = key;
  const response = await fetch(path, {method, headers, cache: 'no-store', signal: controller?.signal,
    body: audio ? body : JSON.stringify(body)});
  let data;
  try { data = await response.json(); }
  catch {
    if (response.ok) throw new Error(`Некорректный ответ сервера (HTTP ${response.status}): ожидается JSON.`);
    data = {};
  }
  if (!response.ok) {
    const detail = Array.isArray(data?.detail) ? data.detail.map(item => item.msg).filter(Boolean).join(', ') : data?.detail;
    const error = new Error(detail || data?.error || `HTTP ${response.status}`);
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
  return !busy && !recording && !upload && current !== null && current.state !== 'processing' && !pendingRead && matchesActive();
}

function dirty(field) {
  return current !== null && el(field).value !== (current[field] ?? '').replace(/\r\n?/g, '\n');
}

function resendTargets() {
  return current?.resend?.targets ?? [];
}

function updateControls() {
  const editing = canEdit();
  for (const id of ['raw', 'text']) el(id).readOnly = !editing;
  for (const id of ['rewrite', 'save', 'send', 'baseline', 'alternate-mode', 'undo', 'copy', 'add-word']) el(id).disabled = !editing;
  el('alternate').disabled = !editing || !current.raw;
  el('resend').disabled = !editing || !resendTargets().length;
  const locked = Boolean(busy || recording || upload);
  el('refresh').disabled = locked || !matchesActive();
  for (const id of ['open-card', 'recent-card', 'versions', 'recent-load']) el(id).disabled = locked;
  for (const id of ['clear', 'record', 'discard']) el(id).disabled = busy;
  for (const id of ['token', 'did']) el(id).readOnly = locked;
  document.querySelectorAll('[name=target]').forEach(node => { node.disabled = !editing; });
  el('editor').setAttribute('aria-busy', String(busy || current?.state === 'processing'));
  updateDifferenceControls(editing);
}

async function act(action) {
  if (busy) return;
  busy = true;
  updateControls();
  status('Выполняется…');
  controller = new AbortController();
  el('abort').hidden = false;
  const started = Date.now();
  const timer = setInterval(() => { el('elapsed').textContent = ageLabel((Date.now() - started) / 1000); }, 1000);
  try { await action(); }
  catch (error) {
    status(error.name === 'AbortError' ? 'Ожидание прервано. Операция на сервере может продолжаться.' : error.message);
  } finally {
    clearInterval(timer);
    controller = null;
    el('elapsed').textContent = '';
    el('abort').hidden = true;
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

const deliveryLabels = {
  ok: 'доставлено', stale: 'сохранено, в буфере более новая запись', stored: 'в истории',
  pending: 'отправляется', handed: 'получено ПК', uncertain: 'подтверждение не получено',
  skipped: 'пропущено', failed: 'сбой', cancelled: 'прервано', uncommitted: 'план не сохранён',
  over_limit: 'текст слишком длинный для прямой доставки'
};

function showDelivery() {
  const meta = pendingRead ? null : current;
  el('metadata').textContent = meta ? [meta.mode, stateLabels[meta.state],
    meta.received && new Date(meta.received).toLocaleString('ru-RU'),
    ...['asr', 'llm'].filter(k => meta.timings?.[k] != null).map(k => `${k.toUpperCase()} ${meta.timings[k]} с`)
  ].filter(Boolean).join(' · ') : '';
  el('warnings').hidden = !meta?.warnings?.length;
  el('warnings').textContent = meta?.warnings?.join(' · ') ?? '';
  el('add-word').hidden = !meta?.dictionary_writable;
  const error = pendingRead ? null : current?.error;
  el('stage-error').hidden = !error;
  el('stage-error').textContent = error ? `${error.stage}: ${error.detail}` : '';
  if (pendingRead) {
    el('delivery').textContent = 'Прочитайте состояние созданной версии с помощью «Обновить статус».';
    el('resend-details').hidden = true;
    return;
  }
  const lines = Object.entries(current.delivery).map(([key, result]) => {
    const [code, ...details] = result.split(': ');
    const reason = details.join(': ').replace(/^DeliveryError\(['"]|['"]\)$/g, '');
    return `${targetLabels[key] ?? key} — ${deliveryLabels[code] ?? code}${reason ? ' · ' + reason : ''}`;
  });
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

function showCard(card, carriedRaw, preserve = false) {
  const changed = current?.id !== card.id;
  current = card;
  cardToken = el('token').value;
  pendingRead = null;
  setAddress(card.id);
  if (changed && !preserve) clearAlternate();
  clearUndo();
  clearTimeout(compareTimer);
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
  const {id, carriedRaw, message, preserve} = pendingRead;
  try {
    const card = await readCard(id);
    showCard(card, carriedRaw, preserve && card.source === current?.id);
    status(message);
  } catch (error) {
    status(`${message} Диктовка ${id}. Не удалось прочитать состояние: ${error.message}`);
  }
}

async function openCard(id) {
  try {
    await selectCard(id);
  } finally {
    el('recent-card').value = '';
    el('versions').value = activeId() ?? '';
  }
}

async function selectCard(id) {
  if (!isId(id) || recording || upload) return;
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

function randomKey() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
}

async function keyedPost(path, body) {
  const signature = JSON.stringify([el('token').value, path, body]);
  let key = pendingPosts.get(signature);
  if (!key) {
    key = randomKey();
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
  pendingRead = {id, carriedRaw, message, preserve: field === 'text' && !targets};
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

function cardLabel({id, received, mode, state, expires_in_s, preview, has_warnings}) {
  const expiry = expires_in_s == null ? '' : ` · срок ${ageLabel(expires_in_s)}`;
  return `${has_warnings ? '⚠ ' : ''}${preview ? preview + ' · ' : ''}${id} · ${new Date(received).toLocaleString('ru-RU')} · ${mode} · ${stateLabels[state] ?? state}${expiry}`;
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
  const baseline = el('baseline'), selected = baseline.value;
  el('family-options').replaceChildren();
  for (const card of versions) {
    if (card.id === here || card.state === 'processing') continue;
    const option = document.createElement('option');
    option.value = card.id;
    option.textContent = cardLabel(card);
    el('family-options').append(option);
  }
  baseline.value = selected;
  if (!baseline.value) baseline.value = 'raw';
}

function showCardLists(cards) {
  recentCards = cards;
  showRecent();
  showVersions();
}

async function refreshRecent() {
  const request = ++recentRequest;
  pendingRecentCards = null;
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
    const pc = stats.value?.windows_listener;
    if (pc) {
      const seen = Math.max(Date.parse(pc.last_poll_at) || 0,
        ['ok', 'stale', 'stored'].includes(pc.last_push_status) ? Date.parse(pc.last_push_at) || 0 : 0);
      notes.push(seen ? `ПК был на связи ${ageLabel(Math.max(0, (Date.now() - seen) / 1000))} назад.`
        : 'ПК ещё не выходил на связь.');
      if (pc.quiet) notes.push('Включён тихий режим.');
      if (pc.last_push_status) notes.push(`Последняя отправка на ПК — ${deliveryLabels[pc.last_push_status] ?? pc.last_push_status}.`);
    }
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
  el('did').addEventListener('input', () => {
    const match = el('did').value.match(/\/vtc\/([a-f0-9]{12})(?:\/review)?\/?(?:[?#].*)?$/i);
    if (match) el('did').value = match[1].toLowerCase();
    updateControls();
  });
  el('abort').addEventListener('click', () => controller?.abort());
  el('clear').addEventListener('click', () => {
    if (dirty('raw') || dirty('text') || recording || upload) {
      if (!confirm('Удалить несохранённые данные и очистить сеанс?')) return;
    }
    el('token').value = '';
    clearSession(true);
  });
  el('token').addEventListener('input', () => clearSession(false));
  el('show-token').addEventListener('click', () => {
    if (el('token').type === 'text') return hideToken();
    el('token').type = 'text';
    el('show-token').textContent = 'Скрыть токен';
    tokenTimer = setTimeout(hideToken, 8000);
  });
  el('copy').addEventListener('click', () => edit(async () => {
    if (!navigator.clipboard) throw new Error('Копирование доступно по HTTPS.');
    await navigator.clipboard.writeText(el('text').value);
    status('Текст скопирован.');
  }));
  for (const field of ['text', 'raw']) el(field).addEventListener('select', () => { selectionField = field; });
  el('add-word').addEventListener('click', () => edit(async () => {
    const field = el(selectionField);
    const term = field.value.slice(field.selectionStart, field.selectionEnd).trim();
    if (!term) throw new Error('Сначала выделите слово или термин.');
    await api('/vtc/dictionary', 'POST', {term});
    status('Термин сохранён в словаре.');
  }));
  addEventListener('beforeunload', event => {
    if (dirty('raw') || dirty('text') || recording || upload) {
      event.preventDefault();
      event.returnValue = true;
    }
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
      const clean = ['raw', 'text'].filter(field => !dirty(field));
      current = await readCard(current.id);
      for (const field of clean) el(field).value = current[field] ?? '';
      if (el('comparison').open) compare();
      showDelivery();
      status('Статус обновлён.');
      void refreshRecent();
    });
  });
  el('resend').addEventListener('click', () => edit(resend));
}

function hideToken() {
  clearTimeout(tokenTimer);
  el('token').type = 'password';
  el('show-token').textContent = 'Показать токен';
}

function clearSession(resetAddress) {
  hideToken();
  discardRecording();
  clearTimeout(compareTimer);
  current = cardToken = pendingRead = pendingRecentCards = null;
  pendingPosts.clear();
  versionTexts.clear();
  recentRequest++;
  clearAlternate();
  clearUndo();
  comparedSource = comparedTarget = '';
  differences = [];
  for (const id of ['raw', 'text']) el(id).value = '';
  for (const id of ['active-id', 'stage-error', 'warnings', 'metadata', 'recent-status', 'delivery',
    'resend-targets', 'resend-text', 'difference-status', 'before', 'after', 'versions', 'family-options']) {
    el(id).replaceChildren();
    el(id).textContent = '';
  }
  el('alternate-option').textContent = 'другим вариантом';
  el('editor').hidden = true;
  showCardLists([]);
  status('');
  if (resetAddress) {
    el('did').value = '';
    history.replaceState(null, '', '/vtc/review');
  }
  updateControls();
}

function discardRecording() {
  if (recording) {
    recording.onstop = null;
    if (recording.state !== 'inactive') recording.stop();
    recording.stream.getTracks().forEach(track => track.stop());
    clearInterval(recording.timer);
  }
  recording = upload = null;
  el('record').textContent = 'Начать запись';
  el('record-time').textContent = '';
  el('discard').hidden = true;
  el('record-mode').disabled = false;
  document.querySelectorAll('[name=record-target]').forEach(node => { node.disabled = false; });
  updateControls();
}

function sendRecording() {
  return act(async () => {
    const {id} = await api(upload.path, 'POST', upload.body, upload.key, true);
    if (!isId(id)) throw new Error('В ответе отсутствует номер диктовки.');
    discardRecording();
    pendingRead = {id, message: 'Запись принята. Обновите статус для получения текста.'};
    setAddress(id);
    el('editor').hidden = false;
    await recoverRead();
    void refreshRecent();
  });
}

function registerRecorder() {
  if (!globalThis.isSecureContext || !globalThis.MediaRecorder || !navigator.mediaDevices?.getUserMedia) return;
  const mimeType = ['audio/webm;codecs=opus', 'audio/mp4'].find(type => MediaRecorder.isTypeSupported(type));
  if (!mimeType) return;
  el('microphone').hidden = false;
  el('discard').addEventListener('click', () => { discardRecording(); status('Запись удалена.'); });
  el('record').addEventListener('click', () => {
    if (recording) {
      if (recording.state !== 'inactive') recording.stop();
      return;
    }
    if (upload) return sendRecording();
    if ((dirty('raw') || dirty('text')) && !confirm('Открытие записи заменит несохранённые правки. Продолжить?')) return;
    return act(async () => {
      token();
      const targets = Array.from(document.querySelectorAll('[name=record-target]:checked'), n => n.value);
      const path = '/vtc?' + new URLSearchParams({wait: '0', mode: el('record-mode').value, to: targets.join(',')});
      const stream = await navigator.mediaDevices.getUserMedia({audio: true});
      try {
        controller.signal.throwIfAborted();
        const recorder = recording = new MediaRecorder(stream, {mimeType});
        const chunks = [], started = Date.now();
        let size = 0;
        recorder.ondataavailable = ({data}) => {
          size += data.size;
          if (size > 25 * 1024 * 1024) {
            discardRecording();
            status('Запись превысила 25 МиБ. Запишите более короткий фрагмент.');
          } else chunks.push(data);
        };
        recorder.onstop = () => {
          clearInterval(recorder.timer);
          stream.getTracks().forEach(track => track.stop());
          recording = null;
          upload = {path, body: new Blob(chunks, {type: mimeType}), key: randomKey()};
          el('record').textContent = 'Повторить отправку';
          void sendRecording();
        };
        recorder.onerror = () => { discardRecording(); status('Ошибка записи с микрофона.'); };
        recorder.start(1000);
        recorder.timer = setInterval(() => { el('record-time').textContent = ageLabel((Date.now() - started) / 1000); }, 1000);
        el('record').textContent = 'Остановить и отправить';
        el('discard').hidden = false;
        el('record-mode').disabled = true;
        document.querySelectorAll('[name=record-target]').forEach(node => { node.disabled = true; });
        status('Идёт запись…');
      } catch (error) {
        stream.getTracks().forEach(track => track.stop());
        discardRecording();
        throw error;
      }
    });
  });
}

const tokenPattern = /(?<path>(?:[A-Za-z]:[\\/]|\\\\|https?:\/\/|\.{0,2}\/)[^\s<>"'«»;,!?()]+|[\p{L}_][\p{L}\d_.-]*[\\/][^\s<>"'«»;,!?()]+)|(?<number>[+−–-]?\d+(?:[.,:/–-]\d+)*)|(?<word>(?:--|°)?[\p{L}_][\p{L}\d_.-]*(?:['’][\p{L}]+)?|[%₽$€£])/gu;
const negation = /^(?:не|ни|нет|без|нельзя|никогда|никто|ничто|невозможно|никак|--no-.+|no|not|never|without|.*n['’]t)$/u;
const multiplier = /^(?:тыс|тысяч[аиу]?|млн|миллион(?:а|ов)?|млрд|миллиард(?:а|ов)?)$/u;
const unit = /^(?:%|[₽$€£]|°?[cfс]|градус(?:а|ов)?|руб(?:ль|ля|лей)?|коп(?:ейка|ейки|еек)?|евро|доллар(?:а|ов)?|usd|eur|rub|сек(?:унд[ауы]?)?|мин(?:ут[ауы]?)?|час(?:а|ов)?|день|дн(?:я|ей)|недел[ьяи]|месяц(?:а|ев)?|год[а]?|лет|мс|к?м|метр(?:а|ов)?|см|мм|к?г|килограмм(?:а|ов)?|грамм(?:а|ов)?|м?л|литр(?:а|ов)?|[кмгт][бв](?:ит)?|(?:кило|мега|гига|тера)?байт(?:а|ов)?|[kmgt]i?b|ms|sec|min|h|km|mm|cm|kg|mg|m|l|g|s|kbps|mbps)$/u;
const dateWord = /^(?:сегодня|завтра|послезавтра|вчера|позавчера|(?:январ|феврал|апрел|июн|июл|сентябр|октябр|ноябр|декабр)[ьяеюём]{1,2}|ма(?:й|я|е|ю|ем)|(?:март|август|понедельник|вторник|четверг)(?:а|у|е|ом)?|(?:сред|пятниц|суббот)(?:а|у|ы|е|ой)|воскресень[еяюи])$/u;
let alternate = null;
let differences = [];
let differenceIndex = 0;
let comparedSource = '';
let comparedTarget = '';

function reviewTokens(text) {
  const tokens = [];
  for (const match of text.matchAll(tokenPattern)) {
    const start = match.index;
    const {number, path} = match.groups;
    let end = start + match[0].length;
    while (end > start && text[end - 1] === '.') end--;
    const spelling = text.slice(start, end);
    const key = path ? spelling : number ? spelling.replace(/(?<=\d)–/gu, '-') : spelling.toLowerCase();
    const previous = tokens.at(-1);
    const followsAmount = previous?.amount && !text.slice(previous.end, start).trim();
    const amount = Boolean(number || followsAmount && multiplier.test(key));
    const sensitive = Boolean(amount || path || /\d/u.test(key) || negation.test(key) || dateWord.test(key) ||
      /^[%₽$€£]$/u.test(key) || followsAmount && unit.test(key));
    tokens.push({key, sensitive, start, end, amount});
    if (tokens.length > 50000) return null;
  }
  return tokens;
}

// Myers. Храним по одному x для каждой достижимой диагонали, не более 2000 шагов.
function edits(left, right) {
  let start = 0, n = left.length, m = right.length;
  while (start < n && start < m && left[start].key === right[start].key) start++;
  while (n > start && m > start && left[n - 1].key === right[m - 1].key) { n--; m--; }
  const trace = [];
  const down = (row, i) => i === 0 || (i < row.length && row[i - 1] < row[i]);
  if (Math.abs(n - m) > 2000) return null;
  for (let d = 0; d <= 2000; d++) {
    const row = new Int32Array(d + 1), prev = trace.at(-1);
    trace.push(row);
    for (let i = 0; i <= d; i++) {
      let x = !d ? start : down(prev, i) ? prev[i] : prev[i - 1] + 1;
      let y = x - (2 * i - d);
      while (x < n && y < m && left[x].key === right[y].key) { x++; y++; }
      row[i] = x;
      if (x !== n || y !== m) continue;
      const changes = [];
      for (let step = d; step > 0; step--) {
        const last = trace[step - 1];
        const insert = down(last, i);
        if (!insert) i--;
        const a = last[i], b = a - (2 * i - step + 1);
        const endA = a + Number(!insert), endB = b + Number(insert);
        const next = changes.at(-1);
        if (next && next[0] === endA && next[1] === endB) {
          next[0] = a;
          next[1] = b;
        } else changes.push([a, b, endA, endB]);
      }
      return changes.reverse();
    }
  }
  return null;
}

function fragmentRange(text, tokens, from, to, leading, trailing) {
  const prev = tokens[from - 1], next = tokens[to];
  if (from === to) {
    const at = leading ? prev?.end ?? 0 : next?.start ?? prev?.end ?? 0;
    return [at, at];
  }
  let start = tokens[from].start, end = tokens[to - 1].end;
  if (leading) start -= text.slice(prev?.end ?? 0, start).match(/[ \t]*$/)[0].length;
  if (trailing) end += text.slice(end, next?.start).match(/^[ \t]*/)[0].length;
  return [start, end];
}

function paragraphs(text) {
  const tokens = [];
  for (const match of text.matchAll(/[^\n]+(?:\n+|$)/g)) {
    if (tokens.length >= 10000) return null;
    tokens.push({key: match[0], start: match.index, end: match.index + match[0].length, sensitive: true});
  }
  return tokens;
}

function semanticDifferences(source, target) {
  if (source === target) return [];
  let left = reviewTokens(source), right = reviewTokens(target);
  let blocks = left && right && edits(left, right);
  if (!blocks) {
    left = paragraphs(source);
    right = paragraphs(target);
    blocks = left && right && edits(left, right);
    if (!blocks) return [{before: [0, source.length], after: [0, target.length]}];
  }
  const changes = [];
  for (const [a, b, x, y] of blocks) {
    if (Math.max(x - a, y - b) < 12 && !left.slice(a, x).some(t => t.sensitive) &&
        !right.slice(b, y).some(t => t.sensitive)) continue;
    const gap = a === x || b === y;
    const [text, tokens, pos] = a === x ? [target, right, b] : [source, left, a];
    const leading = gap && pos > 0 && /^[ \t]*$/.test(text.slice(tokens[pos - 1].end, tokens[pos].start));
    changes.push({before: fragmentRange(source, left, a, x, leading, gap && !leading),
                  after: fragmentRange(target, right, b, y, leading, gap && !leading)});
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
  const baseline = el('baseline').value;
  comparedSource = baseline === 'alternate' ? alternate.text : versionTexts.get(baseline) ?? el('raw').value;
  comparedTarget = el('text').value;
  differences = semanticDifferences(comparedSource, comparedTarget);
  differenceIndex = Math.max(0, Math.min(preferredIndex, differences.length - 1));
  showDifference();
}

function clearUndo() {
  undo = null;
  el('undo').hidden = true;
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
  el('baseline').addEventListener('change', () => {
    const id = el('baseline').value;
    if (!isId(id) || versionTexts.has(id)) return compare();
    return edit(async () => {
      try {
        const card = await readCard(id);
        versionTexts.set(id, (card.text ?? card.raw ?? '').replace(/\r\n?/g, '\n'));
        status('Версия загружена.');
      } catch (error) {
        el('baseline').value = 'raw';
        throw error;
      } finally { compare(); }
    });
  });
  el('undo').addEventListener('click', () => {
    if (!canEdit() || undo === null) return;
    el('text').value = undo;
    clearUndo();
    compare(differenceIndex);
  });
  el('alternate').addEventListener('click', () => edit(generateAlternate));
  for (const id of ['raw', 'text']) {
    el(id).addEventListener('input', () => {
      clearUndo();
      clearTimeout(compareTimer);
      if (el('comparison').open) {
        differences = [];
        updateDifferenceControls();
        compareTimer = setTimeout(() => compare(differenceIndex), 140);
      }
    });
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
    undo = editor.value;
    el('undo').hidden = false;
    editor.value = updated;
    editor.setSelectionRange(start, start + fragment.length);
    compare(differenceIndex);
  });
}

const pathId = location.pathname.match(/^\/vtc\/([a-f0-9]{12})\/review$/);
if (pathId) el('did').value = pathId[1];
registerActions();
registerRecorder();
registerComparison();
updateControls();
