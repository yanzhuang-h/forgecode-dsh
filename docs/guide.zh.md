# ForgeCode · dsh 使用指南

ForgeCode 是面向日常开发者的终端编程助手。可以先读懂代码，审查修改，运行测试，再从上次中断的地方继续。当前提供三种编程工作方式和一套[独立评测命令](#对比模型与工具策略)。

- `jobs` 用于后台团队评审，可把方案交给前台修复。参见[版本路线](roadmap.zh.md)。
- `chat` 用于多轮编程。每次写入都需要你明确批准。你可以随时导出待审查补丁。
- `repair` 用于有明确失败用例的 Python 项目。只有通过独立检查才会导出补丁。`demo` 可以离线复现这条流程。

## 安装和升级验证

v1.0.0 已在 Linux x86-64 的 Python 3.11 和 3.12 上验证。需要 Git 和 Python 的 venv 模块。使用 WSL2 时，建议在 Linux 主目录下操作。Windows 挂载目录可能无法保留私有权限。在新的目录里创建虚拟环境，首次安装通常需要联网。

~~~sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install https://github.com/yanzhuang-h/forgecode-dsh/releases/download/v1.0.0/forgecode_dsh-1.0.0-py3-none-any.whl
python -m pip check
forgecode-dsh --version
forgecode-dsh doctor
forgecode-dsh demo --retry --out runs/first-demo
forgecode-dsh trace runs/first-demo --html runs/first-demo/trace.html
git apply --check --verbose --directory=runs/first-demo/original runs/first-demo/changes.patch
~~~

如果已下载并解压源码包，在源码根目录用 `python -m pip install .` 替换上述安装 wheel 的命令。重复试跑请换一个新的输出目录。

预期版本为 `1.0.0`。本地演示不需要 API Key。第一轮为 `repair_failed`，因为初稿把已取消的请求算作执行过。第二轮为 `accepted`，三个独立验收测试通过。打开 `runs/first-demo/trace.html` 核对两轮轨迹，最后一条命令只检查补丁是否适用于原样例。

升级前先退出聊天，让后台任务到达暂停或完成状态。保留旧虚拟环境，在另一个虚拟环境安装新版本。使用相同的 Linux 用户和 `XDG_STATE_HOME` 查看已有状态。跨版本的合成演练从 0.9.2rc1 恢复到 1.0.0，覆盖会话历史、项目记忆、待审补丁、暂停任务和评测记录。没有更改旧项目的源文件。对于更早的版本，建议先备份私有状态，并在副本中测试恢复。

| 遇到的情况 | 处理方式 |
| --- | --- |
| 忘记会话编号 | 离线运行 `forgecode-dsh sessions`。它按保存时间列出编号，不打开对话正文 |
| 恢复时发现上轮中断 | 先用 `:diff` 查看改动，再决定是否继续。不会自动重发上次请求 |
| 目录权限不符合要求 | 核对所有者和目录位置。会话编号目录需要私有权限，父目录只允许所有者写入。请勿批量修改整个主目录权限 |
| 旧评测续跑提示版本变化 | `eval report` 仍可查看结果。用原环境续跑，或换新目录重建对照，保留原检查点 |
| 模型已经说修好了 | 查看 `:status` 和 `:test`。聊天导出的 `review.patch` 仍需审查。`repair` 必须通过宿主验证才会导出补丁 |

更多细节见[安装与故障排查](installation.md)。`doctor --json` 可供自动化检查使用。它不会发起在线请求或验证账户余额。


## 离线运行一次双轮修复

在当前版本安装好后，执行 `forgecode-dsh demo --retry`。本地脚本先给出一个仍会误计取消请求的修改。宿主运行 pytest，把新出现的失败用例和断言交回同一个 dsh 会话。第二轮需要重新批准写入，离线演示默认自动批准。加 `--ask` 可逐次手动审批。加 `--max-attempts 1` 可单独查看首轮失败，预期退出码为 1。

查看输出目录的 `report.json` 和 `attempt-01/after.log`、`attempt-02/after.log`。`attempts` 按顺序记录每轮修改、工具请求、审批与测试。`events.jsonl` 的 `attempt` 标识轮次。脚本预设了修复动作，工具、审批和 pytest 实际执行。

## 查看与对比执行轨迹

ForgeCode 在 `demo`、`repair` 输出目录及 `chat` 会话目录中保存 `trace.json`。终端的 `:trace` 仍会显示本地会话摘要。以下命令不需要密钥，不会发送模型请求。

~~~sh
forgecode-dsh demo --retry --out runs/two
# 对照组仅保留未完成的第一轮，预期退出码为 1
forgecode-dsh demo --retry --max-attempts 1 --out runs/one
forgecode-dsh trace runs/two --compare runs/one --html comparison.html
~~~

用浏览器直接打开 `comparison.html`。选择“第 1 轮”，在“事件明细”中选“测试”和“仅看异常”，即可查看复测和独立验收的失败计数。选择“第 2 轮”可查看复用运行时后的工具请求、重新审批和回归验证。点击时间线色块会显示该事件的起点与耗时。切换到“对照运行”可查看单轮的结果。输出文件必须使用新名称。

- 修复按本次运行经过的时间记录。聊天按每轮操作和宿主测试的活跃时间记录，跳过等待用户下一次输入的时间。不同类别的时间区间可能重叠。一次工具请求可能被拒绝，没有进入实际执行函数。
- 模型区间从步骤开始或上次尝试结束算到收到模型事件，可能包括上下文准备和退避。只凭它无法推算网络延迟。审批等待可与工具请求重叠。相对时间精确到毫秒，不足一毫秒可能显示为零。
- `--json` 导出结构化轨迹。`--input-rate` 与 `--output-rate` 用于手动指定每百万 Token 的单价。若报告缓存用量，按需加 `--cache-read-rate`、`--cache-write-rate`。所有单价使用同一币种。缺少必要用量、单价或存在未完成尝试时，估算留空。推理 Token 已包含在输出中。
- 轨迹只保存限定标签、计数和相对时间，仍包含操作顺序和用量信息。不要直接分享整个运行目录，原始日志、代码补丁和聊天历史可能包含敏感信息。旧版没有记录的历史轨迹无法回填。

## 后台团队评审与恢复

v0.6 可以把一次 Python 问题调查放到后台。退出发起命令的终端后可以用另一个终端继续检查，只要 Linux 或 WSL 实例仍在运行。先用合成项目离线试一遍。复制第一条命令打印的 12 位编号，替换下方的 ID。

~~~sh
forgecode-dsh jobs start --sample --pause-after analysis
job=ID
forgecode-dsh jobs wait "$job"
forgecode-dsh jobs status "$job" --json
forgecode-dsh jobs resume "$job"
forgecode-dsh jobs wait "$job"
forgecode-dsh jobs result "$job"
forgecode-dsh demo --review-job "$job" --retry
~~~

第一条命令返回后，宿主在独立副本运行 pytest。源码和测试两个角色并行查找证据。第一次 wait 会等到这两份报告都保存好。恢复时只需启动汇总角色。result 显示它提出的修复方案。最后一条命令在新的前台演示里使用方案，重新复现问题、修改代码并验证。离线演示使用真实工具和脚本决策。演示改动默认自动批准，加 `--ask` 可手动审批。

| 操作 | 行为 |
| --- | --- |
| `jobs list` 和 `jobs status ID` | 查看任务、步骤依赖及尝试次数。括号中的次数表示阶段启动记录 |
| `jobs pause ID` | 请求当前批次结束后暂停。已进入最后汇总阶段时可能直接完成。启动时也可用 `--pause-after baseline` 或 `--pause-after analysis` |
| `jobs wait ID --timeout 60` | 等待至完成、暂停或停止。等待超时不会取消后台任务 |
| `jobs cancel ID` | 终止当前批次，任务进入不可恢复的取消状态。用 wait 确认终态 |
| `jobs resume ID --timeout 300` | 从已保存的检查点重试未完成步骤，可调整每个步骤的超时。多次同时恢复仅允许一个运行者 |
| `jobs result ID` | 显示汇总方案。完成评审时仍未修改项目或通过补丁验收 |

真实项目需要可信的 Python 仓库和 `tests/` 目录。宿主运行 pytest 时具有本机权限。请先审查项目和测试，勿使用包含敏感信息的项目。下列在线操作要求设置 `DEEPSEEK_API_KEY`。项目源码、问题、测试结果和分析文本可能发给 DeepSeek，可能产生费用。

~~~sh
repo=/path/to/trusted-project
forgecode-dsh jobs start --repo "$repo" --task "定位失败的测试，提出修复与回归方案" \
  --trust-tests --send-to-deepseek
job=ID
forgecode-dsh jobs wait "$job"
forgecode-dsh jobs result "$job"
forgecode-dsh repair "$repo" --task "修复失败测试并增加回归用例" \
  --review-job "$job" --send-to-deepseek
~~~

- 恢复真实项目时需再次显式传入 `--trust-tests --send-to-deepseek`。使用原先保存的快照。不会自动重新读取当前仓库。暂停或中断前已提交的模型请求可能已产生费用。未完成的角色会从头执行。
- 申请 `--working-tree` 时，评审和前台修复要使用相同选项。提交、导入方式、Python 路径、文件名、内容和权限都要匹配。若项目变化，应新建评审。首轮修复将方案作为参考数据，最多占附件预算的三分之一。模型仍需申请每次写入。方案不能替代测试结果。
- 状态、明文快照和模型历史保存在 `$XDG_STATE_HOME/forgecode-jobs/ID`，默认根目录为 `~/.local/state`。请保护这个目录。密钥不会作为任务配置保存。只读工具限制无法隔离恶意 pytest。执行 `forgecode-dsh trace 任务目录 --html team.html` 可查看各角色时间线。已保存的轨迹不包含报告正文。
- 运行锁由调度进程和活动子进程共同持有。意外退出后，等旧进程释放锁，执行 `jobs status ID` 可识别中断，再显式恢复。恢复粒度为已保存的阶段。暂停时间不计入活跃时长。强制终止时未保存的时长和工具事件可能缺失。

## 对比模型与工具策略

`eval` 运行完整的 Python 修复流程。较早的 `benchmark` 命令继续用于比较日志预览。第一次可以只运行标签去重这一题，两组都使用 dsh 原生工具输出。

~~~sh
forgecode-dsh eval list
forgecode-dsh eval run --case tag-dedup --policy native --out runs/pair
forgecode-dsh eval report runs/pair
~~~

在浏览器打开 `runs/pair/index.html`。点击“公开通过”相关的失败筛选项，进入对应的执行轨迹。两个脚本都会修改代码并补一条回归测试。只做普通小写转换的方案会漏掉 Unicode 等价写法，因而无法通过独立测试。

完整的离线评测使用缓存过期、标签去重、队列排序、超时换算四个合成任务。每次从原始故障开始，模型会话关闭后才运行独立测试。可以分批执行。

~~~sh
forgecode-dsh eval run --out runs/suite --repeats 2 --seed 42 --limit 4
forgecode-dsh eval resume runs/suite
forgecode-dsh eval report runs/suite --json
~~~

- 默认每次重复包括 4 个任务、2 个脚本和 2 种工具策略，共 16 次修复。两次重复共 32 次。`--limit 4` 只限制本次新运行的数量。恢复时校验版本、任务指纹、运行参数、实现和已有结果。
- `script-reference` 和 `script-partial` 是离线校准脚本，分别给出参考修复和刻意遗漏部分边界行为的修复。SDK、工具、审批协议和 pytest 实际运行。脚本分数不能用于给真实模型排名。
- `native` 沿用 dsh 的原生输出。`bounded` 为每个可裁剪结果设置 256 的估算 Token 上限，并提示模型必要时按行回读。评测包含回读产生的额外工具请求。
- `focused` 选用相同的 256 预算。过长的读取结果优先显示任务指定的 Python 函数，保留原行号与省略提示。找不到函数时沿用首尾截取。显式传入 `--policy native --policy bounded --policy focused` 可比较三组。默认两组不变。
- `adaptive` 在上述定位基础上保留相邻行。测试文件在四倍预算内可完整保留，已截断文件再次读取时也可以使用四倍预算。传入 `--policy adaptive` 选用，详见[控制变量与断言诊断](reliability.md)。
- 真实项目可在 `repair` 命令上追加 `--tool-budget 256 --focus-symbol is_fresh`，将函数名换成当前目标。追加 `--adaptive-preview` 启用自适应窗口。最多可指定八个名字。缩进与文本匹配可能漏掉导入、装饰器或重名实现，应根据行号回读。
- 面板的审批开关会联动分组、配对和逐条记录。扣除审批后的时间仍包含本地运行和测试。目标函数裁剪只影响工具返回，完整用量见真实模型的 Token 视图。详细说明见[性能实验](performance.md)。
- 面板的“首步拆解”使用 dsh 内部时钟，“分组合计”同时展示总量和单次中位数。先看验收率与失败类型，再看端到端耗时、估算工具文本量和补丁行数。中位数只统计已观测值。缺失的用量及成本显示为未知。两组比较仅匹配同一任务、重复编号和相同的另一个变量。中位差按右组减左组计算。
- `manifest.json` 保存版本与计划，`checkpoint.json` 记录已完成的试验，`evaluation.json` 保存分组和配对统计。中断中的单次修复可能重新执行并产生额外费用。已记录的失败仍计入结果。不要对外分享整份运行目录。
- 在线对比需要显式选择 DeepSeek 模型、在终端逐次批准写入并允许本机运行测试。恢复也需显式授权。请先查看[在线命令、定价和限制](evaluation.md#select-a-provider)。本地模型路由测试只能验证发送的模型标识。

## 测试自检与缓存

可信项目的修复可选用 `--self-check`。评测可选 `--policy self-check`，包含独立的边界推导提示词与审批前检查。SDK 退出时会回收当前进程解包的运行资源。复现方法、失败现场保留规则及检查局限见[自检与临时文件管理](preflight.zh.md)。

## 回读实验

原生读取仍为日常默认。`repair` 可以加 `--tool-budget 256 --reread-probability 0.75` 启用新版。需要定位函数时再加 `--focus-symbol 函数名`。只加 `--adaptive-preview` 与原预算仍是旧策略。

`eval run --length-sweep` 选择同一换算任务的短、中、长三档，不能同时指定 `--case`。`script-reread` 在看到源码被裁剪后追加一次不带行范围的读取。面板的“源码回读”统计累计正文和实际回读，“步骤前处理”显示会话落盘、原生模块加载、技能目录及事件循环。参见[离线校准与真实复测](rereads.md)。

## 试用真实模型

按照 [README](../README.md#start-here) 安装。请在本地安全设置 `DEEPSEEK_API_KEY`，不要把密钥放进代码或对话。以下命令会向 DeepSeek 发送提示词和相关代码，可能产生费用。只对可信、无敏感数据的项目使用。

~~~sh
forgecode-dsh chat --sample --send-to-deepseek
~~~

在提示符下输入自然语言或本地命令。输入 `:help` 查看命令说明，中英文冒号都可以。未识别的冒号命令只在本地提示。先尝试这组操作。

~~~text
forge> 先只读，找出为什么读取文件失败后，执行次数少算了一次。
forge> :test
forge> 修复计数器，加一条成功和失败混合的回归测试。
forge> :diff
forge> :test
forge> :trace
forge> :quit
~~~

用 `forgecode-dsh sessions` 查找会话编号，或使用启动时给出的编号恢复工作。

~~~sh
forgecode-dsh chat --resume 会话编号 --send-to-deepseek
~~~

输入 `:trace` 可以看到每轮如何使用 dsh。只看 `:files`、`:status` 等本地信息时，ForgeCode 不会启动 dsh。

| 标记 | 发生了什么 |
| --- | --- |
| `start` | 第一次提问时启动 dsh，创建 SDK 会话 |
| `reuse` | 沿用当前子进程和会话，每轮单独核对工具调用和审批 |
| `resume` | 退出后重新打开、有历史的会话中断，或手动增删副本文件后，在下一次提问时重启 dsh 并恢复历史 |

运行时常驻的范围是当前终端里的这次 `chat`。即使第一轮审批超时，dsh 也可能已保存该轮输入。ForgeCode 在收到会话事件后记录已有历史，独立统计完成轮数。中断后先用 `:diff` 检查是否有部分修改，再决定下一步。程序不会自动重发请求。

在安装好的仓库中执行 `python scripts/benchmark_chat.py`，可以用本地脚本模型复测[同一终端追问与退出后恢复的区别](evaluation.md#chat-runtime-lifecycle)。

另外还有三类可以检查的状态。

1. dsh 用同一个 session ID 恢复对话。ForgeCode 在私有目录保留工作副本和上次答复。
2. `:status` 比对当前文件与上次跑测试时的哈希。修改之后，旧结果会显示为过期。即使模型说它已经验证过，你仍能看到宿主是否真的运行过 pytest。
3. `:trace` 查看每轮的工具请求数、错误、审批等待时间、模型上报用量和测试结果。审批等待已经计入整轮耗时，并行工具耗时可能重叠。缺失的用量保留为空，不能当成零。

`chat --repo 仓库路径` 默认只读入 Git HEAD 中符合条件的小型文本文件，最多 250 个、总计 4 MiB。支持多种源码，运行测试目前只支持 pytest。原仓库不会被自动改写。会话内容保存在本机，退出即停止执行，恢复后仍需你发起下一步。请保护好会话目录。临时副本不能隔离恶意代码。

`:diff` 导出的 `review.patch` 是待审查草稿。会话中的修改使补丁过期时，ForgeCode 会将它改名为 `review-stale-*.patch`，恢复会话时也会核对旧补丁。重新执行 `:diff` 可导出当前差异。历史补丁保留在本机，可能包含敏感代码。

新建的 `chat` 会话和 `repair` 默认以启动时的 Git 提交为准，忽略尚未提交的更改。宿主支持从项目根目录导入 Python 模块，也支持在已提交的根目录 `pyproject.toml` 的 `[tool.pytest.ini_options]` 下指定 `pythonpath = ["src"]` 或 `pythonpath = "src"`。宿主只记录是否启用该路径，配置文件不会进入模型工作区，其他项目配置不会自动生效。

`repair` 会为新回归测试选择空闲文件名，保留此前的回归测试。初始测试报错、没有用例、有跳过项或超时会分别返回 `baseline_error`、`baseline_empty`、`baseline_skipped`、`baseline_timeout`。可在输出目录的 `before.log` 查看原因。

## 保存和选用项目笔记

用 `memory` 为可信项目保存笔记。`--repo` 指向 Git 仓库根目录。以下操作都在本机完成，无需 API 密钥。

~~~sh
repo=/path/to/trusted-repo
printf '%s\n' '读取失败也计入执行次数。' | forgecode-dsh memory --repo "$repo" put counter
forgecode-dsh memory --repo "$repo" list
forgecode-dsh memory --repo "$repo" get counter
~~~

`list` 只列出名称，`get` 查看正文。`put` 支持交互输入一行，也可以用管道传入多行。覆盖时用 `put --replace counter`，删除时用 `remove counter`。名称限 1 至 48 个字符，支持字母、数字、下划线和连字符，首字符不能是连字符。正文须为非空白 UTF-8 文本，最多 8192 字节，不能含 NUL。

笔记以明文保存在当前用户的私有目录 `$XDG_STATE_HOME/forgecode-memory`，默认位于 `~/.local/state/forgecode-memory`。请把状态目录放在仓库外。笔记按仓库根目录的实际路径区分，同一目录下的不同分支共享笔记。

**选中的笔记会发给 DeepSeek，请先检查正文。** 默认不附加笔记。以下两条在线命令任选其一，需要多条笔记时可重复指定 `--memory 名称`。

~~~sh
forgecode-dsh chat --repo "$repo" --memory counter --send-to-deepseek
forgecode-dsh repair "$repo" --memory counter --send-to-deepseek \
  --task "修复失败的计数器测试，并增加一条回归用例"
~~~

`chat` 只在下一次提问时以 JSON 附上所选笔记。保存了项目标识的会话可在 `--resume` 时重新选择。示例项目和缺少项目标识的旧会话无法使用项目笔记。`repair` 只在首轮附加笔记。清空选择或删除本地笔记后，之前发出的正文仍可能随会话历史再次发给模型。

| 聊天命令 | 用途 |
| --- | --- |
| `:memory` | 查看项目笔记名称和下次提问要附加的笔记 |
| `:use counter` | 将 `counter` 加入下次提问，可逐条添加 |
| `:clear-memory` | 清空待发送的选择，保留本地笔记 |

## 设置上下文和工具结果预算

以下参数均按每个文本块的 UTF-16 代码单元数除以 4、向上取整后再加 4 来估算 Token 数。用户指令和已有会话历史保持原样。总输入量和费用仍可能增加。

| 参数 | 限制范围 | 取值与默认值 |
| --- | --- | --- |
| `--budget` | `repair`、`demo`、`benchmark` 中的每份 pytest 日志预览 | 5 至 100000，默认 1500 |
| `--context-budget` | `chat`、`repair`、`demo` 每轮附加的笔记和当前测试结果合计 | 128 至 100000。`chat` 默认 2048，`repair` 和 `demo` 默认取 `min(100000, max(2048, budget + 128))` |
| `--tool-budget` | `chat`、`repair`、`demo` 中直接调用 `read`、`grep`、`glob` 成功且只返回一个文本块时的单次结果 | 默认 0，表示关闭。启用时取 128 至 100000 |

有测试结果时，ForgeCode 先为它预留最多一半的上下文预算，再完整放入所选笔记，剩余空间用于测试预览。笔记缺失或放不下时，本轮不会发给模型。聊天中可用 `:clear-memory` 清空选择，再少选几条。工具预览可能省略关键行，修改前可让模型缩小搜索范围或按行读取。

安装后，在 ForgeCode 根目录用本地脚本模型和合成项目对比 `--tool-budget 0` 与 `--tool-budget 256`。请使用新的输出目录。脚本会保留两次运行记录和 `comparison.json`。`trace` 可查看每轮提示词和工具结果裁剪前后的长度估算。轨迹只记录笔记条数和长度估算，不保存笔记名称或正文。

~~~sh
python scripts/benchmark_context.py --out runs/context
forgecode-dsh trace runs/context/bounded --compare runs/context/native
~~~

## 在当前代码上修复

如需处理尚未提交的本地修改，可在新建 `chat --repo` 或执行 `repair` 时加 `--working-tree`。只包含起始提交中已有、索引仍跟踪且通过路径检查的文件。暂存后又编辑的文件取最后保存的磁盘内容。新增文件、未跟踪文件不会导入，链接、缺失文件和超限内容可能导致导入失败。恢复会话沿用原副本。使用前确认项目可信，工作区改动及测试日志可能发往 DeepSeek。

~~~sh
forgecode-dsh repair /path/to/trusted-repo --working-tree \
  --task "修复失败的购物车测试，并增加一条回归用例" \
  --max-attempts 2 --timeout 180 --send-to-deepseek
~~~

`repair` 默认为一轮，可用 `--max-attempts` 指定总轮数 1 至 3。每轮都可能发起多次模型请求。普通测试失败或缺少必要的新增回归文件时才考虑继续。拒绝、超时、中断、跳过测试、没有新改动、重复状态和越权修改都会停止后续尝试。已新增的回归测试不能在后续轮次中被改写。

`--timeout` 由所有修复轮次共享，包含启动和审批等待。每次宿主 pytest 另有 30 秒上限。`--budget` 约束每次送入模型的日志预览长度，实际费用取决于模型用量。

交付时检查 `report.json` 的 `delivery`。`checked` 表示补丁在检查时可以应用。`head_only` 表示启动时已有未提交修改，补丁只在固定提交上验证，请在对应的干净副本审查。遇到 `workspace_changed` 或 `patch_conflict` 会停止导出。检查不会锁定仓库，也不会自动应用补丁。

## 一次修复，三个判断

ForgeCode · dsh 处理一个具体的开发问题。当编程 Agent 说任务已经完成，如何确认它既修好了问题，也按约定补了能防止复发的测试？

## 亲手试一次

在 Linux 或 WSL2 的项目根目录运行以下命令。首次安装需要联网获取 SDK 和配套运行时。

~~~sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
forgecode-dsh demo --ask
~~~

如果已经装好，直接执行 `.venv/bin/forgecode-dsh demo --ask`。第一次输入 `y` 批准修改计数器，第二次输入 `n` 拒绝新增回归测试。命令会按设计返回退出码 1。然后执行 `.venv/bin/forgecode-dsh demo`，对比两个输出目录下的 `report.json`。

| 关键字段 | 它能证明什么 |
| --- | --- |
| `agent.finish_reason` | dsh 这一轮是否正常结束 |
| `agent.approvals` 和 `events.jsonl` | 请求如何处理，工具返回了什么状态。工具声明的条数无法直接代表工具实际进入执行函数的次数 |
| `accepted` 和 `status` | 宿主检查变更范围、用例、审批和回归测试后给出的结论 |

第二次拒绝的案例最有意思。原来的三条测试和另外三条独立验收用例都能通过。但需求明确要求补回归测试。缺少这一项，ForgeCode 就不会导出补丁。

## 顺着真实调用读源码

1. [workflow.py](../src/forgecode_dsh/workflow.py) 先在临时副本跑 pytest。仅当确实出现用例失败且没有跳过和环境错误时，才将失败预览放进提示词。
2. [runtime.py](../src/forgecode_dsh/runtime.py) 启动独立 dsh 子进程。一个线程等待本轮结果，另一个等待审批。`FIRST_COMPLETED` 让先准备好的事件唤醒主线程。每答复一次审批，就继续等这一轮结束或下一次审批。工具事件与审批来自不同队列，用 `callId` 关联，答复使用 RPC 请求 ID。`chat` 复用同一个等待审批的任务，避免上一轮留下的线程取走下一轮的审批。退出时先关闭 dsh，唤醒等待者，再回收线程。
3. [guard.mjs](../src/forgecode_dsh/guard.mjs) 是随 dsh 进程加载的 Cordis 插件。在 `repair` 模式下只放行工作区搜索、指定 Python 文件的读取、源文件编辑和指定回归文件的写入。pytest 由宿主执行。原测试在变更检查时再次比对。在 `chat` 中，插件收到 `tools/result` 确认写入成功后才允许读取和编辑新文件。拒绝创建后，同一路径仍可重新申请写入。
4. [checks.py](../src/forgecode_dsh/checks.py) 用独立进程执行 pytest，读取退出码与 JUnit XML。空测试集、跳过、测试收集失败、超时都不能算通过。超时时 Linux 会清理该 pytest 进程组。
5. [workflow.py](../src/forgecode_dsh/workflow.py) 在新旧版本的相同路径分别单跑新增测试。旧版必须失败，新版必须通过，两边收集到的用例 ID 还要一致。始终为真的断言会被判为 `weak_regression`。这只能排除部分无效测试，仍需人工审查测试是否准确表达需求。

## 实验边界

- `demo` 使用脚本决定模型下一步，真正执行 dsh 工具与 pytest。可验证工程流程，不能证明模型独立找到了 bug。
- `benchmark` 比较对同一日志的两种文本处理方法。`--strategy pytest` 作用在宿主提交的失败上下文，未修改 dsh 上游的通用工具输出实现。
- `repair` 只适合自己拥有的可信、无敏感数据的小型 Python 项目。需要显式允许向 DeepSeek 发送数据，可能产生费用。本地 pytest 会运行批准后的代码，临时副本不能隔离恶意代码。详见 [使用限制](../README.md#live-python-repair)。
- 本项目以发布版 SDK `0.2.3a3` 为依赖。重新在 dsh 主分支或其他版本验证时，要检查审批参数、事件字段和插件接口是否仍兼容。
