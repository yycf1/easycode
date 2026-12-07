/* 新会话对话框「带上文件清单和搜索工具」开关：纯函数断言。
   render.js 里 newSessionTools 负责把输入框文本与勾选状态折算成请求的 tools 清单。
   运行：node tests/test_web_dialog_tools.js
   通过时逐条打印用例结论，最后打印「全部断言通过」。 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const source = fs.readFileSync(path.join(__dirname, '..', 'src', 'easycode', 'web', 'render.js'), 'utf8');
const { newSessionTools } = new Function(source + '\nreturn { newSessionTools };')();

(async () => {
  // 1) 不勾选：输入为空 → 空清单（后端按默认四件套处理），行为与从前一致
  assert.deepStrictEqual(newSessionTools('', false), []);
  assert.deepStrictEqual(newSessionTools('  , ', false), []);
  console.log('case1 不勾选且输入为空 → 空清单（默认四件套交给后端），老行为不变 —— 通过');

  // 2) 不勾选：输入了什么就发什么
  assert.deepStrictEqual(newSessionTools('read,bash', false), ['read', 'bash']);
  assert.deepStrictEqual(newSessionTools(' read , bash , ', false), ['read', 'bash']);
  console.log('case2 不勾选且手动填写 → 原样带上（去空白去空项）—— 通过');

  // 3) 勾选且输入为空 → 默认四件套 + ls/grep（顺序固定，不漏不重）
  assert.deepStrictEqual(
    newSessionTools('', true),
    ['read', 'bash', 'edit', 'write', 'ls', 'grep']);
  console.log('case3 勾选且输入为空 → 默认四件套后面补上 ls、grep —— 通过');

  // 4) 勾选且手动填写 → 以填写为准，缺什么补什么，已有的不重复
  assert.deepStrictEqual(
    newSessionTools('read,bash', true), ['read', 'bash', 'ls', 'grep']);
  assert.deepStrictEqual(
    newSessionTools('grep, ls ', true), ['grep', 'ls']);
  assert.deepStrictEqual(
    newSessionTools('read,grep,write,bash,edit,ls', true),
    ['read', 'grep', 'write', 'bash', 'edit', 'ls']);
  console.log('case4 勾选且手动填写 → 补齐缺席的 ls/grep，已有的不重复 —— 通过');

  // 5) 脏输入兜底：null / 非字符串不抛错
  assert.deepStrictEqual(newSessionTools(null, false), []);
  assert.deepStrictEqual(newSessionTools(null, true), ['read', 'bash', 'edit', 'write', 'ls', 'grep']);
  console.log('case5 脏输入兜底：null 当空串处理 —— 通过');

  console.log('全部断言通过');
})().catch((error) => { console.error(error); process.exit(1); });
