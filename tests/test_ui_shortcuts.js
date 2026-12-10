/* Isolated UI checks; no production labels. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)?.[1];
assert.ok(script);
const boot = script.search(/document\.addEventListener\('keydown',\s*handleEvaluatorKey\);\s*setupListeners\(\);/);
assert.ok(boot > 0);
const main = {innerHTML: ''}, listeners = {};
const audio = {paused: true, plays: 0, pauses: 0, play() {this.plays++; this.paused = false; return Promise.resolve()}, pause() {this.pauses++; this.paused = true}};
const context = vm.createContext({URL, console, document: {
  getElementById(id) {return ({mainContent: main, sampleAudio: audio, statusDialog: {open: false}})[id] || null},
  querySelector() {return {focus() {}}}, querySelectorAll() {return []},
  addEventListener(name, listener) {listeners[name] = listener}
}});
vm.runInContext(script.slice(0, boot), context);
vm.runInContext('renderEvaluator=()=>{};scheduleDraft=()=>{};saveDraft=async()=>{};toast=message=>{globalThis.lastToast=message};loadNext=async()=>{globalThis.nextCalls=(globalThis.nextCalls||0)+1}', context);
const app = vm.runInContext('app', context);
const fn = name => vm.runInContext(name, context);
const tick = () => new Promise(resolve => setImmediate(resolve));
const key = (value, target = {isContentEditable: false, closest: () => null}) => {
  let prevented = false;
  fn('handleEvaluatorKey')({key: value, target, repeat: false, altKey: false, ctrlKey: false, metaKey: false, preventDefault() {prevented = true}});
  return prevented;
};
(async () => {
  app.user = {role: 'evaluator', username: 'test'};
  app.section = 'single';
  app.item = {target_text: 'Văn bản mục tiêu', audio_url: '/media/test.wav'};
  app.form = fn('defaultForm')();
  assert.equal(app.workflow, 'single_micro_macro');
  assert.match(fn('dockHtml')(), /id="flagSample"/);
  assert.match(fn('evaluatorAside')(), /Các bước thực hiện/);
  assert.match(fn('stageContent')(), /Lỗi đọc và phát âm/);
  assert.match(fn('stageContent')(), /Phát âm chưa rõ/);
  assert.equal(key('ArrowRight'), true);
  await tick();
  assert.equal(app.substep, 0);
  assert.equal(key('1'), true);
  assert.deepEqual([...app.form.reading_pronunciation], ['omission']);
  assert.equal(key('1'), true);
  assert.equal(app.form.reading_pronunciation, null);
  assert.equal(key('0'), true);
  assert.deepEqual([...app.form.reading_pronunciation], []);
  const choiceTarget = {isContentEditable: false, closest: selector => selector === 'button' ? {matches: query => query.includes('[data-micro-none]')} : null};
  assert.equal(key('Enter', choiceTarget), true);
  await tick();
  assert.equal(app.substep, 1);
  assert.equal(key('3'), true);
  assert.deepEqual([...app.form.timing], ['speed']);
  assert.equal(key('Enter'), true);
  await tick();
  assert.equal(app.substep, 2);
  assert.equal(key('0'), true);
  assert.equal(key('Enter'), true);
  await tick();
  assert.equal(app.step, 1);
  for (const [i, name] of ['pause_placement','rhythm_speed','emphasis'].entries()) {
    assert.equal(app.substep, i);
    const markup = fn('stageContent')();
    assert.ok(markup.includes('data-score="' + name + '"'));
    assert.equal(key(String(i)), true);
    assert.equal(app.form[name], i);
    const scoreTarget = {isContentEditable: false, closest: selector => selector === 'button' ? {matches: query => query.includes('[data-score]')} : null};
    assert.equal(key('Enter', scoreTarget), true);
    await tick();
  }
  assert.equal(app.step, 2);
  assert.equal(key('Tab'), false);
  assert.equal(key(' '), true);
  assert.equal(key(' '), true);
  assert.equal(audio.plays, 1);
  assert.equal(audio.pauses, 1);
  assert.equal(key('2'), true);
  assert.equal(app.form.confidence, 'medium');
  app.form.emphasis = null;
  assert.equal(key('Enter'), false);
  app.form.emphasis = 2;
  vm.runInContext("api=async path=>{if(path==='/api/submit'){globalThis.submitCalls=(globalThis.submitCalls||0)+1;return {duration_seconds:1}}return {completed:1,total:3,items:[]}}", context);
  assert.equal(key('Enter'), true);
  assert.equal(key('Enter'), true);
  await tick();
  assert.equal(context.submitCalls, 1);
  assert.equal(app.done, true);
  assert.equal(key('ArrowRight'), true);
  await tick();
  assert.equal(context.nextCalls, 1);
  fn('renderGuide')();
  assert.match(main.innerHTML, /Micro — ghi lỗi cụ thể/);
  assert.match(main.innerHTML, /Macro — đánh giá toàn câu/);
  assert.match(main.innerHTML, /Chấp nhận cách đọc số, tên và chữ viết tắt đã duyệt/);
  assert.doesNotMatch(main.innerHTML, /text_accuracy|naturalness/);
  app.progress = {completed: 1, handled: 2, total: 4, active_session: 1, session_count: 2};
  app.roster = [{position: 1, session: 1, status: 'completed', flagged: false, available: true},
    {position: 2, session: 1, status: 'invalid', flagged: false, available: true},
    {position: 3, session: 1, status: null, flagged: true, available: true},
    {position: 4, session: 2, status: null, flagged: false, available: false}];
  const panel = fn('progressPanelHtml')();
  assert.match(panel, /Tiến độ: 2\/4/);
  assert.doesNotMatch(panel, /Phiên|phiên/);
  assert.doesNotMatch(panel, /data-progress-index="3"[^>]*disabled/);
  for (const state of ['completed','invalid','flagged']) assert.match(panel, new RegExp('progressCell ' + state));
  app.dashboard = {overall: {sample_count: 1, completed_samples: 0, completed_labels: 0, target_labels: 3, missing_labels: 3},
    group_by: 'kind_model',
    evaluators: [], groups: [{group: 'neutral_test-tts', sample_count: 1, completed_samples: 0, completed_labels: 0, target_labels: 3, missing_labels: 3, score_means: {}}]};
  app.dashboardView = 'overview';
  assert.match(fn('dashboardHtml')(), /id="dashboardOpenDetail">Xem chi tiết/);
  assert.match(fn('dashboardHtml')(), /id="dashboardOpenMix">Lịch trộn mẫu/);
  app.dashboardDetail = {group: '', group_by: 'kind_model', available_samples: 1, target_annotations: 3,
    summary: {sample_count: 1, completed_samples: 0, completed_labels: 0, target_labels: 3, missing_labels: 3, score_means: {}, score_distributions: {}, micro_error_counts: {}, micro_no_error_counts: {}, status_counts: {completed: 0, invalid: 0, skipped: 0}},
    samples: [{sample_id: 'neutral_a', kind: 'neutral', model: 'test-tts', group: 'neutral_test-tts', status_counts: {completed: 0, invalid: 0, skipped: 0}, score_means: {}, annotations: []}]};
  app.dashboardView = 'detail';
  assert.match(fn('dashboardHtml')(), /<th>STT<\/th><th>ID<\/th><th>Kind<\/th><th>Model<\/th>/);
  assert.doesNotMatch(fn('dashboardHtml')(), /dashboardFilterForm|analysisStats|Phiếu độc lập|<p /);
  app.dashboardView = 'mixing';
  app.dashboardMix = {session_count: 10, issued: true};
  const mixing = fn('dashboardHtml')();
  assert.match(mixing, /id="mixCount"[^>]*value="10"/);
  assert.match(mixing, /Lưu số phiên/);
  assert.doesNotMatch(mixing, /<table|Vị trí gốc|Thứ tự phát lần đầu/);
  console.log('Micro/Macro, session progress and dashboard settings: OK');
})().catch(error => {console.error(error); process.exitCode = 1});
