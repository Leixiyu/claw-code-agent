const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../src/gui/static/app.js'), 'utf8');

function element() {
  return {children: [], dataset: {}, hidden: true, value: '', textContent: '',
    append(...items) { for (const item of items) this.appendChild(item); },
    appendChild(item) { item.remove?.(); this.children.push(item); item.parent = this; },
    replaceChildren() { this.children = []; }, setAttribute() {},
    remove() { if (this.parent) this.parent.children = this.parent.children.filter(x => x !== this); },
    focus() {}, classList: {add() {}, remove() {}},
  };
}
function fixture(respond) {
  const nodes = new Map();
  const node = id => { if (!nodes.has(id)) nodes.set(id, element()); return nodes.get(id); };
  const calls = [], timers = new Map(), listeners = new Map();
  const ctx = {
    State: {isBusy: false, uploadEntries: new Map(), uploadPreviewUrls: new Set(), pastedContents: {}},
    els: Object.fromEntries(['chat', 'input', 'sendBtn', 'newSessionBtn', 'clearBtn', 'statusDot', 'statusText', 'usageMeta'].map(k => [k, element()])),
    document: {createElement: element, getElementById: node, querySelectorAll: () => []},
    URL: {createObjectURL: file => `blob:${file.name}`, revokeObjectURL: url => calls.push({revoked: url})},
    Date, autoSizeInput() {}, setInterval(fn) { timers.set(1, fn); return 1; }, clearInterval(id) { timers.delete(id); },
    window: {addEventListener(k, fn) {listeners.set(k, fn);}, removeEventListener(k) {listeners.delete(k);},
      async harnessFetch(url, options) { calls.push(options); return respond(options.body, ctx); },
      async harnessReadResponse(response) { if (response.error) throw response.error; return response; },
    },
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(source.indexOf('function setStatus('), source.indexOf('function clearChat(')) +
    source.slice(source.indexOf('function videoPreviewUrl('), source.indexOf('function appendMessage(')) +
    source.slice(source.indexOf('async function uploadVideos('), source.indexOf('function initVideoUpload(')), ctx);
  return {ctx, calls, timers, listeners, list: node('upload-status-list'), nodes};
}
const file = (name, size = 5) => ({name, size, lastModified: 100});
const statusOf = row => row.children.find(child => child.className === 'attachment-status');

test('duplicate selections are skipped and successful labels persist until sending', async () => {
  const f = fixture((video, ctx) => {
    assert.equal(ctx.els.sendBtn.disabled, true);
    assert.equal(ctx.document.getElementById('upload-toggle').disabled, true);
    return {video_ref: {path: 'uploads/a.mp4'}};
  });
  await f.ctx.uploadVideos([file('a.mp4'), file('a.mp4')]);
  assert.equal(f.calls.length, 1);
  assert.equal(f.list.children.length, 1);
  assert.equal(statusOf(f.list.children[0]).textContent, '✓ 上传成功');
  await f.ctx.uploadVideos([file('a.mp4')]);
  assert.equal(f.calls.length, 1);
  assert.match(statusOf(f.list.children[0]).textContent, /已在上传列表中/);
  assert.equal(f.ctx.els.sendBtn.disabled, false);
  f.ctx.clearUploadLabels();
  assert.equal(f.list.children.length, 0);
  assert.equal(f.ctx.State.uploadEntries.size, 0);
  assert.equal(f.ctx.State.uploadPreviewUrls.size, 0);
  assert.equal(f.calls.at(-1).revoked, 'blob:a.mp4');
});

test('partial failures continue, network failures are uncertain, reuse adds one reference', async () => {
  const f = fixture(video => {
    if (video.name === 'bad.mp4') return {error: Object.assign(new Error('文件过大'), {status: 413})};
    if (video.name === 'unknown.mp4') throw new TypeError('网络中断');
    return {reused: true, video_ref: {path: 'uploads/existing.mp4'}};
  });
  await f.ctx.uploadVideos(['bad.mp4', 'unknown.mp4', 'ok.mp4', 'renamed.mp4'].map(n => file(n)));
  assert.equal(f.calls.length, 4);
  assert.deepEqual(f.list.children.map(n => n.dataset.state), ['error', 'uncertain', 'success', 'success']);
  assert.match(statusOf(f.list.children[1]).textContent, /上传结果未确认/);
  assert.match(statusOf(f.list.children[2]).textContent, /已使用现有文件/);
  assert.equal(f.ctx.els.input.value, '');
  assert.equal(f.ctx.selectedVideoAttachments().length, 1);
  assert.equal(f.ctx.selectedVideoAttachments()[0].path, 'uploads/existing.mp4');
  assert.equal(f.ctx.State.isBusy, false);
  assert.match(f.ctx.els.statusText.textContent, /部分视频/);
});

