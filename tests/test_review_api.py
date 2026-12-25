"""Проверка браузерного API на настоящем JavaScript, без сети и браузера."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Для review.js нужен Node.js")
def test_review_api_response_errors(run_review):
    run_review(r"""
const context = setup();
(async () => {
  for (const [status, body, message, detail] of [
    [502, '<html>Bad Gateway</html>', 'HTTP 502', undefined],
    [503, '', 'HTTP 503', undefined],
    [500, 'null', 'HTTP 500', undefined],
    [409, '{"detail":"confirm_uncertain"}', 'confirm_uncertain', 'confirm_uncertain'],
    [400, '{"error":"bad request"}', 'bad request', undefined]
  ]) {
    context.fetch = async () => new Response(body, {status});
    await assert.rejects(context.api('/vtc/test'), error => {
      assert.equal(error.message, message);
      assert.equal(error.status, status);
      assert.equal(error.detail, detail);
      return true;
    });
  }
  context.fetch = async () => new Response('{"id":"abc"}', {status: 200});
  assert.equal((await context.api('/vtc/test')).id, 'abc');
  context.fetch = async () => new Response('', {status: 200});
  await assert.rejects(context.api('/vtc/test'), /HTTP 200.*JSON/);
  const networkError = new Error('network unavailable');
  context.fetch = async () => { throw networkError; };
  await assert.rejects(context.api('/vtc/test'), error => error === networkError);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


@pytest.fixture
def run_review():
    return run_node


def run_node(script):
    harness = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {webcrypto} = require('node:crypto');
const A = '123456789abc', B = 'abcdef123456', C = 'cafe00000000';
class Element {
  constructor(value = '') {
    this.value = value;
    this.events = {};
    this.children = [];
  }
  set value(v) { this._value = this.textarea ? v.replace(/\r\n?/g, '\n') : v; }
  get value() { return this._value; }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(type, fn) { this.events[type] = fn; }
  replaceChildren(...children) { this.children = children; }
  append(...children) { this.children.push(...children); }
  setSelectionRange(start, end) { this.selection = [start, end]; }
  focus() {}
  fire(type = 'click') { return this.events[type]?.({preventDefault() {}}); }
}
function setup(pathname = '/vtc/review') {
  const elements = new Map();
  const html = fs.readFileSync(process.argv[2].replace(/js$/, 'html'), 'utf8');
  for (const [tag, name, id] of html.matchAll(/<(\w+)[^>]*\bid="([^"]+)"[^>]*>/g)) {
    const node = new Element();
    node.textarea = name === 'textarea';
    node.maxLength = Number(tag.match(/maxlength="(\d+)"/)?.[1] ?? -1);
    node.hidden = tag.includes(' hidden');
    elements.set(id, node);
  }
  elements.get('baseline').value = 'raw';
  const target = new Element('clipboard');
  target.checked = true;
  const context = vm.createContext({
    crypto: webcrypto,
    URLSearchParams, AbortController, setTimeout, clearTimeout, setInterval, clearInterval,
    addEventListener() {}, navigator: {},
    location: {pathname},
    history: {replaceState(_state, _title, path) { context.location.pathname = path; }},
    confirm: () => true,
    document: {
      getElementById(id) {
        assert.ok(elements.has(id), "Нет элемента в HTML " + id);
        return elements.get(id);
      },
      createElement() { return new Element(); },
      createTextNode(value) { return value; },
      querySelectorAll(selector) {
        if (selector === '[name=target]' || selector === '[name=target]:checked') return [target];
        return [];
      }
    }
  });
  vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context);
  context.el = id => context.document.getElementById(id);
  return context;
}
function card(id, extra = {}) {
  return {id, mode: 'proof', raw: 'распознано', text: 'проверено', delivery: {},
    telegram: {sent: 0, uncertain: false}, resend: {targets: [], uncertain: false}, ...extra};
}
function reply(body, status = 200) { return new Response(JSON.stringify(body), {status}); }
async function open(context, id) {
  context.el('did').value = id;
  await context.el('open').fire('submit');
  await new Promise(resolve => setImmediate(resolve));
}
"""
    result = subprocess.run(
        [shutil.which("node"), "-", str(Path(__file__).parents[1] / "debian" / "review.js")],
        input=harness + script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Для review.js нужен Node.js")
def test_revision_preserves_other_draft_and_controls_wait_for_result(run_review):
    run_review(r"""
