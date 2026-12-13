# 一次修复，三个判断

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
2. [runtime.py](../src/forgecode_dsh/runtime.py) 启动独立 dsh 子进程。一个线程等待本轮结果，另一个等待审批。`FIRST_COMPLETED` 让先准备好的事件唤醒主线程。每答复一次审批，就继续等这一轮结束或下一次审批。工具事件与审批来自不同队列，用 `callId` 关联，答复使用 RPC 请求 ID。
3. [guard.mjs](../src/forgecode_dsh/guard.mjs) 是按次加载的 dsh 插件。只放行工作区搜索、指定 Python 文件的读取、源文件编辑和指定回归文件的写入。pytest 由宿主执行。原测试在变更检查时再次比对。
4. [checks.py](../src/forgecode_dsh/checks.py) 用独立进程执行 pytest，读取退出码与 JUnit XML。空测试集、跳过、测试收集失败、超时都不能算通过。超时时 Linux 会清理该 pytest 进程组。
5. [workflow.py](../src/forgecode_dsh/workflow.py) 在新旧版本的相同路径分别单跑新增测试。旧版必须失败，新版必须通过，两边收集到的用例 ID 还要一致。始终为真的断言会被判为 `weak_regression`。这只能排除部分无效测试，仍需人工审查测试是否准确表达需求。

## 实验边界

- `demo` 使用脚本决定模型下一步，真正执行 dsh 工具与 pytest。可验证工程流程，不能证明模型独立找到了 bug。
- `benchmark` 比较对同一日志的两种文本处理方法。`--strategy pytest` 作用在宿主提交的失败上下文，未修改 dsh 上游的通用工具输出实现。
- `repair` 只适合自己拥有的可信、无敏感数据的小型 Python 项目。需要显式允许向 DeepSeek 发送数据，可能产生费用。本地 pytest 会运行批准后的代码，临时副本不能隔离恶意代码。详见 [使用限制](../README.md#optional-live-mode)。
- 本项目以发布版 SDK `0.2.3a3` 为依赖。重新在 dsh 主分支或其他版本验证时，要检查审批参数、事件字段和插件接口是否仍兼容。
