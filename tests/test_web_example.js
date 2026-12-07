/* 欢迎页示例会话卡：前端纯函数断言（同 test_web_result_card.js 的直跑方式）。
   render.js 加载期不碰 DOM，整文件包进 Function 里求值后取被测函数；
   另对 index.html 的静态欢迎区做文案一致性核对（两处必须同频）。
   运行：node tests/test_web_example.js
   通过时逐条打印用例结论，最后打印「全部断言通过」。 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const WEB = path.join(__dirname, '..', 'src', 'easycode', 'web');
const source = fs.readFileSync(path.join(WEB, 'render.js'), 'utf8');
const appSource = fs.readFileSync(path.join(WEB, 'app.js'), 'utf8');
const htmlSource = fs.readFileSync(path.join(WEB, 'index.html'), 'utf8');
const { welcomeExampleCardHTML, changesReasonText } = new Function(
  source + '\nreturn { welcomeExampleCardHTML, changesReasonText };',
)();

/* 界面文案红线（同 test_web_copy.js 的违禁词表）：示例卡文案也要过 */
const BANNED = ['上下文', '压缩', '策略', '快照', '补丁', 'token', 'sse', '游标', 'json',
  'api', '接口', '后端', 'provider', '供应商', 'agent', '代理', '沙箱', '回放', '循环'];

(async () => {
  // 1) 示例卡 HTML：标题 / 口语说明 / 按钮齐全，按钮带 id 供事件委托接手
  const html = welcomeExampleCardHTML();
  assert.ok(html.includes('先看个例子'), '标题要有');
  assert.ok(html.includes('这是一个真实录制的会话，看看它是怎么读代码、改文件、跑命令的。'), '口语说明要有');
  assert.ok(html.includes('打开示例会话'), '按钮文案要有');
  assert.ok(html.includes('id="example-btn"') && html.includes('class="primary"'), '按钮 id 与样式');
  assert.ok(!html.includes('<script'), '示例卡不夹带脚本');
  for (const word of BANNED) assert.ok(!html.toLowerCase().includes(word), `示例卡不得出现违禁词「${word}」`);
  console.log('case1 示例卡 HTML：标题/说明/按钮齐全，文案过违禁词表 —— 通过');

  // 2) 静态欢迎区与纯函数同频：index.html 的静态卡带同一份文案与按钮 id
  assert.ok(htmlSource.includes('先看个例子') && htmlSource.includes('打开示例会话'), '静态欢迎区有示例卡');
  assert.ok(htmlSource.includes('id="example-btn"'), '静态按钮 id 一致（事件委托两处通吃）');
  assert.ok(htmlSource.includes('这是一个真实录制的会话，看看它是怎么读代码、改文件、跑命令的。'), '说明文案一致');
  // app.js：欢迎区重画时带上示例卡，按钮接导入端点并打开会话
  assert.ok(appSource.includes('welcomeExampleCardHTML()'), 'showWelcome 重画时带示例卡');
  assert.ok(appSource.includes("'/api/sessions/example'") && appSource.includes('openExampleSession'), '按钮接导入端点');
  console.log('case2 index.html 静态卡与 render.js 同频，app.js 已接线 —— 通过');

  // 3) 改动面板对示例会话的降级文案：example 原因给专用说明，不回显原始原因码
  assert.strictEqual(changesReasonText('example'), '这是示例会话，没有真实文件可记，改动看不了。');
  assert.ok(!changesReasonText('example').includes('example'), '不回显原因码');
  assert.strictEqual(changesReasonText('never_seen'), '这次改动没记下来，暂时看不了。', '未知原因仍走兜底');
  console.log('case3 示例会话改动看不了给专用说明，未知原因兜底不变 —— 通过');

  console.log('全部断言通过');
})().catch((error) => { console.error(error); process.exit(1); });