test('thinking is ephemeral, survives progress movement, and releases its timer', () => {
  const f = fixture();
  const thinking = f.ctx.startThinking();
  assert.equal(f.ctx.els.chat.children[0].children[0].textContent, '思考中...');
  assert.equal(f.timers.size, 1);
  f.ctx.els.chat.appendChild(element());
  thinking.setPhase({type: 'tool_start', message: '正在查看目录…'});
  assert.equal(f.ctx.els.chat.children.at(-1).className, 'thinking-indicator');
  assert.equal(f.ctx.els.chat.children.at(-1).children[0].textContent, '正在查看目录…');
  thinking.setPhase({type: 'model_start'});
  assert.equal(f.ctx.els.chat.children.at(-1).children[0].textContent, '思考中...');
  assert.equal(f.timers.size, 1);
  thinking.stop(); thinking.stop();
  assert.equal(f.timers.size, 0);
  assert.equal(f.listeners.size, 0);
  assert.equal(f.ctx.els.chat.children.length, 1);
});

test('unlocking controls does not overwrite an error state', () => {
  const f = fixture();
  f.ctx.setBusy(true);
  f.ctx.setStatus('error', '模型连接超时');
  f.ctx.setBusy(false);
  assert.equal(f.ctx.els.statusText.textContent, '模型连接超时');
  assert.equal(f.ctx.els.sendBtn.disabled, false);
});

test('attachment cards leave typed text untouched and removing a card does not delete the upload', async () => {
  const f = fixture(() => ({video_ref: {path: 'uploads/a.mp4'}, original_filename: 'a.mp4'}));
  f.ctx.els.input.value = '请标注这些视频';
  await f.ctx.uploadVideos([file('a.mp4')]);
  assert.equal(f.ctx.els.input.value, '请标注这些视频');
  assert.equal(f.ctx.selectedVideoAttachments().length, 1);
  const card = f.list.children[0];
  assert.equal(card.children[0].children[1].src, 'blob:a.mp4');
  card.children.find(child => child.className === 'attachment-remove').onclick();
  assert.equal(f.ctx.selectedVideoAttachments().length, 0);
  assert.equal(f.list.hidden, true);
  assert.equal(f.ctx.els.input.value, '请标注这些视频');
  assert.equal(f.calls.filter(call => call.method).length, 1);
  assert.equal(f.calls[0].method, 'POST');
});

test('sending attachments separately supports both text and attachment-only messages', async () => {
  for (const prompt of ['请标注', '']) {
    const f = fixture(() => ({video_ref: {path: 'uploads/a.mp4'}, original_filename: 'a.mp4'}));
    await f.ctx.uploadVideos([file('a.mp4')]);
    let sent, displayed;
    Object.assign(f.ctx, {
      appendMessage(message) { displayed = message; },
      async streamChat(payload) { sent = payload; return {turns: 1, tool_calls: 0}; },
      applyConversationResult() {}, renderRunResult() {}, clearPasteStash() {}, async loadSessions() {},
    });
    vm.runInContext(source.slice(source.indexOf('async function send()'), source.indexOf('function renderRunResult(')), f.ctx);
    f.ctx.els.input.value = prompt;
    await f.ctx.send();
    assert.equal(sent.prompt, prompt);
    assert.equal(sent.video_attachments[0].path, 'uploads/a.mp4');
    assert.equal(displayed.content, prompt);
    assert.equal(displayed.attachments[0].name, 'a.mp4');
    assert.equal(f.ctx.State.uploadEntries.size, 0);
  }
});

test('send clears thinking on both final response and failure without changing the payload', async () => {
  for (const fail of [false, true]) {
    const f = fixture();
    const rendered = [], payloads = [];
    Object.assign(f.ctx, {
      appendMessage(message) { rendered.push(message); return {querySelector: () => element()}; },
      async streamChat(payload, progress) {
        payloads.push(payload);
        assert.equal(f.timers.size, 1);
        assert.equal(f.ctx.els.statusText.textContent, '处理中');
        progress({type: 'tool_start', message: '正在查看目录…'});
        assert.equal(f.ctx.els.statusText.textContent, '处理中');
        assert.equal(f.ctx.els.chat.children.at(-1).children[0].textContent, '正在查看目录…');
        assert.equal(f.ctx.els.sendBtn.disabled, true);
        progress({type: 'model_start'});
        assert.equal(f.ctx.els.chat.children.at(-1).children[0].textContent, '思考中...');
        if (fail) throw new Error('模型连接超时');
        return {turns: 1, tool_calls: 1};
      },
      applyConversationResult() {}, renderRunResult() {rendered.push('final');},
      clearPasteStash() {}, async loadSessions() {},
    });
    vm.runInContext(source.slice(source.indexOf('async function send()'), source.indexOf('function renderRunResult(')), f.ctx);
    f.ctx.els.input.value = '测试';
    await f.ctx.send();
    assert.deepEqual(Object.keys(payloads[0]).sort(), ['pasted_contents', 'prompt', 'resume_session_id']);
    assert.equal(f.timers.size, 0);
    assert.equal(f.ctx.State.isBusy, false);
    assert.equal(f.ctx.els.statusText.textContent, fail ? '请求失败' : '等待输入');
    assert.equal(rendered.filter(entry => entry.role === 'progress').length, 1);
    if (fail) assert.equal(rendered.find(entry => entry.role === 'error').content, '模型连接超时');
    assert.equal(rendered.includes('final'), !fail);
  }
});
