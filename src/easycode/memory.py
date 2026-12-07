"""会话记忆沉淀：把「这次怎么解决的」变成「下次直接能用」。

三条原则：
1. 只沉淀可复用产物，不搬对话原文——条目五行（场景/做法/结论/证据/更新时间），
   总长可控，也才敢在每次任务开头注入。
2. 召回必须有相关度门槛：共有词至少 2 个且得分 ≥ 0.2 才注入。记忆是提示词，
   噪声记忆比没有记忆更糟——「修复 utils.py 的除零错误」不该被「强推被拒」污染。
3. 提炼失败必须静默：记忆是加法，不能因为一次提炼调用出错把已完成的会话弄成 error。

两层存储：全局层跟着 EasyCode 数据目录走（跨项目），项目层落在
`<workspace>/.easycode/memory.md`（跟着仓库走，天然 .gitignore）。同键（归一化标题 +
做法前 40 字哈希）或近重复（「标题+场景」词集合杰卡德 ≥ 0.6）按覆盖写，旧条目进
archive 而不是直接销毁。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

RECALL_LIMIT = 3          # 一次最多注入几条
RECALL_CHARS = 800        # 注入总量上限（字符）
RECALL_MIN_OVERLAP = 2    # 共有词至少 2 个才候选（1 个两字片段的重合是噪声）
RECALL_MIN_SCORE = 0.2    # 且共有词占任务词的比例不低于 0.2
NEAR_DUP_JACCARD = 0.6    # 标题+场景词集合杰卡德不低于此算近重复，按覆盖处理
EXTRACT_ITEMS = 3         # 一次提炼最多保留 3 条
VIEW_CHARS = 6000         # 喂给提炼模型的摘要上限
MIN_TOOL_ROUNDS = 2       # 少于两轮工具往返的会话不值得花一次模型调用去提炼
TITLE_MAX, ACTION_MAX = 20, 80

HEADER = ("# EasyCode 会话记忆\n\n"
          "<!-- 会话进入终态后自动提炼：每条以 `## 标题` 开头，下接五个固定字段。\n"
          "     手写同样有效——下一次任务会按关键词召回并注入系统提示。 -->\n\n")

EXTRACT_PROMPT = """你是编程会话的经验提炼器。读执行摘要，只输出 JSON 数组（不要代码块、不要解释）。
每个对象字段：title（≤20 字）、scene（触发场景，≤40 字）、action（下次照做的做法，≤80 字）、
conclusion（结论或收益，≤40 字）、scope（global 或 project）。
只写这次真正验证过、下次能直接复用的做法；寒暄、临时路径、一次性的中间结论都不要。
一次最多 3 条；确实没有可复用经验就输出 []。"""

# 虚词表：分词前剔除，纯语气词不该参与召回打分
_STOPWORDS = ("一下", "这个", "那个", "怎么", "如何", "什么", "一个", "然后", "可以",
              "需要", "我们", "这里", "那里", "进行")


def _now() -> str:
    return time.strftime("%Y-%m-%d")


def _normalize(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def _tokens(text: str) -> set[str]:
    """→ {中文两字片段, 英文单词}。连续汉字出两字片段，连续字母数字出小写单词（≥2 字符），
    虚词先剔除。召回打分只认这套词，不再用滑窗 2-gram——那会把无关任务也粘上边。"""
    clean = (text or "").lower()
    for word in _STOPWORDS:
        clean = clean.replace(word, " ")
    tokens: set[str] = set()
    for block in re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+", clean):
        if re.fullmatch(r"[\u4e00-\u9fff]+", block):
            tokens.update(block[index:index + 2] for index in range(len(block) - 1))
        elif len(block) >= 2:
            tokens.add(block)
    return tokens


def _jaccard(first: set[str], second: set[str]) -> float:
    union = first | second
    if not union:
        return 0.0
    return len(first & second) / len(union)


def near_duplicate(first, second, threshold=NEAR_DUP_JACCARD) -> bool:
    """标题归一化后相同，或「标题+场景」词集合杰卡德 ≥ 阈值 → 近重复。"""
    title_a, title_b = _normalize(first.title), _normalize(second.title)
    if title_a and title_a == title_b:
        return True
    return _jaccard(_tokens(f"{first.title} {first.scene}"),
                    _tokens(f"{second.title} {second.scene}")) >= threshold


def dedup_entries(entries, threshold=NEAR_DUP_JACCARD) -> list:
    """同一批条目内部去重：与前面任何一条近重复的只丢弃，保留首条。"""
    kept: list = []
    for entry in entries:
        if any(near_duplicate(entry, other, threshold) for other in kept):
            continue
        kept.append(entry)
    return kept


@dataclass
class Entry:
    title: str
    scene: str = ""
    action: str = ""
    conclusion: str = ""
    evidence: str = ""
    updated: str = ""
    scope: str = "project"      # global（跨项目）/ project（跟仓库走）

    def __post_init__(self):
        self.title = (self.title or "").strip()[:40]
        self.scene = (self.scene or "").strip()[:120]
        self.action = (self.action or "").strip()[:ACTION_MAX * 2]
        self.conclusion = (self.conclusion or "").strip()[:120]
        self.updated = self.updated or _now()
        self.scope = "global" if str(self.scope).strip().lower() == "global" else "project"

    @property
    def key(self) -> str:
        digest = hashlib.sha1(_normalize(self.action)[:40].encode("utf-8")).hexdigest()[:10]
        return f"{_normalize(self.title)}|{digest}"

    def text(self) -> str:
        return " ".join([self.title, self.scene, self.action, self.conclusion])

    def to_markdown(self) -> str:
        return "\n".join([f"## {self.title}",
                          f"- 场景：{self.scene}",
                          f"- 做法：{self.action}",
                          f"- 结论：{self.conclusion}",
                          f"- 证据：{self.evidence}",
                          f"- 更新时间：{self.updated}",
                          f"- 作用域：{self.scope}"])

    def prompt_line(self) -> str:
        tail = f"（来源 {self.evidence}）" if self.evidence else ""
        return f"- {self.title}：{self.action}{tail}"

    @classmethod
    def parse_block(cls, block: str):
        lines = [line.rstrip() for line in block.splitlines() if line.strip()]
        if not lines or not lines[0].startswith("## "):
            return None
        entry = cls(title=lines[0][3:].strip())
        fields = {"场景": "scene", "做法": "action", "结论": "conclusion",
                  "证据": "evidence", "更新时间": "updated", "作用域": "scope"}
        for line in lines[1:]:
            match = re.match(r"^[-*]\s*([^：:]+)[：:]\s*(.*)$", line.strip())
            if not match:
                continue
            name = fields.get(match.group(1).strip())
            if name:
                setattr(entry, name, match.group(2).strip())
        entry.__post_init__()
        return entry if entry.action or entry.scene else None


class MemoryStore:
    """两层记忆文件读写；root 默认 `<data_dir>/memory`（服务层传 settings.data_dir/"memory"）。"""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root is not None else Path.home() / ".easycode" / "memory"
        self.recall_log: list[dict] = []   # 最近一次召回的可观测记录（条数/字数/得分）

    # ---- 路径 ----
    def global_path(self) -> Path:
        return self.root / "global.md"

    def project_path(self, workspace) -> Path:
        return Path(workspace) / ".easycode" / "memory.md"

    def archive_path(self, path: Path) -> Path:
        return path.with_name("memory.archive.md") if path.name == "memory.md" else path.with_name("global.archive.md")

    # ---- 读 ----
    def _load_file(self, path: Path) -> list[Entry]:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        blocks = re.split(r"(?m)^##\s+", text)
        entries = []
        for block in blocks[1:]:
            entry = Entry.parse_block("## " + block)
            if entry:
                entries.append(entry)
        return entries

    def load(self, workspace) -> list[Entry]:
        """全局层在前、项目层在后；同键由项目层覆盖（项目约定优先于通用经验）。"""
        merged: dict[str, Entry] = {}
        for entry in self._load_file(self.global_path()):
            merged[entry.key] = entry
        for entry in self._load_file(self.project_path(workspace)):
            merged[entry.key] = entry
        return list(merged.values())

    # ---- 写 ----
    def append(self, workspace, entries, session_id="") -> dict:
        """入库；与文件里已有条目近重复的按「覆盖」处理：旧条目进归档，不另增一条。"""
        result = {"added": 0, "replaced": 0, "archived": 0}
        for scope in ("global", "project"):
            group = dedup_entries([entry for entry in entries if entry.scope == scope])
            if not group:
                continue
            path = self.global_path() if scope == "global" else self.project_path(workspace)
            existing = {entry.key: entry for entry in self._load_file(path)}
            archived = []
            for entry in group:
                if not entry.title:
                    continue
                entry.evidence = entry.evidence or (f"{session_id}#~" if session_id else "")
                entry.updated = _now()
                hits = [key for key, old in existing.items() if near_duplicate(entry, old)]
                if hits:
                    for key in hits:
                        archived.append(existing[key])
                        del existing[key]
                    result["replaced"] += 1
                else:
                    result["added"] += 1
                existing[entry.key] = entry
            if not existing:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(HEADER + "\n\n".join(entry.to_markdown() for entry in existing.values()) + "\n",
                            encoding="utf-8", newline="\n")
            if archived:
                archive = self.archive_path(path)
                with archive.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write("\n\n".join(entry.to_markdown() for entry in archived) + "\n")
                result["archived"] += len(archived)
        return result

    # ---- 召回 ----
    def recall_scored(self, workspace, task, k=RECALL_LIMIT, max_chars=RECALL_CHARS) -> list[tuple[Entry, float]]:
        """→ [(条目, 得分)]。得分 = 共有词数 / 任务词数；双门槛：共有词 ≥ 2 且得分 ≥ 0.2。
        得分随条目一起返回，供服务层记录「这次到底召回了什么、多相关」。"""
        task_tokens = _tokens(task)
        scored = []
        if task_tokens:
            for entry in self.load(workspace):
                common = len(task_tokens & _tokens(entry.text()))
                if common >= RECALL_MIN_OVERLAP:
                    score = common / len(task_tokens)
                    if score >= RECALL_MIN_SCORE:
                        scored.append((score, entry.updated, entry))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        picked: list[tuple[Entry, float]] = []
        used = 0
        for score, _, entry in scored:
            if len(picked) >= k:
                break
            size = len(entry.prompt_line())
            if picked and used + size > max_chars:
                continue
            picked.append((entry, score))
            used += size
        self.recall_log = [{"entries": len(picked), "chars": used,
                            "scores": [round(score, 3) for _, score in picked]}]
        return picked

    def recall(self, workspace, task, k=RECALL_LIMIT, max_chars=RECALL_CHARS) -> list[Entry]:
        """门槛召回；签名与返回值保持兼容（只要条目，不要得分用这个）。"""
        return [entry for entry, _ in self.recall_scored(workspace, task, k=k, max_chars=max_chars)]


# ---- 提炼 ----------------------------------------------------------------------

def worth_distilling(events) -> bool:
    """只在真跑过工具往返的会话上提炼：单步问答没有可复用流程，白花一次模型调用。"""
    return sum(1 for event in events if event.get("kind") == "tool_result") >= MIN_TOOL_ROUNDS


def _tool_target(name: str, args) -> str:
    """提炼摘要里每个工具值得露出的关键参数：read/write/edit/ls 取路径，
    bash 取命令首行，grep 取搜索词，其余只报工具名。"""
    args = args if isinstance(args, dict) else {}
    if name in ("read", "write", "edit", "ls"):
        return str(args.get("path") or "")
    if name == "bash":
        command = str(args.get("command") or "").strip()
        return command.splitlines()[0].strip() if command else ""
    if name == "grep":
        return str(args.get("pattern") or "")
    return ""


def summary_view(events, limit=VIEW_CHARS) -> str:
    """事件流的摘要视图：助手说了什么 + 工具与关键参数 + 退出码，不喂全文。

    `tool_call` 与它后面的 `tool_result` 配对成一行（`工具 read src/app.py → ok`）——
    只给「工具 ok」时提炼模型看不出这次到底动了哪些文件、跑了什么命令。
    """
    lines, used = [], 0
    pending: list[tuple] = []          # 尚未配对的 tool_call（按发生顺序）
    for event in events:
        kind, data = event.get("kind"), event.get("data") or {}
        line = ""
        if kind == "assistant_message" and (data.get("content") or "").strip():
            line = "助手：" + data["content"].strip().replace("\n", " ")[:300]
        elif kind == "tool_call":
            raw = data.get("arguments")
            try:
                args = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
            except ValueError:
                args = {}
            pending.append((data.get("name"), args))
            continue
        elif kind == "tool_result":
            name, args = pending.pop(0) if pending else (None, None)
            name = str(data.get("name") or name or "?")
            if not isinstance(args, dict):
                args = data.get("arguments") if isinstance(data.get("arguments"), dict) else {}
            code = (data.get("details") or {}).get("exit_code")
            outcome = f"exit {code}" if name == "bash" and code is not None \
                else ("ok" if data.get("ok") else "fail")
            target = _tool_target(name, args)
            line = f"工具 {name}" + (f" {target}" if target else "") + f" → {outcome}"
        elif kind == "steer_applied":
            line = "用户补充：" + str(data.get("text", ""))[:120]
        if not line:
            continue
        if used + len(line) > limit:
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines)


def parse_entries(payload, session_id="") -> list[Entry]:
    """从模型输出里抠 JSON 数组；格式不合法就返回 []（宁缺不脏）。
    同一批内部近重复只留第一条，单次最多 EXTRACT_ITEMS 条。"""
    if not isinstance(payload, str):
        return []
    start, end = payload.find("["), payload.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        items = json.loads(payload[start:end + 1])
    except ValueError:
        return []
    entries = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("标题") or "").strip()[:TITLE_MAX]
        action = str(item.get("action") or item.get("做法") or "").strip()[:ACTION_MAX]
        if not title or not action:
            continue  # 标题与做法是硬性字段，缺了这条就没法召回
        entries.append(Entry(title=title, scene=str(item.get("scene") or item.get("场景") or ""),
                             action=action, conclusion=str(item.get("conclusion") or item.get("结论") or ""),
                             evidence=f"{session_id}#~" if session_id else "",
                             scope=str(item.get("scope") or "project")))
    return dedup_entries(entries)[:EXTRACT_ITEMS]


def extract(client, events, task, session_id="") -> list[Entry]:
    """一次模型调用完成提炼；任何失败都静默返回 []（记忆是加法，不能拖垮终态）。"""
    view = summary_view(events)
    if not view.strip():
        return []
    try:
        message = client.query([{"role": "system", "content": EXTRACT_PROMPT},
                                {"role": "user", "content": f"任务：{task}\n\n执行摘要：\n{view}"}])
    except Exception:
        return []
    return parse_entries((message or {}).get("content") or "", session_id=session_id)
