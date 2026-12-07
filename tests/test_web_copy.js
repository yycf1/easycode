/* 界面文案红线：违禁词扫描（专业词汇不上界面）。
   思路沿用 test_web_changes_panel.js 的固定文案违禁词断言，扩大到全部界面字符串：

   - index.html：用户可见文本（标签间文字）+ title/placeholder/aria-label 属性值；
   - app.js：字符串字面量（含跨行模板字符串）里的中文文案；
   - render.js：字符串字面量（模板字符串按行配对——本文件里的语法高亮规则正则
     自带反引号，不能整文件扫描，逐行配对即可）里的中文文案；
   - service.py / api.py：ValueError / HTTPException 的字面量参数（就是 400/409
     的 detail，用户看得到）；
   - model_config.py：服务商 name/note 与连接测试 message（会显示在模型设置里）。

   豁免口径（只扫字面量，转述位置不扫）：
   - ${...} / {...} 插值先剥掉再扫——插值是后端返回值的原样转述位置（如 toast 里
     的 error.message、错误卡的 data.message），按既有口径不改写；
   - 看起来像链接/示例地址的字符串（含 "://"）按数据看待，不扫；
   - 代码注释不扫（注释不受文案红线约束）。

   运行：node tests/test_web_copy.js
   通过时打印各文件扫描结论与豁免样本，最后打印「全部断言通过」。 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const WEB = path.join(__dirname, '..', 'src', 'easycode', 'web');
const read = (p) => fs.readFileSync(p, 'utf8');

/* 违禁词表（大小写不敏感）：界面文案不得出现的专业词汇 */
const BANNED = ['上下文', '压缩', '策略', '快照', '补丁', 'token', 'sse', '游标', 'json',
  'api', '接口', '后端', 'provider', '供应商', 'agent', '代理', '沙箱', '回放', '循环'];

/* ${...} 与 {...} 插值剥掉：转述位置豁免 */
function stripInterpolation(text) {
  return String(text).replace(/\$\{[^}]*\}/g, '').replace(/\{[^}]*\}/g, '');
}

function findBanned(text, where, problems) {
  const raw = String(text);
  if (raw.includes('://')) return;  // 链接/示例地址按数据看待
  const lowered = stripInterpolation(raw).toLowerCase();
  for (const word of BANNED) {
    if (lowered.includes(word)) {
      problems.push(`${where} 出现违禁词「${word}」：${raw.trim().slice(0, 90)}`);
    }
  }
}

