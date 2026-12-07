/* 会话改动面板：前端纯函数断言。
   仓库无构建工具，前端测试沿用 node 直跑断言脚本的方式（同 test_web_paging.js）：
   render.js 加载期不碰 DOM（只有声明），整文件包进 Function 里求值后取用被测函数。
   运行：node tests/test_web_changes_panel.js
   通过时逐条打印用例结论，最后打印「全部断言通过」。 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const source = fs.readFileSync(path.join(__dirname, '..', 'src', 'easycode', 'web', 'render.js'), 'utf8');
const {
  changesStatusInfo, sortChangesFiles, changesListNote, changesEntryText, changesSideNotes,
  restoreRequestBody, changesReasonText, changesPanelSub, changesFileCompareHTML, changesRowHTML,
} = new Function(
  source + '\nreturn { changesStatusInfo, sortChangesFiles, changesListNote, changesEntryText,'
  + ' changesSideNotes, restoreRequestBody, changesReasonText, changesPanelSub,'
  + ' changesFileCompareHTML, changesRowHTML };',
)();

// 文案红线：固定文案里不得出现专业词汇（大小写不敏感）
const BANNED = ['快照', 'git', '补丁', 'patch', 'api', 'json', 'diff', '后端', '接口'];
function assertNoBanned(text, where) {
  const lowered = String(text).toLowerCase();
  for (const word of BANNED) {
    assert.ok(!lowered.includes(word), `${where} 出现违禁词「${word}」：${text}`);
  }
}

(async () => {
  // 1) 状态徽标映射：三种已知状态 + 未知状态兜底
  assert.deepStrictEqual(changesStatusInfo('added'), { label: '新增', cls: 'add' });
  assert.deepStrictEqual(changesStatusInfo('modified'), { label: '修改', cls: 'mod' });
  assert.deepStrictEqual(changesStatusInfo('deleted'), { label: '删除', cls: 'del' });
  assert.deepStrictEqual(changesStatusInfo('renamed'), { label: '改动', cls: 'mod' });
  assert.deepStrictEqual(changesStatusInfo(undefined), { label: '改动', cls: 'mod' });
  console.log('case1 状态徽标映射：新增/修改/删除，未知状态兜底「改动」 —— 通过');

  // 2) 清单分组排序：新增 → 修改 → 删除，组内按路径排，原数组不动
  const input = [
    { path: 'b.txt', status: 'deleted' },
    { path: 'src/B.ts', status: 'added' },
    { path: 'a.txt', status: 'modified' },
    { path: 'src/a.ts', status: 'added' },
    { path: 'A.txt', status: 'modified' },
  ];
  const sorted = sortChangesFiles(input);
  assert.deepStrictEqual(sorted.map((f) => f.path + ':' + f.status), [
    'src/a.ts:added', 'src/B.ts:added',
    'A.txt:modified', 'a.txt:modified',
    'b.txt:deleted',
  ]);
  assert.deepStrictEqual(input.map((f) => f.path), ['b.txt', 'src/B.ts', 'a.txt', 'src/a.ts', 'A.txt'],
    '原数组不能被改动');
  assert.deepStrictEqual(sortChangesFiles(null), []);
  console.log('case2 清单排序：新增→修改→删除分组，组内路径排序，不改动原数组 —— 通过');

  // 3) 清单截断提示：截断时报真实总数，未截断不给提示
  assert.strictEqual(changesListNote(true, 620), '共 620 个，先显示 500 个');
  assert.strictEqual(changesListNote(false, 3), '');
  console.log('case3 截断提示：truncated 才给「共 N 个，先显示 500 个」 —— 通过');

  // 4) 入口文案与角标：数量 / 没改 / 看不了
  assert.deepStrictEqual(changesEntryText(3, true), { text: '这次改了 3 个文件', badge: '3' });
  assert.deepStrictEqual(changesEntryText(1, true), { text: '这次改了 1 个文件', badge: '1' });
  assert.deepStrictEqual(changesEntryText(0, true), { text: '这次还没改文件', badge: '' });
  assert.deepStrictEqual(changesEntryText(null, true), { text: '看看改动', badge: '' });
  assert.deepStrictEqual(changesEntryText(null, false), { text: '改动看不了', badge: '' });
  console.log('case4 入口文案：有数报数、没改明说、看不了降级，不弹栈 —— 通过');

  // 5) 单侧截断提示：改前/改后各自提示，都齐才两条
  assert.deepStrictEqual(changesSideNotes(true, false), ['改前的内容太长，只显示了一部分']);
  assert.deepStrictEqual(changesSideNotes(false, true), ['改后的内容太长，只显示了一部分']);
  assert.deepStrictEqual(changesSideNotes(true, true), ['改前的内容太长，只显示了一部分', '改后的内容太长，只显示了一部分']);
  assert.deepStrictEqual(changesSideNotes(false, false), []);
  console.log('case5 单侧截断提示：按侧提示，顺序固定 —— 通过');

  // 6) 还原请求体：给路径走 paths，不给走 all
  assert.deepStrictEqual(restoreRequestBody(['a.txt', 'b.txt']), { paths: ['a.txt', 'b.txt'] });
  assert.deepStrictEqual(restoreRequestBody(['x.txt']), { paths: ['x.txt'] });
  assert.deepStrictEqual(restoreRequestBody(null), { all: true });
  assert.deepStrictEqual(restoreRequestBody([]), { all: true });
  assert.deepStrictEqual(restoreRequestBody([42]), { paths: ['42'] });
  console.log('case6 还原请求体：paths / all 二选一，路径统一转字符串 —— 通过');

  // 7) 不可用原因 → 口语说明；原始原因码与违禁词都不回显
  for (const reason of ['git_not_found', 'too_many_files', 'timeout', 'git_error', 'weird_code']) {
    const text = changesReasonText(reason);
    assert.ok(text.length > 0, '每种原因都要有一句话');
    assert.ok(!text.includes(reason), `口语说明不能回显原始原因码 ${reason}`);
    assertNoBanned(text, `changesReasonText(${reason})`);
  }
  assert.notStrictEqual(changesReasonText('git_error'), changesReasonText('timeout'), '不同原因给不同说明');
  console.log('case7 不可用原因说明：口语化、不回显原因码、无违禁词 —— 通过');

  // 8) 面板副标题与全部固定文案的违禁词扫描
  assert.ok(changesPanelSub(5).includes('5'));
  assert.ok(changesPanelSub(0).includes('还没有改过文件'));
  assert.ok(changesPanelSub(null).includes('整理不出来'));
  const fixedTexts = [
    changesPanelSub(3), changesPanelSub(0), changesPanelSub(null),
    changesListNote(true, 620),
    changesEntryText(3, true).text, changesEntryText(0, true).text,
    changesEntryText(null, true).text, changesEntryText(null, false).text,
    ...changesSideNotes(true, true),
    changesFileCompareHTML({ binary: true }),
    changesFileCompareHTML({ binary: false, before_text: '', after_text: '' }),
    changesFileCompareHTML(null),
    changesRowHTML({ path: 'a.txt', status: 'added' }, 'loading'),
    changesRowHTML({ path: 'a.txt', status: 'added' }, undefined),
  ];
  for (const text of fixedTexts) assertNoBanned(text, '固定文案');
  console.log('case8 面板副标题 + 全部固定文案无违禁专业词汇 —— 通过');

  // 9) 单文件对照视图：文本走行级对照，二进制给说明，截断提示进视图
  const compare = changesFileCompareHTML({
    binary: false, before_text: 'one\ntwo\n', after_text: 'one\n222\n',
    before_truncated: false, after_truncated: true,
  });
  assert.ok(compare.includes('diff-line'), '文本对照要有行级 diff 结构');
  assert.ok(compare.includes('222'));
  assert.ok(compare.includes('改后的内容太长，只显示了一部分'));
  assert.strictEqual(changesFileCompareHTML({ binary: true }).includes('这个文件不是文本，看不了对照'), true);
  const patchView = changesFileCompareHTML({ binary: false, before_text: null, after_text: null, patch: '+ added line' });
  assert.ok(patchView.includes('added line'), '读不出文本时回退对照内容着色');
  assert.ok(changesFileCompareHTML({ binary: false, before_text: null, after_text: null }).includes('读不出来'));
  console.log('case9 单文件对照：行级对照 / 二进制说明 / 截断提示 / 回退着色 —— 通过');

  // 10) 清单行：展开/加载/出错三态，路径与未知词转义，徽标带状态
  const row = changesRowHTML({ path: 'src/app.py', status: 'modified' }, undefined);
  assert.ok(row.includes('src/app.py') && row.includes('修改') && row.includes('恢复这个文件'));
  assert.ok(!row.includes('chg-body'), '未展开不给对照区');
  assert.ok(changesRowHTML({ path: 'a', status: 'added' }, 'loading').includes('正在打开对照…'));
  const failed = changesRowHTML({ path: 'a', status: 'added' }, { error: '没有这种记录' });
  assert.ok(failed.includes('打开失败') && failed.includes('没有这种记录'));
  const evil = changesRowHTML({ path: '<script>&"', status: 'added' }, undefined);
  assert.ok(!evil.includes('<script>'), '路径必须转义后再进 HTML');
  assert.ok(evil.includes('&lt;script&gt;&amp;&quot;'));
  const opened = changesRowHTML({ path: 'a', status: 'deleted' },
    { binary: false, before_text: 'x', after_text: '', before_truncated: false, after_truncated: false });
  assert.ok(opened.includes('chg-row open') && opened.includes('diff-line del'), '展开态有删除行对照');
  console.log('case10 清单行：三态展开、路径转义、状态徽标 —— 通过');

  console.log('全部断言通过');
})().catch((error) => { console.error(error); process.exit(1); });
