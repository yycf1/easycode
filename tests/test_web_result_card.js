/* 会话终态结果卡：前端纯函数断言。
   仓库无构建工具，前端测试沿用 node 直跑断言脚本的方式（同 test_web_changes_panel.js）：
   render.js 加载期不碰 DOM（只有声明），整文件包进 Function 里求值后取用被测函数。
   运行：node tests/test_web_result_card.js
   通过时逐条打印用例结论，最后打印「全部断言通过」。 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const source = fs.readFileSync(path.join(__dirname, '..', 'src', 'easycode', 'web', 'render.js'), 'utf8');
const {
  resultHeadline, resultDuration, resultDataParts, resultCardsFromEvents, resultCardHTML,
} = new Function(
  source + '\nreturn { resultHeadline, resultDuration, resultDataParts, resultCardsFromEvents, resultCardHTML };',
)();

(async () => {
  // 1) 终态文案映射：八种已知终态 + 未知兜底
  assert.strictEqual(resultHeadline('completed'), '做完了');
  assert.strictEqual(resultHeadline('error'), '出了点问题');
  assert.strictEqual(resultHeadline('cancelled'), '停掉了');
  assert.strictEqual(resultHeadline('interrupted'), '上次中断了');
  assert.strictEqual(resultHeadline('empty_response'), '没有收到回复');
  assert.strictEqual(resultHeadline('max_steps'), '它到了步数上限');
  assert.strictEqual(resultHeadline('max_cost'), '它到了用量上限');
  assert.strictEqual(resultHeadline('max_seconds'), '它到了时间上限');
  assert.strictEqual(resultHeadline('weird_state'), '这一轮结束了');
  assert.strictEqual(resultHeadline(undefined), '这一轮结束了');
  console.log('case1 终态文案映射：八种终态各有一句话，未知兜底 —— 通过');

  // 2) 时长格式：秒 / 分秒 / 时分
  assert.strictEqual(resultDuration(0), '0s');
  assert.strictEqual(resultDuration(42), '42s');
  assert.strictEqual(resultDuration(90), '1m30s');
  assert.strictEqual(resultDuration(330), '5m30s');
  assert.strictEqual(resultDuration(3600), '1h00m');
  assert.strictEqual(resultDuration(7540), '2h05m');
  assert.strictEqual(resultDuration(null), '0s');
  assert.strictEqual(resultDuration(-5), '0s');
  console.log('case2 时长格式：42s / 5m30s / 2h05m，空值与负数兜 0 —— 通过');

  // 3) 数据行拼装：固定顺序；费用缺失整段不出现；改动数缺失或 0 都说没改
  assert.deepStrictEqual(
    resultDataParts({ round: 3, calls: 12, seconds: 330, cost: 0.12345, changesCount: 2 }),
    ['共 3 轮', '12 次调用', '用时 5m30s', '花费 ¥0.1235', '改了 2 个文件']);
  assert.deepStrictEqual(
    resultDataParts({ round: 1, calls: 2, seconds: 42, cost: null, changesCount: 0 }),
    ['共 1 轮', '2 次调用', '用时 42s', '这次没改文件']);
  assert.deepStrictEqual(resultDataParts({}), ['这次没改文件']);
  assert.deepStrictEqual(resultDataParts(null), ['这次没改文件']);
  assert.deepStrictEqual(
    resultDataParts({ round: 2, calls: 4, seconds: 10, cost: 1.2, changesCount: null }),
    ['共 2 轮', '4 次调用', '用时 10s', '花费 ¥1.2000', '这次没改文件']);
  console.log('case3 数据行拼装：五段定序，缺花费不给花费段，没改文件明说 —— 通过');

  // 4) 事件流扫描：两轮会话各出一张卡；每轮用量取本轮累计的最后一条；改动数按轮对号
  const events = [
    { id: 1, kind: 'memory_recalled', created: 1000, data: { entries: 1 } },
    { id: 2, kind: 'usage', created: 1001, data: { calls: 2, prompt: 10, completion: 5, cost: 0.5 } },
    { id: 3, kind: 'assistant_message', created: 1005, data: { content: '在做', tool_calls: [] } },
    { id: 4, kind: 'done', created: 1010, data: { stop_reason: 'completed' } },
    { id: 5, kind: 'changes_summary', created: 1011, data: { round: 1, count: 3 } },
    { id: 6, kind: 'diff_summary', created: 1012, data: {} },
    { id: 7, kind: 'user_message', created: 2000, data: { text: '继续' } },
    { id: 8, kind: 'usage', created: 2005, data: { calls: 5, prompt: 20, completion: 9, cost: 1.2 } },
    { id: 9, kind: 'error', created: 2020, data: { message: '断了' } },
  ];
  const cards = resultCardsFromEvents(events);
  assert.strictEqual(cards.length, 2);
  assert.deepStrictEqual(cards[0], {
    status: 'completed', round: 1, calls: 2, cost: 0.5, seconds: 10, changesCount: 3 });
  assert.deepStrictEqual(cards[1], {
    status: 'error', round: 2, calls: 5, cost: 1.2, seconds: 20, changesCount: null });
  console.log('case4 事件流扫描：两轮各一张卡，轮次/用量/用时/改动数按轮切分 —— 通过');

  // 5) 单事件边界：中断没有收尾摘要（改动数 null）、没有用量（调用/花费 null）
  const [interrupted] = resultCardsFromEvents([
    { id: 1, kind: 'interrupted', created: 500, data: { reason: 'server_restart' } },
  ]);
  assert.deepStrictEqual(interrupted, {
    status: 'interrupted', round: 1, calls: null, cost: null, seconds: 0, changesCount: null });
  const [limit] = resultCardsFromEvents([
    { id: 1, kind: 'usage', created: 10, data: { calls: 3, cost: null } },
    { id: 2, kind: 'done', created: 70, data: { stop_reason: 'max_seconds' } },
    { id: 3, kind: 'changes_summary', created: 71, data: { round: 1, count: 0 } },
  ]);
  assert.deepStrictEqual(limit, {
    status: 'max_seconds', round: 1, calls: 3, cost: null, seconds: 60, changesCount: 0 });
  console.log('case5 边界：中断轮改动数缺失、花费缺失不虚报，0 个改动按 0 记 —— 通过');

  // 6) 空事件流与脏输入：不抛错，给空数组
  assert.deepStrictEqual(resultCardsFromEvents([]), []);
  assert.deepStrictEqual(resultCardsFromEvents(null), []);
  assert.deepStrictEqual(resultCardsFromEvents([null, {}]), []);
  console.log('case6 空事件流 / 脏输入：返回空数组，不抛错 —— 通过');

  // 7) 结果卡 HTML：首行 + 数据段都在，改动段是可点开的按钮，未知终态兜底不标红口径正确
  const html = resultCardHTML('completed', { round: 1, calls: 2, seconds: 42, cost: null, changesCount: 5 });
  assert.ok(html.includes('做完了'), '首行要有终态口语');
  assert.ok(html.includes('共 1 轮') && html.includes('2 次调用') && html.includes('用时 42s'), '数据行完整');
  assert.ok(!html.includes('花费'), '花费缺失不出现在卡里');
  assert.ok(html.includes('data-result-files') && html.includes('改了 5 个文件'), '改动段可点开');
  assert.ok(!html.includes('result-head bad'), 'completed 不标红');
  const bad = resultCardHTML('max_cost', { changesCount: null });
  assert.ok(bad.includes('它到了用量上限') && bad.includes('这次没改文件'));
  assert.ok(bad.includes('result-head bad'), '非 completed 终态标红');
  const evil = resultCardHTML('completed', { round: '<img>' });
  assert.ok(!evil.includes('<img>'), '数字段也要转义');
  console.log('case7 结果卡 HTML：文案齐全、改动段是按钮、标红与转义口径正确 —— 通过');

  console.log('全部断言通过');
})().catch((error) => { console.error(error); process.exit(1); });