(async () => {
  const context = setup();
  const el = context.el;
  let resolvePost, postCount = 0;
  context.fetch = async (path, options) => {
    if (path === '/vtc/recent') return reply({items: []});
    if (path === '/vtc/stats') return reply({});
    if (path === `/vtc/${A}`) return reply(card(A));
    if (path === `/vtc/${B}`) return reply(card(B, {text: 'ручной текст', source: A}));
    if (path === `/vtc/${A}/revise?to=`) {
      postCount++;
      assert.equal(options.body, '{"text":"ручной текст"}');
      return new Promise(resolve => { resolvePost = resolve; });
    }
    throw new Error(`Unexpected request ${path}`);
  };
  await open(context, A);
  el('raw').value = 'ручное распознавание';
  el('raw').fire('input');
  el('text').value = 'ручной текст';
  el('text').fire('input');
  const save = el('save').fire();
  assert.ok(el('raw').readOnly && el('text').readOnly);
  resolvePost(reply({id: B, text: 'ручной текст'}));
  await save;
  assert.equal(el('raw').value, 'ручное распознавание');
  assert.equal(el('text').value, 'ручной текст');
  assert.equal(context.location.pathname, `/vtc/${B}/review`);

  el('text').value = 'ещё одна правка';
  el('text').fire('input');
  const warnings = [];
  context.confirm = message => { warnings.push(message); return false; };
  await el('rewrite').fire();
  assert.match(warnings[0], /готового текста/);
  assert.equal(el('text').value, 'ещё одна правка');
  assert.equal(postCount, 1);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="Для review.js нужен Node.js")
def test_open_mismatch_and_failed_get_after_send_never_repeat_post(run_review):
    run_review(r"""
(async () => {
  const context = setup(`/vtc/${A}/review`);
  const el = context.el;
  let posts = 0, readFailures = 1;
  context.fetch = async (path, {method}) => {
    if (path === '/vtc/recent') return reply({items: []});
    if (path === '/vtc/stats') return reply({});
    if (path === `/vtc/${A}`) return reply(card(A, {
      delivery: {telegram: 'failed'}, delivery_text: 'saved',
      resend: {targets: ['telegram'], uncertain: false}
    }));
    if (path === `/vtc/${C}`) return reply({detail: 'missing'}, 404);
    if (path === `/vtc/${A}/revise?to=clipboard` && method === 'POST') {
      posts++;
      return reply({id: B, text: 'проверено'});
    }
    if (path === `/vtc/${B}`) {
      if (readFailures-- > 0) return reply({detail: 'read failed'}, 503);
      return reply(card(B));
    }
    throw new Error(`Unexpected request ${path}`);
  };
  await open(context, A);
  await open(context, C);
  assert.equal(el('did').value, C);
  assert.equal(el('active-id').textContent, A);
  assert.ok(el('resend').disabled);
  await el('resend').fire();
  assert.equal(el('status').textContent, 'missing');
  el('did').value = A;
  el('did').fire('input');
  await el('send').fire();
  assert.equal(posts, 1);
  assert.equal(el('active-id').textContent, B);
  assert.equal(context.location.pathname, `/vtc/${B}/review`);
  assert.match(el('status').textContent, /Доставка запущена.*read failed/s);
  assert.ok(el('send').disabled);
  await el('send').fire();
  await el('refresh').fire();
  assert.equal(posts, 1);
  assert.equal(el('send').disabled, false);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="Для review.js нужен Node.js")
def test_lost_revision_response_reuses_key_and_stage_error_opens_returned_id(run_review):
    run_review(r"""
(async () => {
  const context = setup();
  const el = context.el;
  const keys = [];
  context.fetch = async (path, {headers}) => {
    if (path === '/vtc/recent') return reply({items: []});
    if (path === '/vtc/stats') return reply({});
    if (path === `/vtc/${A}`) return reply(card(A));
    if (path === `/vtc/${A}/revise?to=`) {
      keys.push(headers['Idempotency-Key']);
      if (keys.length === 1) throw new Error('Соединение прервано');
      return reply({id: B, stage: 'llm', error: 'редактор недоступен'}, 502);
    }
    if (path === `/vtc/${B}`) return reply(card(B, {
      text: null, error: {stage: 'llm', detail: 'редактор недоступен'}
    }));
    throw new Error(`Unexpected request ${path}`);
  };
  await open(context, A);
  el('raw').value = 'правка';
  await el('rewrite').fire();
  assert.match(el('status').textContent, /Соединение прервано/);
  assert.equal(el('raw').value, 'правка');
  await el('rewrite').fire();
  assert.match(keys[0], /^[a-f0-9]{32}$/);
  assert.deepEqual(keys, [keys[0], keys[0]]);
  assert.equal(el('active-id').textContent, B);
  assert.match(el('status').textContent, /llm: редактор недоступен/);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="Для review.js нужен Node.js")
def test_resend_uses_previewed_saved_message_and_destinations(run_review):
    run_review(r"""
(async () => {
  const context = setup();
  const el = context.el;
  const confirmations = [], posts = [];
  let previous = card(A, {
    text: null, error: {stage: 'llm', detail: 'нет ответа'},
    delivery: {telegram: 'uncertain'}, delivery_text: 'Распознано без редактуры\n<текст>',
    resend: {targets: ['telegram'], uncertain: true}
  });
  context.confirm = message => { confirmations.push(message); return true; };
  context.fetch = async (path, {method, body}) => {
    if (path === '/vtc/recent') return reply({items: []});
    if (path === '/vtc/stats') return reply({});
    if (path === `/vtc/${A}`) return reply(previous);
    if (path === `/vtc/${A}/resend?confirm_uncertain=1` && method === 'POST') {
      posts.push(path);
      assert.equal(body, undefined);
      previous = card(A, {delivery: {telegram: 'ok'}});
      return reply(previous);
    }
    throw new Error(`Unexpected request ${path}`);
  };
  await open(context, A);
  assert.match(el('stage-error').textContent, /llm: нет ответа/);
  assert.equal(el('resend-text').textContent, previous.delivery_text);
  assert.match(el('resend-targets').textContent, /Telegram/);
  el('text').value = 'Новая правка';
  await el('resend').fire();
  assert.match(confirmations[0], /Telegram.*дубли/);
  assert.equal(el('text').value, 'Новая правка');
  assert.match(el('delivery').textContent, /Доступных назначений для досылки нет/);
  assert.ok(el('resend').disabled);
  await el('resend').fire();
  assert.equal(posts.length, 1);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="Для review.js нужен Node.js")
def test_recent_refresh_waits_to_redraw_lists_during_save(run_review):
    run_review(r"""
(async () => {
  const context = setup();
  const el = context.el;
  const item = {received: '2026-12-12T10:00:00+03:00', mode: 'proof', state: 'draft'};
  const items = [{...item, id: A}, {...item, id: B, source: A}];
  let finishRecent, finishSave;
  context.fetch = async (path) => {
    if (path === '/vtc/recent') return reply({items});
    if (path === '/vtc/stats') return reply({});
    if (path === `/vtc/${A}`) return reply(card(A));
    throw new Error(`Unexpected request ${path}`);
  };
  el('token').value = 'valid';
  await open(context, A);
  const versions = () => el('versions').children.map(option => option.value);
  assert.deepEqual(versions(), ['', A, B]);

  context.fetch = async (path) => {
    if (path === '/vtc/recent') return new Promise(resolve => { finishRecent = resolve; });
    if (path === '/vtc/stats') throw new DOMException('Запрос прерван', 'AbortError');
    if (path === `/vtc/${A}/revise?to=`) return new Promise(resolve => { finishSave = resolve; });
    throw new Error(`Unexpected request ${path}`);
  };
  const refreshing = el('token').fire('change');
  el('text').value = 'Новая правка';
  const saving = el('save').fire();
  assert.ok(el('versions').disabled);
  finishRecent(reply({items: [...items, {...item, id: C, source: B}]}));
  await refreshing;
  assert.match(el('recent-status').textContent, /Запрос прерван/);
  assert.deepEqual(versions(), ['', A, B]);

  finishSave(reply({detail: 'Хранилище недоступно'}, 503));
  await saving;
  assert.equal(el('status').textContent, 'Хранилище недоступно');
  assert.equal(el('text').value, 'Новая правка');
  assert.equal(el('versions').disabled, false);
  assert.deepEqual(versions(), ['', A, B, C]);
  assert.equal(el('versions').value, A);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="Для review.js нужен Node.js")
def test_recent_own_versions_and_fragment_comparison(run_review):
    run_review(r"""
(async () => {
  const context = setup();
  const el = context.el;
  const raw = 'не платить 15 км до 01/02/2026 в C:\\tools\\run.ps1';
  const text = 'платить 50 м до 02/02/2026 в C:\\tools\\start.ps1';
  const item = {received: '2026-12-12T10:00:00+03:00', mode: 'proof', expires_in_s: 7200};
  context.fetch = async (path, {method}) => {
    if (path === '/vtc/recent') return reply({items: [
      {...item, id: C, state: 'uncertain'},
      {...item, id: B, source: A, state: 'draft'},
      {...item, id: A, state: 'draft'}
    ]});
    if (path === '/vtc/stats') return reply({
      storage: {used: 3, max: 100, fill_ratio: 0.03}, clipboard_queue: {size: 1, oldest_age_s: 90}
    });
    if (path === `/vtc/${A}`) return reply(card(A, {raw, text}));
    if (path === `/vtc/${A}/redo?mode=verbatim&to=&edit=1` && method === 'POST') {
      return reply({id: B, mode: 'verbatim', text: raw});
    }
    throw new Error(`Unexpected request ${path}`);
  };
  el('token').value = 'valid';
  await el('token').fire('change');
  assert.ok(el('recent').open);
  assert.match(el('recent-status').textContent, /3%.*очереди буфера: 1.*1 мин/);
  el('recent-filter').value = 'uncertain';
  el('recent-filter').fire('change');
  assert.deepEqual(el('recent-card').children.map(option => option.value), ['', C]);

  await open(context, A);
  assert.deepEqual(el('versions').children.map(option => option.value), ['', B, A]);
  el('comparison').open = true;
  el('comparison').fire('toggle');
  assert.equal(el('before').children[1].textContent, 'не ');
  assert.equal(el('after').children[1].textContent, '∅');
  await el('next-difference').fire();
  assert.equal(el('before').children[1].textContent, '15 км');
  await el('restore-fragment').fire();
  const restored = text.replace('50 м', '15 км');
  assert.equal(el('text').value, restored);
  assert.match(el('before').children[1].textContent, /01\/02\/2026/);
  await el('next-difference').fire();
  assert.equal(el('before').children[1].textContent, 'C:\\tools\\run.ps1');
  el('alternate-mode').value = 'verbatim';
  await el('alternate').fire();
  assert.equal(el('baseline').value, 'alternate');
  assert.equal(el('text').value, restored);
  assert.equal(el('active-id').textContent, A);

  const repeated = 'a1'.repeat(499990);
  assert.equal(context.semanticDifferences(repeated + ' +5', repeated + ' −5').length, 1);
  assert.equal(context.semanticDifferences('встреча 12 декабря', 'встреча 12 января').length, 1);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


def test_review_differences_and_undo(run_review):
    run_review(r"""
(async () => {
  const ui = setup(), el = ui.el;
  const cases = [
    ['Итого 5. Следующий пункт.', 'Итого. Следующий пункт.'],
    ['Перевести деньги.\n\nПроверить чек.', 'Перевести деньги 500.\n\nПроверить чек.'],
    ['Нужно (платить), потом идти', 'Нужно (платить 5), потом идти'],
    ['Температура -5°C', 'Температура –5°C'],
    ['в июне', 'в июле'], ['в понедельник', 'в пятницу'], ['1 день', '1 год'],
    ['5 тысяч рублей', '5 миллионов долларов'], ['10 евро', '10 долларов'],
    ['невозможно', 'возможно'], ['никогда не ходит', 'всегда не ходит'],
    ['--no-verify', '--verify'], ['v1.2.3', 'v1.2.4'], ['–5', '5'],
  ];
  el('comparison').open = true;
  for (const [raw, text] of cases) {
    ui.fetch = async path => path === '/vtc/' + A ? reply(card(A, {raw, text})) : reply({});
    await open(ui, A);
    assert.ok(!el('restore-fragment').disabled, raw);
    el('restore-fragment').fire();
    assert.equal(el('text').value, raw);
    el('undo').fire();
    assert.equal(el('text').value, text);
  }
  for (const pair of [['5-10', '5–10'], ['https://example.test/a.', 'https://example.test/a']]) {
    assert.equal(ui.semanticDifferences(...pair).length, 0);
  }
  const long = 'слово '.repeat(60);
  assert.equal(ui.semanticDifferences(long + 'платить 1 рубль', 'платить 2 рубля').length, 2);
  assert.equal(ui.semanticDifferences('а '.repeat(2600), 'б '.repeat(2600)).length, 1);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


def test_refresh_session_and_family(run_review):
    run_review(r"""
(async () => {
  const ui = setup(), el = ui.el;
  let count = 0;
  ui.fetch = async path => {
    if (path === '/vtc/recent') return reply({items: [{id:A}, {id:B,source:A}, {id:C,source:A}]});
    if (path === '/vtc/' + A) return reply(card(A, count++ ? {raw:'a\r\nb', text:'новый'} :
      {raw:null,text:null,state:'processing'}));
    if (path === '/vtc/' + B) return reply(card(B, {source:A, text:'было 5'}));
    if (path === '/vtc/' + C) return reply(card(C, {source:A, text:'стало 3'}));
    if (path.includes('/revise')) return reply({id:C});
    if (path.includes('/redo')) return reply({id:B,text:'другой 7'});
    return reply({});
  };
  await open(ui,A);
  assert.ok(el('save').disabled);
  await el('refresh').fire();
  assert.equal(el('text').value, 'новый');
  assert.equal(ui.dirty('raw'), false);
  el('baseline').value = B;
  await el('baseline').fire('change');
  assert.match(el('before').children[1].textContent,/5/);
  await el('alternate').fire();
  el('text').value = 'стало 3';
  await el('save').fire();
  assert.equal(el('baseline').value,'alternate');
  el('text').value = 'черновик';
  await el('refresh').fire();
  assert.equal(el('text').value,'черновик');
  ui.confirm = () => false;
  el('versions').value = A;
  await el('versions').fire('change');
  assert.equal(el('versions').value,C);
  ui.confirm = () => true;
  el('clear').fire();
  assert.equal(el('text').value,'');
  assert.equal(ui.location.pathname,'/vtc/review');
  el('did').value = 'https://host/vtc/' + A + '/review';
  el('did').fire('input');
  assert.equal(el('did').value,A);
  el('token').value = 'ключ';
  await assert.rejects(ui.api('/vtc/recent'),/ASCII/);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


@pytest.mark.integration
def test_chrome_review_against_fastapi(monkeypatch, tmp_path):
    """Настоящие HTML и JS. Все запросы перехватываются до выхода в сеть."""
    import re

    from fastapi.testclient import TestClient

    import voice_to_clipboard as vtc

    browser = pytest.importorskip("playwright.sync_api")
    for key, value in {
        "STATE_PATH": tmp_path / "state.sqlite3", "DICTIONARY_PATH": tmp_path / "dictionary.md",
        "DICTIONARY_WRITABLE": "on", "WEBHOOK_TOKEN": "web-test", "CLIPBOARD_TOKEN": "push-test",
        "TG_BOT_TOKEN": "", "TG_CHAT_ID": "",
    }.items():
        monkeypatch.setattr(vtc, key, value)

    async def hear(*args):
        return "Не отправлять 5 рублей."

    async def edit(*args):
        return "Отправлять 50 рублей."

    monkeypatch.setattr(vtc, "transcribe", hear)
    monkeypatch.setattr(vtc, "edit_text", edit)
    with TestClient(vtc.app) as client, browser.sync_playwright() as pw:
        def serve(route):
            request = route.request
            if not request.url.startswith("https://voice.test/"):
                return route.abort()
            response = client.request(request.method, request.url.removeprefix("https://voice.test"),
                                      content=request.post_data_buffer, headers=request.headers)
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        chrome = pw.chromium.launch(channel="chrome", headless=True,
                                    args=["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"])
        try:
            page = chrome.new_page(viewport={"width": 390, "height": 844})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.set_default_timeout(5000)
            page.route("**/*", serve)
            page.goto("https://voice.test/vtc/review")
            page.fill("#token", "web-test")
            page.click("#microphone summary")
            page.click("#record")
            browser.expect(page.locator("#record-time")).to_have_text(re.compile(r".+"))
            page.click("#record")
            page.wait_for_url("**/vtc/*/review")
            page.click("#refresh")
            browser.expect(page.locator("#text")).to_have_value(re.compile("50"))
            assert page.locator("#warnings").is_visible()
            page.click("#comparison summary")
            page.click("#restore-fragment")
            assert page.input_value("#text").startswith("Не ")
            page.click("#undo")
            page.fill("#text", "Проверка")
            page.locator("#text").select_text()
            page.click("#add-word")
            browser.expect(page.locator("#status")).to_contain_text("словаре")
            assert vtc.DICTIONARY_PATH.read_text(encoding="utf-8").strip() == "Проверка"
            page.click("#save")
            browser.expect(page.locator("#status")).to_contain_text("сохранена")
            assert len(vtc._history) == 2
            assert page.evaluate("document.body.scrollWidth <= innerWidth")
            page.click("#clear")
            assert page.input_value("#token") == "" and not page.is_visible("#editor")
            assert not errors
        finally:
            chrome.close()


def test_abort_reuses_key_and_new_request_drops_stale_recent_list(run_review):
    run_review(r"""
(async () => {
  const ui = setup(), el = ui.el;
  const keys = [];
  let pending;
  ui.fetch = async (path, {headers, signal}) => {
    if (path === '/vtc/' + A) return reply(card(A));
    if (path === '/vtc/' + B) return reply(card(B,{source:A,text:'new'}));
    if (path === '/vtc/recent') return reply({items:[{id:A}]});
    if (path === '/vtc/stats') return reply({});
    if (path.includes('/revise')) {
      keys.push(headers['Idempotency-Key']);
      if (keys.length > 1) return reply({id:B});
      return new Promise((resolve,reject) => signal.addEventListener('abort', () => reject(signal.reason)));
    }
    throw new Error(path);
  };
  await open(ui,A);
  el('text').value = 'new';
  const save = el('save').fire();
  const original = ui.fetch;
  ui.fetch = async path => path === '/vtc/recent' ? reply({items:[{id:C}]}) : reply({});
  await ui.refreshRecent();
  ui.fetch = async path => path === '/vtc/recent' ? new Promise(resolve => { pending = resolve; }) : reply({});
  const recent = ui.refreshRecent();
  el('abort').fire();
  await save;
  assert.match(el('status').textContent, /прервано/);
  assert.deepEqual(el('recent-card').children.map(n => n.value), ['',A]);
  pending(reply({items:[{id:B}]}));
  await recent;
  ui.fetch = original;
  await el('save').fire();
  assert.equal(keys.length,2);
  assert.equal(keys[0],keys[1]);
  assert.equal(el('active-id').textContent,B);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")