/* 行内单/双引号字面量 + （可选）整文件模板字符串；返回 { text, line } */
function jsLiterals(source, { multilineTemplates }) {
  const out = [];
  const lineRe = /'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`/g;
  source.split('\n').forEach((line, index) => {
    let m;
    lineRe.lastIndex = 0;
    while ((m = lineRe.exec(line))) out.push({ text: m[0].slice(1, -1), line: index + 1 });
  });
  if (multilineTemplates) {
    // app.js 的反引号只在模板字符串里出现（语法高亮正则的反引号在 render.js），
    // 整文件配对能取到跨行模板（欢迎语）；逐行的那个取不到跨行文案。
    const tplRe = /`(?:\\.|[^`\\])*`/g;
    let t;
    while ((t = tplRe.exec(source))) out.push({ text: t[0].slice(1, -1), line: 0 });
  }
  return out;
}

/* Python：去掉文档字符串与注释行，只取代码里双引号字面量 */
function pyLiterals(source) {
  const stripped = source.replace(/"""[\s\S]*?"""|'''[\s\S]*?'''/g, '');
  const out = [];
  stripped.split('\n').forEach((line, index) => {
    if (line.trim().startsWith('#')) return;
    const re = /"(?:\\.|[^"\\\n])*"/g;
    let m;
    while ((m = re.exec(line))) out.push({ text: m[0].slice(1, -1), line: index + 1 });
  });
  return out;
}

/* index.html：用户可见文本 + title/placeholder/aria-label 属性值 */
function htmlVisible(source) {
  const withoutScript = source.replace(/<script[\s\S]*?<\/script>/gi, '');
  const attrs = [];
  const attrRe = /(?:title|placeholder|aria-label)="([^"]*)"/gi;
  let m;
  while ((m = attrRe.exec(withoutScript))) attrs.push({ text: m[1], line: 0 });
  const text = withoutScript
    .replace(/<link\b[^>]*>/gi, '')
    .replace(/<meta\b[^>]*>/gi, '')
    .replace(/<[^>]+>/g, '\n');
  return text.split('\n').map((t) => ({ text: t, line: 0 })).concat(attrs);
}

(async () => {
  const problems = [];
  const scanned = [];
  const exemptions = [];

  const jobs = [
    { file: 'index.html', items: htmlVisible(read(path.join(WEB, 'index.html'))), cjkOnly: false },
    { file: 'app.js', items: jsLiterals(read(path.join(WEB, 'app.js')), { multilineTemplates: true }), cjkOnly: true },
    { file: 'render.js', items: jsLiterals(read(path.join(WEB, 'render.js')), { multilineTemplates: false }), cjkOnly: true },
    { file: 'service.py', items: pyLiterals(read(path.join(__dirname, '..', 'src', 'easycode', 'service.py'))), cjkOnly: true },
    { file: 'api.py', items: pyLiterals(read(path.join(__dirname, '..', 'src', 'easycode', 'api.py'))), cjkOnly: true },
    { file: 'model_config.py', items: pyLiterals(read(path.join(__dirname, '..', 'src', 'easycode', 'model_config.py'))), cjkOnly: true },
  ];
  for (const job of jobs) {
    let count = 0;
    for (const item of job.items) {
      const raw = String(item.text);
      if (job.cjkOnly && !/[\u4e00-\u9fff]/.test(stripInterpolation(raw))) continue;
      if (raw.includes('://')) { exemptions.push(`${job.file}: ${raw.trim().slice(0, 50)}`); continue; }
      count += 1;
      findBanned(raw, `${job.file}:${item.line || '?'}`, problems);
    }
    scanned.push(`${job.file} 扫了 ${count} 条用户可见文案`);
  }

  // 扫描器自检：拆掉插值、链接豁免、违禁词命中，三条路径都要活着
  const probe = [];
  findBanned('花费 ${cost} 元', 'probe', probe);
  assert.deepStrictEqual(probe, [], '插值剥离后不该命中');
  findBanned('示例 https://api.example.com/v1', 'probe', probe);
  assert.deepStrictEqual(probe, [], '链接地址要豁免');
  findBanned('这里是快照', 'probe', probe);
  assert.strictEqual(probe.length, 1, '违禁词要能命中');
  assert.ok(probe[0].includes('快照'), '报错要指出命中的词');
  console.log('case1 扫描器自检：插值剥离 / 链接豁免 / 命中报错，三条路径都通 —— 通过');

  // 豁免样本要真的存在：链接豁免至少护住模型设置的示例地址
  assert.ok(exemptions.some((line) => line.includes('api.example') || line.includes('deepseek')),
    `示例地址应走豁免，实际豁免样本：${exemptions.join('；')}`);
  console.log(`case2 链接豁免样本 ${exemptions.length} 条（如：${exemptions[0]}）—— 通过`);

  // 全量扫描：违禁词必须为零命中
  for (const line of scanned) console.log(`case3 ${line}`);
  if (problems.length) {
    console.error(`\n扫出 ${problems.length} 条违禁文案：`);
    for (const line of problems) console.error(`  - ${line}`);
    process.exit(1);
  }
  assert.ok(scanned.length === 6, '六个文件的扫描都得跑过');

  console.log('全部断言通过');
})().catch((error) => { console.error(error); process.exit(1); });
