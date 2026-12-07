/* ============================================================
   EasyCode — 纯函数渲染模块（T7 拆分）
   职责：escape / markdown（含表格）/ 手写语法高亮 / 行级+词级 diff /
   工具块 HTML 构建。不访问 DOM、不持有状态——app.js 负责编排。
   安全约定：所有动态文本先 escape 再进入 HTML；高亮 tokenizer
   逐段 escape 产出，无注入面。零依赖、无构建。
   ============================================================ */
'use strict';

function escape(text) {
  return String(text ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function relTime(ts) {
  if (!ts) return '';
  const seconds = Math.max(1, Math.round(Date.now() / 1000 - ts));
  if (seconds < 90) return `${seconds}s 前`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m 前`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h 前`;
  return `${Math.round(seconds / 86400)}d 前`;
}
function safeJson(text) {
  try { return JSON.parse(text); } catch { return null; }
}

/* ---------- 手写语法高亮 ----------
   规则按优先级排列（注释→字符串→关键字→数字→函数→…），合并为一个带命名
   分组的大正则；命中哪个分组就是哪类 token，逐段 escape 产出 HTML。
   未覆盖语言返回 null，调用方回退纯色。 */
const HL_RULES = {
  python: [
    ['com', '#.*'],
    ['str', '(?:[rbuf]{0,2})(?:"""[\\s\\S]*?"""|\'\'\'[\\s\\S]*?\'\'\'|"(?:\\\\.|[^"\\\\\\n])*"|\'(?:\\\\.|[^\'\\\\\\n])*\')'],
    ['kw', '\\b(?:False|None|True|and|as|assert|async|await|break|class|continue|def|del|elif|else|except|finally|for|from|global|if|import|in|is|lambda|nonlocal|not|or|pass|raise|return|try|while|with|yield|match|case|self|cls)\\b'],
    ['num', '\\b(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|\\d[\\d_]*(?:\\.[\\d_]+)?(?:[eE][+-]?\\d+)?)\\b'],
    ['func', '\\b[A-Za-z_]\\w*(?=\\s*\\()'],
    ['attr', '@[\\w.]+'],
    ['opr', '[+\\-*/%=<>!&|^~]+'],
  ],
  js: [
    ['com', '//.*|/\\*[\\s\\S]*?\\*/'],
    ['str', '`(?:\\\\.|[^`\\\\])*`|"(?:\\\\.|[^"\\\\\\n])*"|\'(?:\\\\.|[^\'\\\\\\n])*\''],
    ['kw', '\\b(?:const|let|var|function|return|if|else|for|while|do|switch|case|break|continue|default|class|extends|super|new|this|typeof|instanceof|in|of|try|catch|finally|throw|async|await|yield|import|export|from|as|delete|void|static|get|set|null|undefined|true|false|interface|type|enum|readonly|public|private|protected)\\b'],
    ['num', '\\b(?:0[xX][0-9a-fA-F]+|\\d+(?:\\.\\d+)?(?:[eE][+-]?\\d+)?)\\b'],
    ['func', '\\b[A-Za-z_$][\\w$]*(?=\\s*\\()'],
    ['opr', '[+\\-*/%=<>!&|^~?:]+'],
  ],
  json: [
    ['attr', '"(?:\\\\.|[^"\\\\])*"(?=\\s*:)'],
    ['str', '"(?:\\\\.|[^"\\\\])*"'],
    ['kw', '\\b(?:true|false|null)\\b'],
    ['num', '-?\\b\\d+(?:\\.\\d+)?(?:[eE][+-]?\\d+)?\\b'],
  ],
  bash: [
    ['com', '^#!.*|#.*'],
    ['str', '"(?:\\\\.|[^"\\\\])*"|\'[^\']*\''],
    ['var', '\\$\\{[^}]*\\}|\\$[\\w@*?#$!-]+'],
    ['kw', '\\b(?:if|then|else|elif|fi|for|while|until|do|done|case|esac|in|function|select|time|return|exit|local|set|unset|shift|read)\\b'],
    ['func', '\\b(?:echo|printf|cd|ls|cat|grep|sed|awk|rm|cp|mv|mkdir|touch|chmod|export|source|alias|which|git|docker|python|python3|pip|uv|pytest|npm|node|curl)\\b'],
    ['num', '\\b\\d+\\b'],
  ],
  html: [
    ['com', '<!--[\\s\\S]*?-->'],
    ['kw', '</?[A-Za-z][\\w-]*|/?>'],
    ['attr', '[A-Za-z-][\\w-]*(?==)'],
    ['str', '"(?:[^"\\\\]|\\\\.)*"|\'(?:[^\'\\\\]|\\\\.)*\''],
  ],
  css: [
    ['com', '/\\*[\\s\\S]*?\\*/'],
    ['kw', '@[\\w-]+'],
    ['str', '"(?:[^"\\\\]|\\\\.)*"|\'(?:[^\'\\\\]|\\\\.)*\''],
    ['attr', '[a-zA-Z-]+(?=\\s*:)'],
    ['num', '#[0-9a-fA-F]{3,8}\\b|-?\\b\\d+(?:\\.\\d+)?(?:px|em|rem|vh|vw|s|ms|%)?\\b'],
  ],
  yaml: [
    ['com', '#.*'],
    ['attr', '^[ \\t]*[\\w.-]+(?=\\s*:)'],
    ['str', '"(?:\\\\.|[^"\\\\])*"|\'[^\']*\''],
    ['kw', '\\b(?:true|false|null|yes|no|on|off)\\b'],
    ['num', '\\b\\d+(?:\\.\\d+)?\\b'],
  ],
  diff: [
    ['meta', '^(?:diff |index |--- |\\+\\+\\+ ).*$'],
    ['add', '^\\+.*$'],
    ['del', '^-.*$'],
    ['meta', '^@@[^\\n]*$'],
  ],
};
const HL_ALIAS = {
  py: 'python', python: 'python',
  js: 'js', javascript: 'js', jsx: 'js', ts: 'js', tsx: 'js', typescript: 'js', mjs: 'js',
  json: 'json',
  bash: 'bash', sh: 'bash', shell: 'bash', zsh: 'bash', console: 'bash',
  html: 'html', xml: 'html', vue: 'html',
  css: 'css', scss: 'css', less: 'css',
  yaml: 'yaml', yml: 'yaml', toml: 'yaml',
  diff: 'diff', patch: 'diff',
  text: null, txt: null, plain: null,
};
const HL_CACHE = {};
function hlPattern(lang) {
  let re = HL_CACHE[lang];
  if (!re) {
    re = new RegExp(HL_RULES[lang].map(([type, source]) => `(?<${type}>${source})`).join('|'), 'gm');
    HL_CACHE[lang] = re;
  }
  return re;
}
function highlight(code, lang) {
  if (!HL_RULES[lang]) return null;
  const re = hlPattern(lang);
  re.lastIndex = 0;
  let html = '', last = 0, m;
  while ((m = re.exec(code))) {
    if (m[0] === '') { re.lastIndex++; continue; }
    html += escape(code.slice(last, m.index));
    let type = 'opr';
    for (const key in m.groups) { if (m.groups[key] !== undefined) { type = key; break; } }
    html += `<span class="hl-${type}">${escape(m[0])}</span>`;
    last = m.index + m[0].length;
  }
  html += escape(code.slice(last));
  return html;
}

/* ---------- 轻量 markdown（先转义后生成，无注入面；链接/引用/表格） ---------- */
function mdInline(s) {
  return s
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g,
      '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
}
function renderMarkdown(text) {
  const parts = String(text ?? '').split(/```/);
  return parts.map((part, index) => index % 2 ? codeBlock(part) : mdProse(part)).join('');
}
function codeBlock(raw) {
  const nl = raw.indexOf('\n');
  const lang = (nl === -1 ? raw : raw.slice(0, nl)).trim().split(/\s+/)[0].toLowerCase();
  const code = (nl === -1 ? '' : raw.slice(nl + 1)).replace(/\n$/, '');
  const langId = Object.prototype.hasOwnProperty.call(HL_ALIAS, lang) ? HL_ALIAS[lang] : lang;
  const body = langId ? highlight(code, langId) : null;
  const label = lang ? `<span class="md-lang">${escape(lang)}</span>` : '';
  const pre = `<pre class="md-code">${body ?? escape(code)}</pre>`;
  return `<div class="md-wrap"><button class="copy-btn" data-copy>复制</button>${label}${pre}</div>`;
}
function isTableSeparator(row) {
  const cells = row.trim().replace(/^\|/, '').replace(/\|$/, '').split('|');
  return cells.length >= 1 && cells.every((c) => /^\s*:?-+:?\s*$/.test(c));
}
function mdTableBlock(rows) {
  const parse = (row) => row.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => c.trim());
  const header = parse(rows[0]);
  const aligns = parse(rows[1]).map((c) =>
    c.startsWith(':') && c.endsWith(':') ? ' style="text-align:center"'
      : c.endsWith(':') ? ' style="text-align:right"' : '');
  const cell = (content, i, tag) => `<${tag}${aligns[i] ?? ''}>${mdInline(escape(content))}</${tag}>`;
  let html = `<table class="md-table"><thead><tr>${header.map((c, i) => cell(c, i, 'th')).join('')}</tr></thead><tbody>`;
  for (const row of rows.slice(2)) {
    const cells = parse(row);
    html += `<tr>${header.map((_, i) => cell(cells[i] ?? '', i, 'td')).join('')}</tr>`;
  }
  return html + '</tbody></table>';
}
function mdProse(text) {
  let html = '', list = null, quote = null;
  const closeList = () => { if (list) { html += list === 'ul' ? '</ul>' : '</ol>'; list = null; } };
  const closeQuote = () => { if (quote) { html += '</blockquote>'; quote = null; } };
  const lines = String(text ?? '').split(/\r?\n/);
  for (let li = 0; li < lines.length; li++) {
    const raw = lines[li];
    const line = escape(raw.trimEnd());
    /* 表格：连续 | 行且第二行是分隔行才成表，否则按普通段落处理 */
    if (/^\s*\|.*\|\s*$/.test(line)) {
      let j = li;
      while (j < lines.length && /^\s*\|.*\|\s*$/.test(lines[j])) j++;
      const block = lines.slice(li, j);
      if (block.length >= 3 && isTableSeparator(block[1])) {
        closeQuote(); closeList();
        html += mdTableBlock(block);
        li = j - 1;
        continue;
      }
    }
    if (/^#{1,4}\s/.test(line)) { closeQuote(); closeList(); html += `<div class="md-h">${mdInline(line.replace(/^#+\s*/, ''))}</div>`; }
    else if (/^&gt;\s?/.test(line)) { if (!quote) { closeList(); html += '<blockquote class="md-quote">'; quote = true; } html += `<p class="md-p">${mdInline(line.replace(/^&gt;\s?/, ''))}</p>`; }
    else if (/^\s*[-*]\s+/.test(line)) { closeQuote(); if (list !== 'ul') { closeList(); list = 'ul'; html += '<ul class="md-list">'; } html += `<li>${mdInline(line.replace(/^\s*[-*]\s+/, ''))}</li>`; }
    else if (/^\s*\d+[.)]\s+/.test(line)) { closeQuote(); if (list !== 'ol') { closeList(); list = 'ol'; html += '<ol class="md-list">'; } html += `<li>${mdInline(line.replace(/^\s*\d+[.)]\s+/, ''))}</li>`; }
    else if (!line.trim()) { closeList(); closeQuote(); }
    else { closeQuote(); closeList(); html += `<p class="md-p">${mdInline(line)}</p>`; }
  }
  closeList(); closeQuote();
  return html;
}

/* ---------- 行级 diff（LCS + 上下文折叠）+ 词级微高亮 ---------- */
function diffOps(a, b) {
  const CAP = 250;
  if (a.length > CAP || b.length > CAP) return [...a.map(t => ['del', t]), ...b.map(t => ['add', t])];
  const dp = Array.from({ length: a.length + 1 }, () => new Uint16Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i--) for (let j = b.length - 1; j >= 0; j--)
    dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
  const ops = [];
  let i = 0, j = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) { ops.push(['same', a[i]]); i++; j++; }
    else if (dp[i + 1][j] >= dp[i][j + 1]) { ops.push(['del', a[i++]]); }
    else { ops.push(['add', b[j++]]); }
  }
  while (i < a.length) ops.push(['del', a[i++]]);
  while (j < b.length) ops.push(['add', b[j++]]);
  return ops;
}
function diffLineHTML(type, content, isHtml) {
  if (type === 'hunk') return `<div class="diff-line hunk"><span class="diff-gutter">…</span><span class="diff-text">${escape(content)}</span></div>`;
  const sign = type === 'add' ? '+' : type === 'del' ? '−' : ' ';
  const text = isHtml ? content : (escape(content) || '&nbsp;');
  return `<div class="diff-line ${type}"><span class="diff-gutter">${sign}</span><span class="diff-text">${text}</span></div>`;
}
/* 相邻 del/add 行对做词级二次对齐，产出 <del>/<ins> 微高亮 */
function wordTokens(text) {
  return String(text).match(/\w+|\s+|[^\w\s]/g) || [];
}
function wordDiffPair(oldLine, newLine) {
  const a = wordTokens(oldLine), b = wordTokens(newLine);
  if (a.length > 400 || b.length > 400) return null;
  let delHtml = '', addHtml = '';
  for (const [type, tok] of diffOps(a, b)) {
    const esc = escape(tok);
    if (type === 'same') { delHtml += esc; addHtml += esc; }
    else if (type === 'del') delHtml += `<del>${esc}</del>`;
    else addHtml += `<ins>${esc}</ins>`;
  }
  return { del: delHtml, add: addHtml };
}
function renderInlineDiff(oldText, newText, context = 2) {
  const a = String(oldText ?? '').split('\n'), b = String(newText ?? '').split('\n');
  if (a.length && b.length && a[a.length - 1] === '' && b[b.length - 1] === '') { a.pop(); b.pop(); }
  const ops = diffOps(a, b);
  const changed = ops.map(op => op[0] !== 'same');
  const kept = ops.filter((op, index) => {
    if (changed[index]) return true;
    let distance = Infinity;
    for (let k = index - 1; k >= 0 && distance > context; k--) if (changed[k]) distance = index - k;
    for (let k = index + 1; k < ops.length && distance > context; k++) if (changed[k]) distance = Math.min(distance, k - index);
    return distance <= context;
  });
  if (!changed.some(Boolean)) return `<pre class="t-out">${escape(newText)}</pre>`;
  const out = [];
  for (let k = 0; k < kept.length; k++) {
    const [type, text] = kept[k];
    if (type !== 'del') { out.push(diffLineHTML(type, text, false)); continue; }
    /* 收集连续 del 块及其后紧跟的 add 块，逐行配对做词级高亮 */
    let d = k;
    while (d < kept.length && kept[d][0] === 'del') d++;
    let a2 = d;
    while (a2 < kept.length && kept[a2][0] === 'add') a2++;
    const delLines = kept.slice(k, d), addLines = kept.slice(d, a2);
    if (!addLines.length) { out.push(diffLineHTML('del', text, false)); continue; }
    const pairs = Math.max(delLines.length, addLines.length);
    for (let p = 0; p < pairs; p++) {
      const dl = delLines[p], al = addLines[p];
      if (dl && al) {
        const pair = wordDiffPair(dl[1], al[1]);
        out.push(diffLineHTML('del', pair ? pair.del : dl[1], !!pair));
        out.push(diffLineHTML('add', pair ? pair.add : al[1], !!pair));
      } else if (dl) {
        out.push(diffLineHTML('del', dl[1], false));
      } else {
        out.push(diffLineHTML('add', al[1], false));
      }
    }
    k = a2 - 1;
  }
  return `<div class="diff-view">${out.join('')}</div>`;
}

/* ---------- 会话改动面板：纯数据函数（文案/排序/请求体，供 app.js 与测试用） ----------
   注意：这里产出的文案会直接进界面，不得出现专业词汇（快照/git/补丁/patch/API/JSON/diff/后端/接口），
   原因码等原始值绝不回显。 */
const CHANGES_STATUS = {
  added: { label: '新增', cls: 'add' },
  modified: { label: '修改', cls: 'mod' },
  deleted: { label: '删除', cls: 'del' },
};
/* 状态徽标文案：未知状态兜底为「改动」，不抛错 */
function changesStatusInfo(status) {
  return CHANGES_STATUS[status] || { label: '改动', cls: 'mod' };
}
/* 清单展示顺序：新增 → 修改 → 删除，组内按路径排（大小写不敏感，再按原值稳定） */
function sortChangesFiles(files) {
  const order = { added: 0, modified: 1, deleted: 2 };
  return [...(files || [])].sort((x, y) => {
    const ox = order[x.status] ?? 3, oy = order[y.status] ?? 3;
    if (ox !== oy) return ox - oy;
    const lx = String(x.path).toLowerCase(), ly = String(y.path).toLowerCase();
    if (lx !== ly) return lx < ly ? -1 : 1;
    return String(x.path) < String(y.path) ? -1 : String(x.path) > String(y.path) ? 1 : 0;
  });
}
/* 清单超量提示：截断时给出真实总数与当前显示数（上限 500 与后端一致） */
const CHANGES_LIST_LIMIT = 500;
function changesListNote(truncated, total) {
  if (!truncated) return '';
  return `共 ${total} 个，先显示 ${CHANGES_LIST_LIMIT} 个`;
}
/* 入口文案与角标：不可用先说看不了；可看但数量未知引导点开；0 是「还没改」 */
function changesEntryText(count, available) {
  if (!available) return { text: '改动看不了', badge: '' };
  if (count == null) return { text: '看看改动', badge: '' };
  if (count === 0) return { text: '这次还没改文件', badge: '' };
  return { text: `这次改了 ${count} 个文件`, badge: String(count) };
}
/* 单侧截断提示：改前/改后各自提示，顺序固定 */
function changesSideNotes(beforeTruncated, afterTruncated) {
  const notes = [];
  if (beforeTruncated) notes.push('改前的内容太长，只显示了一部分');
  if (afterTruncated) notes.push('改后的内容太长，只显示了一部分');
  return notes;
}
/* 还原请求体：给路径清单按 paths 发，否则按 all 全部还原 */
function restoreRequestBody(paths) {
  if (!Array.isArray(paths) || !paths.length) return { all: true };
  return { paths: paths.map(String) };
}
/* 不可用原因 → 口语说明；绝不回显原始原因码 */
const CHANGES_REASONS = {
  git_not_found: '这台电脑缺少记录改动需要的工具，这次改动看不了。',
  too_many_files: '工作文件夹内容太多，这次改动看不了。',
  timeout: '文件太多，没能在限定时间内整理出改动，先看不了。',
  git_error: '记录改动时出了点问题，这次改动看不了。',
  example: '这是示例会话，没有真实文件可记，改动看不了。',
};
function changesReasonText(reason) {
  return CHANGES_REASONS[reason] || '这次改动没记下来，暂时看不了。';
}
/* 面板副标题：可看时一句话交代范围与数量 */
function changesPanelSub(count) {
  if (count === 0) return '从会话开始到现在，还没有改过文件。';
  if (count == null) return '从会话开始到现在的改动整理不出来。';
  return `从会话开始到现在，改了 ${count} 个文件。恢复后不可撤销，想好再动手。`;
}
/* 单文件对照视图：文本走改前/改后行级对照，读不出文本时回退补丁着色，
   二进制给固定说明。入参是单文件内容接口的响应体。 */
function changesFileCompareHTML(data) {
  if (!data) return '<div class="chg-note">这个文件的内容读不出来，看不了对照。</div>';
  if (data.binary) return '<div class="chg-note">这个文件不是文本，看不了对照。</div>';
  const notes = changesSideNotes(data.before_truncated, data.after_truncated)
    .map((note) => `<div class="chg-note">${note}</div>`).join('');
  let body = '';
  if (data.before_text != null || data.after_text != null) {
    body = renderInlineDiff(data.before_text ?? '', data.after_text ?? '');
  } else if (data.patch != null) {
    const colored = highlight(String(data.patch), 'diff');
    body = `<pre class="md-code chg-patch">${colored ?? escape(String(data.patch))}</pre>`;
  } else {
    return `<div class="chg-compare"><div class="chg-note">这个文件的内容读不出来，看不了对照。</div></div>`;
  }
  return `<div class="chg-compare">${notes}${body}</div>`;
}
/* 清单里一行文件：路径 + 状态徽标 + 恢复按钮；expanded 为 'loading'、对照数据、
   {error} 或 falsy（未展开）。 */
function changesRowHTML(file, expanded) {
  const info = changesStatusInfo(file.status);
  const path = String(file.path);
  const body = !expanded ? ''
    : expanded === 'loading' ? '<div class="chg-body"><div class="chg-note">正在打开对照…</div></div>'
    : expanded.error ? `<div class="chg-body"><div class="chg-note">这个文件的对照打开失败：${escape(String(expanded.error))}</div></div>`
    : `<div class="chg-body">${changesFileCompareHTML(expanded)}</div>`;
  return `<div class="chg-row${body ? ' open' : ''}" data-path="${escape(path)}">` +
    `<button class="chg-toggle" data-toggle="${escape(path)}">` +
    `<span class="chg-caret">${body ? '▾' : '▸'}</span>` +
    `<span class="chg-path mono" title="${escape(path)}">${escape(path)}</span>` +
    `<span class="chg-badge ${info.cls}">${escape(info.label)}</span></button>` +
    `<button class="chg-restore" data-restore="${escape(path)}" title="把这个文件恢复成会话开始前的样子">恢复这个文件</button>` +
    body + '</div>';
}

/* ---------- 结果卡（会话终态的小结卡）：纯数据函数（终态文案映射 / 数据行拼装 /
   事件流扫描），供 app.js 与测试用。这里产出的文案会直接进界面，不得出现专业词汇。 ---------- */
/* 终态 → 口语一句话；未知终态兜底，不抛错 */
const RESULT_HEADLINES = {
  completed: '做完了', error: '出了点问题', cancelled: '停掉了', interrupted: '上次中断了',
  empty_response: '没有收到回复', max_steps: '它到了步数上限', max_cost: '它到了用量上限',
  max_seconds: '它到了时间上限',
};
function resultHeadline(status) {
  return RESULT_HEADLINES[status] || '这一轮结束了';
}
/* 不好看的终态标红（与顶栏状态色的口径一致：completed 之外都算问题） */
function resultHeadIsBad(status) {
  return status !== 'completed';
}
/* 秒 → 短时长：42s / 5m30s / 2h05m */
function resultDuration(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m${String(s % 60).padStart(2, '0')}s`;
  return `${Math.floor(s / 3600)}h${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}m`;
}
/* 数据行：固定顺序「共 N 轮 ｜ M 次调用 ｜ 用时 X ｜ 花费 ¥Y ｜ 改了 Z 个文件」；
   花费估算缺失整段不出现；改动数缺失或为 0 都说「这次没改文件」 */
function resultDataParts(data) {
  const d = data || {};
  const parts = [];
  if (d.round != null) parts.push(`共 ${d.round} 轮`);
  if (d.calls != null) parts.push(`${d.calls} 次调用`);
  if (d.seconds != null) parts.push(`用时 ${resultDuration(d.seconds)}`);
  if (d.cost != null) parts.push(`花费 ¥${Number(d.cost).toFixed(4)}`);
  parts.push(d.changesCount ? `改了 ${d.changesCount} 个文件` : '这次没改文件');
  return parts;
}
/* 结果卡 HTML：首行口语终态 + 一行数据；末段（改动文件）是按钮，点了打开改动面板 */
function resultCardHTML(status, data) {
  const parts = resultDataParts(data);
  const head = `<span class="result-head${resultHeadIsBad(status) ? ' bad' : ''}">${escape(resultHeadline(status))}</span>`;
  const last = parts.length - 1;
  const cells = parts.map((part, i) => i === last
    ? `<button type="button" class="result-files" data-result-files title="点开看看这次改了什么">${escape(part)}</button>`
    : `<span>${escape(part)}</span>`).join('<span class="result-sep">｜</span>');
  return `<div class="result-card">${head}<div class="result-data">${cells}</div></div>`;
}
/* 事件流扫描 → 每轮终态的结果卡数据（历史回放用），按出现顺序返回。
   轮次从 user_message（续跑指令）切分；每轮的调用数/花费取该轮用量累计的最后一条
   （每轮各自从零累计）；改动数取该轮收尾摘要的 count，没有就 null。
   终态事件三种：done（带停止原因）/ interrupted（服务重启）/ error（执行出错）。 */
function resultCardsFromEvents(events) {
  const list = Array.isArray(events) ? events : [];
  const changesByRound = {};
  for (const event of list) {
    if (event && event.kind === 'changes_summary') {
      const data = event.data || {};
      if (data.round != null) changesByRound[data.round] = data.count ?? null;
    }
  }
  const cards = [];
  let round = 1, startTs = null, calls = null, cost = null;
  for (const event of list) {
    if (!event) continue;
    const created = event.created;
    if (startTs == null && created != null) startTs = created;
    if (event.kind === 'user_message') {
      round += 1; startTs = created; calls = null; cost = null;
      continue;
    }
    if (event.kind === 'usage') {
      const data = event.data || {};
      calls = data.calls ?? calls;
      cost = data.cost ?? cost;
    }
    const status = event.kind === 'done' ? (event.data || {}).stop_reason
      : event.kind === 'interrupted' ? 'interrupted'
      : event.kind === 'error' ? 'error' : null;
    if (!status) continue;
    cards.push({
      status, round, calls, cost,
      seconds: startTs != null && created != null ? Math.max(0, created - startTs) : null,
      changesCount: Object.prototype.hasOwnProperty.call(changesByRound, round) ? changesByRound[round] : null,
    });
    startTs = null;  // 本轮到此为止，下一个事件起算下一轮
  }
  return cards;
}

/* ---------- 新会话请求的工具清单：纯函数（对话框开关用） ----------
   输入框有内容就以它为准；为空时按默认四件套（与后端默认一致，见占位提示）。
   勾了「带上文件清单和搜索工具」就在后面补上 ls/grep（后端本来就支持，默认不带），
   已在清单里的不重复加。 */
function newSessionTools(raw, withFileTools) {
  const names = String(raw || '').split(',').map((s) => s.trim()).filter(Boolean);
  const tools = names.length ? names : (withFileTools ? ['read', 'bash', 'edit', 'write'] : []);
  if (withFileTools) {
    for (const name of ['ls', 'grep']) {
      if (!tools.includes(name)) tools.push(name);
    }
  }
  return tools;
}

/* ---------- 欢迎页示例卡（纯函数）：没配模型也能先看一个真实录制的会话 ----------
   按钮点击由 app.js 的事件委托接（静态欢迎区与重画的欢迎区共用同一份文案）。 */
function welcomeExampleCardHTML() {
  return `<div class="welcome-example"><b>先看个例子</b>` +
    `<p>这是一个真实录制的会话，看看它是怎么读代码、改文件、跑命令的。</p>` +
    `<button type="button" id="example-btn" class="primary">打开示例会话</button></div>`;
}

/* ---------- 工具块（pending → result 原位替换，由 app.js 编排） ---------- */
const TOOL_ICONS = { read: '📄', bash: '$', edit: '✎', write: '✚', ls: '▤', grep: '🔍' };
function toolArgsSummary(name, args) {
  if (!args) return '';
  if (name === 'bash') return String(args.command || '').split('\n')[0];
  if (name === 'grep') return String(args.pattern || '');
  if (name === 'read' || name === 'write' || name === 'edit' || name === 'ls') return String(args.path || '');
  return JSON.stringify(args).slice(0, 80);
}
function badge(label, cls) { return `<span class="t-badge ${cls}">${escape(label)}</span>`; }
function toolHeadHTML(data, pending) {
  const icon = TOOL_ICONS[data.name] || '⚙';
  const args = toolArgsSummary(data.name, data.arguments);
  const stateHtml = pending
    ? '<span class="t-state pending">执行中</span>'
    : (data.ok === false ? '<span class="t-state bad">!</span>' : '<span class="t-state ok">✓</span>');
  const secs = !pending && data.seconds != null ? `<span class="t-seconds">${data.seconds}s</span>` : '';
  return `<summary><span class="t-icon">${icon}</span><span class="t-name">${escape(data.name)}</span>` +
    `<span class="t-args mono">${escape(args)}</span>${stateHtml}${secs}</summary>`;
}
function copyWrap(pre) { return `<div class="md-wrap"><button class="copy-btn" data-copy>复制</button>${pre}</div>`; }
function toolBodyHTML(data) {
  const d = data.details || {};
  let html = '';
  if (data.name === 'edit' && d.old != null) {
    html = renderInlineDiff(d.old, d.new ?? (data.arguments && data.arguments.new) ?? '');
  } else if (data.name === 'write') {
    const content = String((data.arguments && data.arguments.content) ?? '');
    if (!d.created && d.before_head != null) html = renderInlineDiff(d.before_head, content);
    else html = `<div class="t-meta">新建文件 · ${escape(String(d.path || ''))}</div>` +
      copyWrap(`<pre class="t-out add-lines">${escape(content)}</pre>`);
  } else if (data.name === 'bash') {
    const flags = [badge(`exit ${d.exit_code ?? '?'}`, d.exit_code === 0 ? 'ok' : 'warn')];
    if (d.timed_out) flags.push(badge('超时', 'bad'));
    if (d.cancelled) flags.push(badge('已取消', 'bad'));
    if (d.output_limited) flags.push(badge('输出太长，已截断', 'bad'));
    html = `<div class="t-badges">${flags.join('')}</div>`;
    if (d.stdout) html += `<div class="t-io"><b>stdout</b>${copyWrap(`<pre>${escape(d.stdout)}</pre>`)}</div>`;
    if (d.stderr) html += `<div class="t-io"><b>stderr</b>${copyWrap(`<pre class="stderr">${escape(d.stderr)}</pre>`)}</div>`;
  } else if (data.name === 'read') {
    html = copyWrap(`<pre class="t-out mono-pad">${escape(data.output || '')}</pre>`);
    if (d.total_lines != null) {
      html += `<div class="t-meta">显示 ${d.start}-${d.end} / 共 ${d.total_lines} 行` +
        (d.truncated ? '（内容太长，已截断）' : '') + `</div>`;
    }
  } else {
    let meta = '';
    if (d.hits != null) meta = `<div class="t-meta">命中 ${d.hits} 处（扫描 ${d.searched_files} 个文件）</div>`;
    html = meta + copyWrap(`<pre class="t-out">${escape(data.output || '')}</pre>`);
  }
  return `<div class="t-body">${html}</div>`;
}
function toolBlockHTML(data, pending) {
  return `<details class="tool-block${pending ? ' pending' : ''}" open>${toolHeadHTML(data, pending)}` +
    (pending ? '<div class="t-body"><span class="pending-note">工具执行中…</span></div>' : toolBodyHTML(data)) + `</details>`;
}
