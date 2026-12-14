# ForgeCode · dsh 使用指南

ForgeCode 是面向日常开发者的终端编程助手。可以先读懂代码，审查修改，运行测试，再从上次中断的地方继续。当前提供两种工作方式。

- `chat` 用于多轮编程。每次写入都需要你明确批准。你可以随时导出待审查补丁。
- `repair` 用于有明确失败用例的 Python 项目。只有通过独立检查才会导出补丁。`demo` 可以离线复现这条流程。

## 试用真实模型

按照 [README](../README.md#start-here) 安装。请在本地安全设置 `DEEPSEEK_API_KEY`，不要把密钥放进代码或对话。以下命令会向 DeepSeek 发送提示词和相关代码，可能产生费用。只对可信、无敏感数据的项目使用。

~~~sh
forgecode-dsh chat --sample --send-to-deepseek
~~~

在提示符下输入自然语言或本地命令。先尝试这组操作。

~~~text
forge> 先只读，找出为什么读取文件失败后，执行次数少算了一次。
forge> :test
forge> 修复计数器，加一条成功和失败混合的回归测试。
forge> :diff
forge> :test
forge> :trace
forge> :quit
~~~

使用启动时给出的会话编号恢复工作。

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

`chat --repo 仓库路径` 只读入 Git HEAD 中符合条件的小型文本文件，最多 250 个、总计 4 MiB。支持多种源码，运行测试目前只支持 pytest。原仓库不会被自动改写。会话内容保存在本机，退出即停止执行，恢复后仍需你发起下一步。请保护好会话目录。临时副本不能隔离恶意代码。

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
