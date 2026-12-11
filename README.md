# EasyCode

[![Checks](https://github.com/yycf1/easycode/actions/workflows/ci.yml/badge.svg)](https://github.com/yycf1/easycode/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**pi 式极简编程 agent**（架构学习参考 [badlogic/pi-mono](https://github.com/badlogic/pi-mono)）：给它一个目录和一句任务，它读代码、改文件、在加固容器里跑命令，做完用中文向你总结。手写极简 agent 循环、原生 tool_calls、steering 插话、AGENTS.md 分层定制、JSONL 会话导出。

- **极简循环**（`core/loop.py`，188 行）：模型回复不含工具调用即完成；空回复原样重试一次，再空就以 `empty_response` 如实结束；到步数/花费/时限上限时先追加一条「不要再调用工具」的指令、不带工具再调一次模型交代进度，然后按原上限结束；接口返回 400 时自动折叠历史步重试一次（整次运行至多一次）。所有事件外发，没有任何背后注入的隐藏内容——上下文里有什么，你都能在工作台看到。
- **四工具面**（`tools/`）：read（offset/limit 翻页，没读完会提示「共 N 行，本次显示 a–b 行；继续读用 offset=…」）/ bash（command + timeout）/ edit（old 精确唯一匹配）/ write（新建或整体重写），与 pi 同名同参；ls/grep 是可选加速器，`--tools` 显式开启。重复调用双护栏：连续相同调用 5 次拦下；最近 12 次里同一调用第 3 次拿到完全相同的结果也拦（文件改过、结果变了就不拦）。
- **steering**：agent 运行中随时插话，消息排队，当前工具轮结束、下一次模型调用前自动注入（turn 边界，pi 语义）；停止会话会一并清空队列。
- **continue**：会话结束后在同一会话继续追加指令，完整上下文保留（round+1，预算沿用）；中断会话续跑时自动补齐协议序列。
- **沙箱 bash**：默认 Docker 一次性加固容器（断网、非 root、系统层只读、CPU/内存/进程数受限）；可信目录可切本机直跑（Windows 上优先 Git Bash，找不到再退回 cmd）。Docker 后端启动前探测三种状态（未安装 / 已装未启动 / 镜像未构建），各给一条处理提示。这是相对 pi 默认 YOLO 的刻意差异——pi 作者的建议是"不放心就进容器"，我们直接把容器做成了默认项。
- **分层上下文压缩**（`context.py`）：预算是唯一触发条件——估算没超预算就什么都不做（小任务零干预），超了才按 L1（旧步的超长输出保头尾抽关键行，单行截到 240 字）→ L2（同轮 ≥3 个结果各压到 600 字内附退出码汇总）→ L3（最早的步整步折叠）逐层做，每层做完重新估算，落进预算就停。最新一步的工具结果任何一层都不压——那是模型马上要看的。折叠摘要带参数（`read src/app.py (1-200)`、`bash pytest -q`），步骤编号跨多次折叠递增。上一次调用的真实用量（`prompt_tokens` 与请求字符数）参与预算折算（字符/token 比限制在 1.0–6.0，没有真实用量时按 2.5 估）。30 步、每步约 6KB 输出的任务实测 21.5 万字符 → 3.7 万字符（预算 16000，估法见验证记录）。折叠只按整步做，每次结果都过协议自检，坏协议自动退回原文。
- **会话记忆沉淀**（`memory.py`）：会话进入终态后自动提炼经验（单次最多 3 条，`memory.EXTRACT_ITEMS`；场景/做法/结论/证据），按「全局 + 项目」两层存成 markdown；下次同类任务按「中文两字片段 + 英文单词」的词重合召回，双门槛（共有词 ≥ 2 且得分 ≥ 0.2）挡住假相关，取 top3 注入系统提示。同一键或近重复覆盖写、旧条目进归档，提炼失败静默不影响终态。
- **权限与安全校验**（`policy.py`）：`tests/**`、`pyproject.toml`、`.github/**`、`.env*`、`.git/**` 按路径结构默认只读——命中时先在工作台弹写确认卡（同意后这一轮里再改同一路径不再问；拒绝或超时才把理由回喂给模型自纠；非交互命令行没有确认通道，仍直接拒写）；`rm -rf` / 强推 / `chmod 777` / `curl | sh` 这类危险命令判定带引号感知（引号外没有执行入口就只是普通文字，`echo "rm -rf /"` 只当普通文本）并补全等价写法（`rm -r -f`、`--recursive --force`、`git push -f` 等同样拦），命中转人工确认（工作台弹卡，60 秒不选按拒绝），每轮结束按实际写过的路径做 diff 边界校验（经用户同意写入的不算越界）。
- **会话改动记录**（`changes.py`）：每个会话自动记录改了哪些文件——工作线程在会话开始前与每轮结束各拍一次工作区快照（专用 git 仓库放在数据目录里，绝不碰用户自己的 `.git`），改动清单按两次快照的差异实时计算；逐文件给改前/改后文本对照与统一补丁（二进制只标记），可整体或按路径一键还原成会话开始前的样子（运行中的会话拒绝还原，不合法路径整体拒绝、一个文件不动）；环境里没有 git 时自动降级不影响会话。清单、单文件对照与还原走 `/api/sessions/{id}/changes*` 三个接口；工作台里也有配套界面——顶栏常驻「这次改了什么」入口，有改动就在旁边标数量角标（这次看不了会说明原因），点开是这次改过的文件清单，每个文件可展开看改前/改后的逐行对照，单个文件与全部恢复都走两步确认（先点一下变成「确认」，再点才执行）。
- **环境自检**（`easycode doctor`）：一条命令检查 Python 版本、Git、本机 shell、Docker（引擎与镜像）、模型配置、数据目录，可选加查工作目录；每项给 ok / 提醒 / 不通与一条可操作的修复提示，有不通退出码才是 1（提醒不算失败）；任何情况下输出都不含 API key 的值。
- **AGENTS.md**：全局 `~/.easycode/AGENTS.md` → 项目 `工作区/AGENTS.md` 逐层追加进系统提示；系统提示本体保持 <1000 tokens 的极简。

## 界面一览

| ![欢迎页](docs/images/welcome.png) | ![示例会话](docs/images/session.png) |
|---|---|
| 打开就是一个输入框：给一个目录和一句任务，它读代码、改文件、跑命令，做完用中文向你汇报；还没配模型也能点「打开示例会话」，先看一个真实录制的例子。 | 每个工具调用都摊开给你看：读了哪几行、改前改后的逐行对照、命令的退出码徽标；做完在底部给一张结果卡，这一轮干了什么、花了多少钱一目了然。 |
| ![改动面板](docs/images/changes.png) | ![暗色主题](docs/images/dark.png) |
| 每个会话的改动都有记录：点顶栏「这次改了什么」看清单，逐文件展开对照，确认后单个或一键全部恢复成会话开始前的样子。 | 暗色主题也备好了，侧栏一角一键切换。 |

## 快速运行

```powershell
git clone https://github.com/yycf1/easycode.git
cd easycode
uv sync --frozen --extra dev
docker build -f Dockerfile.runner -t easycode-python:latest .   # 默认后端是 Docker：首次使用前先构建镜像
uv run easycode doctor          # 先做一遍环境体检：哪里没就绪、怎么修，一次说清
uv run easycode serve --port 8767
```

浏览器打开 <http://127.0.0.1:8767>：左侧「＋ 新会话」→ 填工作目录（agent 在这个**真实目录**里读写与执行）与任务 → 发送。没有 Docker 的环境，新建会话时把执行方式选成「直接在本机跑（仅建议可信文件夹）」。运行中输入框直接发送即插话；结束后继续发送即 continue。还没配模型也能先点欢迎页的「打开示例会话」——工作台自带一个真实录制的会话（已抹去本机信息），先看看它怎么干活。

无界面入口：

```powershell
uv run easycode run "修复 utils.py 里所有拼写错误的函数名并运行测试验证" --cwd E:\my-project --backend docker
uv run easycode run "只读检查这个目录" --cwd . --backend local --tools read,ls,grep
```

模型配置：`.env` 里填 `EASYCODE_MODEL / EASYCODE_BASE_URL / EASYCODE_API_KEY`（任何 OpenAI 兼容 Chat Completions 接口，要求支持原生 tool calling）。

可选开关：

| 环境变量 | 默认 | 作用 |
|---|---|---|
| `EASYCODE_CONTEXT_BUDGET` | `16000` | 上下文预算（估算 token，低于 2000 按 2000 处理）；超过预算才触发分层压缩，逐层压到落进预算为止 |
| `EASYCODE_MAX_TOKENS` | `8192` | 模型单次输出的 token 上限（下限 1024，非法值回退 8192）；输出被截断且工具参数坏掉时，回喂「把内容拆小」的自救提示 |
| `EASYCODE_MEMORY` | `1` | 关掉（`0`）就不做终态提炼、也不召回记忆——只想要纯 loop 时用 |
| `EASYCODE_SHELL` | 不设则自动解析 | 本机后端用的 shell 完整路径；不设时 Windows 优先自动找 Git Bash，找不到退回 `cmd /c`（POSIX 用 `/bin/sh`） |
| `EASYCODE_IMAGE` | `easycode-python:latest` | Docker 后端的镜像名；换镜像不影响任何加固参数，镜像仍需预先构建 |

## 上下文成本曲线

`context_stats` / `usage` / `context_compact` 都落在事件流里，脚本直接读库出曲线（不重新调模型）：

```powershell
uv run python scripts/token_curve.py --list                      # 最近会话
uv run python scripts/token_curve.py --session <id> --out curve.csv
```

CSV 逐轮给出：上下文字符数与估算 token、prompt/completion token 增量（累计快照差分）、折叠步数、命中的压缩层级。

## 架构

三层分包，与 pi-mono 一一对应：

| pi | EasyCode | 内容 |
|---|---|---|
| pi-ai | `src/easycode/providers/` | OpenAI 兼容客户端：原生 tool_calls（流式参数拼装）、取消返回部分结果、错误不携带供应商正文、token/费用尽力估算 |
| pi-agent-core | `src/easycode/core/` | 手写极简循环 + 事件外发 + steering 注入 + 显式预算保险丝（steps/cost/seconds，默认宽松） |
| pi-coding-agent | `src/easycode/tools/` `session.py` `prompt.py` `cli.py` | 四工具 + 会话存储（SQLite 事件流，SSE 断线续传）+ AGENTS.md + run/serve CLI |
| （本仓新增）上下文与权限 | `src/easycode/context.py` `memory.py` `policy.py` `runners.py` `doctor.py` `changes.py` | 分层压缩 / 记忆沉淀 / 写保护与确认——纯函数 + 一个接入点；执行后端与进程收尾（`runners.py`）、环境自检（`doctor.py`）、会话改动记录（`changes.py`，快照 / 清单 / 补丁 / 还原） |
| pi-web-ui | `src/easycode/web/` | chat-first 工作台（无框架无构建，纯函数渲染 `render.js` 与编排 `app.js` 分离）：亮暗双主题（三态切换/防闪白）、手写语法高亮（py/js/json/bash/html/css/yaml/diff）、流式 markdown、可折叠工具块 + 行级/词级 diff、插话排队泡、危险命令确认卡、压缩/记忆细线提示、会话搜索/行内重命名、用量明细（逐轮 tokens/成本/步数进度）、改动面板与恢复、SSE 断线指示、Toast |

引擎层（加固 Docker runner、SQLite 会话存储与 steering 原语、供应商牌价表）与 agent 层同仓维护，全部落在 `src/easycode` 一个包里，没有额外依赖或外部服务。

## 沙箱参数（`runners.DockerRunner.command_run`）

每条 bash 命令一个一次性容器，跑完即 `--rm`。超时、取消或输出超限（约 2MB）时整组结束命令及其后代：Windows 上子进程放进作业对象（主线程挂起启动、入作业后再放行，其后派生的所有后代自动同属作业——Git Bash/MSYS 派生的、不在父子链上的后代也逃不掉），`TerminateJobObject` 整组结束，作业不可用时才退回 `taskkill /T`；POSIX 仍是进程组（`killpg`）；最后再 `docker rm -f` 兜底。命令正常结束时不主动收尾留下的后台进程（Git Bash 下 `&` 留下的约半秒内自行结束）。

| 参数 | 取值 | 为什么 |
|---|---|---|
| `--network` | `none` | 断网：模型不能顺手 `pip install` 或把代码传出去 |
| `--read-only` | 开 | 容器根文件系统只读；工作目录是 bind mount，保持可写 |
| `--cap-drop` | `ALL` | 丢掉全部 capability |
| `--security-opt` | `no-new-privileges` | 禁止提权 |
| `--user` | Windows `10001:10001`；POSIX 宿主 `uid:gid` | 非 root；Linux 上以宿主用户身份运行，容器写出的文件属主是宿主用户，自己能改能删 |
| `--cpus` / `--memory` | `1` / `512m` | 一条死循环命令不能拖垮机器 |
| `--pids-limit` | `64` | 挡住 fork 炸弹式的进程爆炸 |
| `--tmpfs /tmp` | `rw,noexec,nosuid,size=64m` | 需要临时空间，但不给可执行权限 |
| `--env` | `PYTHONDONTWRITEBYTECODE=1` | 不让容器往挂载目录里写 `__pycache__` |

本机直跑（`--backend local`，界面里叫「直接在本机跑（仅建议可信文件夹）」）必须显式选择；Windows 上优先用 Git Bash 执行（POSIX 语法直接可用），找不到 Git Bash 再退回 `cmd /c`，`EASYCODE_SHELL` 可显式指定。它会过滤掉环境变量里名字含 `KEY / TOKEN / SECRET / PASSWORD` 的项——它不是隔离，只是"在你自己机器上跑"。Docker 镜像可用 `EASYCODE_IMAGE` 换（默认 `easycode-python:latest`，仍需预构建）。

## 明确不做（与 pi 同款取舍）

MCP、子代理、内置 todo/plan、后台任务管理、会话分支树；记忆也不用向量库（按「中文两字片段 + 英文单词」的词重合召回，双门槛挡假相关，覆盖写去重就够，不引依赖）——"if I don't need it, it won't be built"。

## 文档

- [docs/上下文与权限设计.md](docs/上下文与权限设计.md)：分层压缩、记忆沉淀、权限校验三件事的设计与不变量
- [docs/本机运行方式.md](docs/本机运行方式.md)：bash 在哪跑（Docker / Git Bash / sh）、`EASYCODE_SHELL` / `EASYCODE_IMAGE`、进程收尾与 Docker 三态处理
- [docs/Docker容器隔离速记.md](docs/Docker容器隔离速记.md)：加固参数 ↔ 威胁对照、三态探测、`--read-only` 与可写挂载的分工（Windows/9p 实测）、亲手验证三个失败的学习实验
- [docs/会话改动记录设计.md](docs/会话改动记录设计.md)：会话改动记录（快照 / 清单 / 补丁 / 还原，`changes.py`）的设计与服务层、API 接线
- [docs/验证记录.md](docs/验证记录.md)：各批次的实测记录

## 测试

```powershell
uv run pytest -q
```

376 项（Windows 本机实测 373 passed / 3 skipped），按领域：危险命令判定与只读名单 141 项 / 写保护确认卡 14 项 / doctor 环境自检 35 项 / 循环·协议·steering·上限收尾 26 项 / 本机执行与进程收尾 31 项 / 记忆门槛与去重 18 项 / 上下文压缩 16 项 / 会话改动记录 26 项（模块 17 + 服务层接线 9）/ 工具与重复调用护栏 12 项 / 工作台 API（模型设置、目录选择、重命名等）15 项 / 示例会话导入 4 项 / 引擎 runner 与存储 12 项 / 续跑重建与事件读全 19 项 / 牌价估算 3 项 / 曲线脚本 4 项；`ruff check`、`node --check` 通过。3 条跳过里 2 条是 docker 容器 roundtrip（Docker 引擎可用且 `easycode-python:latest` 镜像已构建时自动启用，运行参数是 `--pull never`，不现拉镜像；CI 的 docker 作业会构建镜像并运行它们），1 条是符号链接用例（环境建不了符号链接时自动跳过）。Windows 专属用例（作业对象收尾、Git Bash 推导、cmd 回退）在 Linux 上跳过。
