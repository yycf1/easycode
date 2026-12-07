/* D8：前端"按页读全历史"的纯函数断言。
   仓库无构建工具，前端测试沿用 node --check + 纯函数断言脚本的方式：
   从 app.js 里按花括号配平抽出 loadAllEvents，注入假的取页函数断言翻页行为。
   运行：node tests/test_web_paging.js
   通过时逐条打印用例结论，最后打印「全部断言通过」。 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const source = fs.readFileSync(path.join(__dirname, '..', 'src', 'easycode', 'web', 'app.js'), 'utf8');
const marker = 'async function loadAllEvents(';
const start = source.indexOf(marker);
assert.ok(start >= 0, 'app.js 里找不到 loadAllEvents');
let depth = 0;
let end = -1;
let opened = false;
for (let i = source.indexOf('{', start); i < source.length; i += 1) {
  if (source[i] === '{') { depth += 1; opened = true; }
  else if (source[i] === '}') { depth -= 1; if (opened && depth === 0) { end = i + 1; break; } }
}
assert.ok(end > start, 'loadAllEvents 花括号配平失败');
const loadAllEvents = eval('(' + source.slice(start, end) + ')');

// 造一页事件：从 after+1 开始连续编号，最多 500 条，到 total 为止
function makePage(total, after) {
  const size = Math.max(0, Math.min(500, total - after));
  return Array.from({ length: size }, (_, n) => ({ id: after + 1 + n, kind: 'probe', data: { n: after + n } }));
}

(async () => {
  // 1) 1200 条：请求游标 0 → 500 → 1000，第三页 200 条不足一页即停；拼回顺序正确
  const afters1 = [];
  const all = await loadAllEvents('s1', (id, after) => { afters1.push(after); return makePage(1200, after); });
  assert.deepStrictEqual(afters1, [0, 500, 1000]);
  assert.strictEqual(all.length, 1200);
  assert.ok(all.every((e, i) => e.id === i + 1), '拼接后 id 必须严格递增且无缺漏');
  console.log('case1 页数>1 时继续往后要：1200 条分 3 页读完，请求游标 ' + afters1.join(',') + ' —— 通过');

  // 2) 首页就不满 500（300 条）：只请求一次即停
  const afters2 = [];
  const few = await loadAllEvents('s1', (id, after) => { afters2.push(after); return makePage(300, after); });
  assert.deepStrictEqual(afters2, [0]);
  assert.strictEqual(few.length, 300);
  console.log('case2 单页不足 500 条即停（仅请求 1 次）—— 通过');

  // 3) 空会话：一次空页即停
  const afters3 = [];
  const none = await loadAllEvents('s1', (id, after) => { afters3.push(after); return []; });
  assert.deepStrictEqual(afters3, [0]);
  assert.strictEqual(none.length, 0);
  console.log('case3 空会话不空转（仅请求 1 次即停）—— 通过');

  // 4) 恰好整 500 条：满页会再确认一次，第二页为空即停
  const afters4 = [];
  const exact = await loadAllEvents('s1', (id, after) => {
    afters4.push(after);
    return after === 0 ? makePage(500, 0) : [];
  });
  assert.deepStrictEqual(afters4, [0, 500]);
  assert.strictEqual(exact.length, 500);
  console.log('case4 恰好 500 条时补确认一次后停止（请求游标 ' + afters4.join(',') + '）—— 通过');

  // 5) 永远返回满页：页数上限 400 兜底，不死循环
  const afters5 = [];
  const capped = await loadAllEvents('s1', (id, after) => {
    afters5.push(after);
    return Array.from({ length: 500 }, (_, n) => ({ id: after + 1 + n, kind: 'probe', data: {} }));
  });
  assert.strictEqual(afters5.length, 400);
  assert.strictEqual(capped.length, 400 * 500);
  console.log('case5 永远满页时止步于 400 页上限（请求数 ' + afters5.length + '）—— 通过');

  console.log('全部断言通过');
})().catch((error) => { console.error(error); process.exit(1); });
