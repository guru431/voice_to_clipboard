"""Проверка браузерного API на настоящем JavaScript, без сети и браузера."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Для review.js нужен Node.js")
def test_review_api_response_errors():
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
const context = vm.createContext({
  location: {pathname: '/vtc/review'},
  document: {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, {value: '', addEventListener() {}});
      return elements.get(id);
    },
    querySelectorAll() { return []; }
  }
});
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context);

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
"""
    result = subprocess.run(
        [shutil.which("node"), "-", str(Path(__file__).parents[1] / "debian" / "review.js")],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
