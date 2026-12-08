const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../src/gui/static/app.js'), 'utf8');
const reminder = '<system-reminder>Today is 2026-09-20. Scratchpad: /private/path</system-reminder>';

function fixture() {
  const messages = [], tools = [], statuses = [];
  const context = {
    State: {isBusy: false, activeSessionId: null},
    els: {chat: {querySelector: () => null}},
    appendMessage: entry => messages.push(entry),
    appendToolCall: entry => tools.push(entry),
    setBusy: busy => { context.State.isBusy = busy; },
    setStatus: (...status) => statuses.push(status),
    clearChat() {}, renderSessions() {},
  };
  vm.createContext(context);
  vm.runInContext(source.slice(source.indexOf('function isInternalContextEntry('),
    source.indexOf('// Slash commands / skills palette')), context);
  return {context, messages, tools, statuses};
}

test('internal reminders are hidden by message ID or legacy lineage without mutating records', () => {
  const {context, messages} = fixture();
  const entries = [
    {role: 'system', content: 'System instructions'},
    {role: 'user', content: reminder, message_id: 'user_context_0'},
    {role: 'user', content: reminder, metadata: {lineage_id: 'user_context_0'}},
  ];
  const before = JSON.stringify(entries);
  entries.forEach(entry => context.renderTranscriptEntry(entry));
  assert.equal(messages.length, 0);
  assert.equal(JSON.stringify(entries), before);
});

test('user-authored reminder text, ordinary replies and tool results remain visible', () => {
  const {context, messages, tools} = fixture();
  context.renderTranscriptEntry({role: 'user', content: reminder, metadata: {lineage_id: 'user_0'}});
  context.renderTranscriptEntry({role: 'user', content: reminder});
  context.renderTranscriptEntry({role: 'assistant', content: '正常回复'});
  context.renderTranscriptEntry({role: 'tool', name: 'list_dir', content: 'uploads/'});
  assert.deepEqual(messages.map(entry => entry.content), [reminder, reminder, '正常回复']);
  assert.equal(tools[0].result, 'uploads/');
});

test('loading history omits internal context while retaining user messages and resume ID', async () => {
  const {context, messages, statuses} = fixture();
  const stored = {messages: [
    {role: 'user', content: reminder, metadata: {lineage_id: 'user_context_0'}},
    {role: 'user', content: '查看视频进度'},
    {role: 'assistant', content: '任务进行中'},
  ]};
  context.apiGet = async () => stored;
  vm.runInContext(source.slice(source.indexOf('async function openSession('),
    source.indexOf('// Browser-only reset')), context);
  await context.openSession('existing-session');
  assert.deepEqual(messages.map(entry => entry.content), ['查看视频进度', '任务进行中']);
  assert.equal(stored.messages.length, 3);
  assert.equal(context.State.activeSessionId, 'existing-session');
  assert.deepEqual(statuses.at(-1), ['ready', '等待输入']);
});

test('internal context does not become a new user-turn boundary when rendering results', () => {
  const {context, messages} = fixture();
  vm.runInContext(source.slice(source.indexOf('function renderRunResult('),
    source.indexOf('// Tasks view')), context);
  context.renderRunResult({transcript: [
    {role: 'user', content: '请求'},
    {role: 'assistant', content: '已收到请求'},
    {role: 'user', content: reminder, message_id: 'user_context_0'},
    {role: 'assistant', content: '处理完成'},
  ]});
  assert.deepEqual(messages.map(entry => entry.content), ['已收到请求', '处理完成']);
});

test('history renders attachment metadata separately instead of exposing injected video paths', () => {
  const {context, messages} = fixture();
  context.renderTranscriptEntry({role: 'user', content: '请标注\n本条消息附带的视频引用：uploads/a.mp4', metadata: {
    gui_display_content: '请标注', gui_video_attachments: [{name: 'a.mp4', path: 'uploads/a.mp4'}],
  }});
  assert.equal(messages[0].content, '请标注');
  assert.equal(messages[0].attachments[0].name, 'a.mp4');
});
