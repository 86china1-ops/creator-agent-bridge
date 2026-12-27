# agent_bridge

把本地达人、项目和报价快照转换成按处理建议分组的 Markdown 报告。仅使用 Python 3.10+ 标准库，实测环境为 Windows、CPython 3.12.10。无需网络、数据库和密钥。没有发送邮件、扣费、提交报价或修改平台状态的代码。

## 从仓库根目录运行

```sh
python -B agent_bridge/agent_bridge.py
python -B -m unittest discover -s agent_bridge -v
```

进入 `agent_bridge/` 后也可执行 `python -B agent_bridge.py` 和 `python -B -m unittest -v`。若系统将 Python 3 命名为 `python3`，替换命令中的解释器名称即可。

```sh
python -B agent_bridge/agent_bridge.py --input agent_bridge/fixtures/fixtures.json --out replay
git diff --no-index -- agent_bridge/report.md replay/report.md
git diff --no-index -- agent_bridge/errors.log replay/errors.log
```

默认覆盖脚本旁边的 [report.md](report.md) 和 [errors.log](errors.log)，根目录为便于评阅而复制的快照。指定 `--out` 可隔离新的运行。单条出错记录后继续，进程返回 0。整份输入无法读取或 JSON 损坏时返回 2，仅写输入错误日志，旧报告不能作为本次结果。未装 git 时可用任意差异工具比对这份快照与 replay 输出，结果一致即可，日志同理。

## 样例约定

[fixtures.json](fixtures/fixtures.json) 是一个 UTF-8 JSON 对象，数组顺序就是来源行序。所有资料和邮箱均为虚构示例。三份请求契约与输出契约见 [answer.md](../answer.md)。

| 字段 | 用途 |
| --- | --- |
| creators | 模拟服务端目录，按 creatorId 唯一索引。平台、联系标记、维度、粉丝和均播量用于筛选。email 仅用于服务端模拟解析。 |
| projects | projectId、expired 和可选的 queuedOrSent（该项目已有记录的达人 ID 列表）。 |
| threads | threadId、confirmed、negotiationItems 和 deliverables。校验函数只比较数组长度，起草另要求清单非空。 |
| screens / batches / drafts | 按顺序传给三个工具。邀请请求只收项目 ID 与达人 ID 数组，独立于筛选，以便回放历史名单。 |
| receipts | 逐行回执，可用对象或 JSON 字符串。故意损坏一个内层字符串来模拟单行解析失败。httpStatus 和 retryAfter 模拟 HTTP 状态与等待秒数。 |

`filter_creators` 对联系标记用严格布尔判断，粉丝数降序，同值稳定，未提供粉丝数的排最后。`hasContact=true` 可能只有其他联系方式，仍须单独验证邮箱。

`plan_invite_batch` 在模拟服务端运行。原始输入超过 1000 行整批拒绝。优先判断重复 ID，再判断过期、已入队或已发、无有效邮箱、重复邮箱和名额。地址去首尾空白并忽略大小写，样例只覆盖常见 ASCII 格式，线上以平台解析器为准。前 200 个合格地址标为 planned，后续超额行提示拆批。每行含原序号、可用 ID、状态和原因，不返回地址。planned 与 queued 分别表示预览和入队，均不证明送达。

## 如何替换模拟调用

`run(data, call_tool)` 接受可注入函数。默认 `mock_server(data)` 返回闭包 `call_tool(tool_name, params)`。替换为受信 HTTPS 适配器时，在网关做鉴权、归属、费用预检和输入校验，按以下形状规范化响应，再交给报告层。请求路径必须来自固定映射，禁止由模型指定 URL。

- `screen_creators` 返回有序 ID 数组。
- `plan_invite_batch` 返回逐行 `index, creatorId, status, reason`，不返回邮箱。
- `draft_negotiation` 返回 `state=draft` 及审核过的草稿文本，或 `state=read_only`。
- `_receipt` 仅是本地回放入口，按 offset 取回执，不注册给 Agent。上线改由可信回执读取层提供同形数据。
- 适配器将网络异常转为本地固定错误码 `Problem`，不传异常原文。429 只传合法等待秒数。单测 `test_transport_injection` 验证替换和异常隔离。

## 实测输出与复核

```text
rows=21 errors=6
```

```text
Ran 16 tests in 0.237s

OK
```

耗时来自一次本地运行，会随机器变化。6 条日志分别是报价项未对齐、缺字段、损坏 JSON、429、401、403，均由样例触发。报告分组计数为可推进 9、需补信息 7、需人确认 2、越权拒绝 2、成本受限 1。下列两行摘自生成报告。

| 对象 | 分类 | 证据 | 建议下一步 |
| --- | --- | --- | --- |
| receipts-4/P03/C05 | 可推进 | failed/drain_budget_exceeded · 需重试 | 由服务端下轮重试，跟踪同一任务回执。 |
| batches-1.2/P01/C03 | 需补信息 | skipped/no_email | 请运营在后台核实联系方式，再重新预检。 |

用相同输入连续执行两次，逐字节比较报告和日志，并复核根目录副本。UTF-8、LF 下的 SHA-256 如下。

```text
781f3617cf86a5a2f0f008a845c18601a59dc245220043bac90fe2369608808b  report.md
ffd010cc25454e0488121241b86a27f8d043df70305b9e48465a781a9570fe81  errors.log
```

核对 `C03` 在筛选中保留、在计划中因缺邮箱跳过，`C02` 与 `C01` 地址归一后只保留首行。测试还覆盖 200/201 个地址、1000/1001 行、禁止参数、错误脱敏和单行隔离。以上均为离线运行结果。未连接生产、Claude Code 或 n8n，未验证真实配额扣减和邮件投递。
