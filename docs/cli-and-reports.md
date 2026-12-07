[← 返回首页](../README.md) · [参数参考](parameters.md) · [验收机制](verification.md) · [用量与计价](usage-and-pricing.md)

# CLI 命令参考、报告解读与跨运行对比

本篇是日常使用 CapEval 的“工具手册”：你可以在这里快速查到所有子命令的用途、本地 Web 界面的操作逻辑、运行归档里每个文件的含义，以及如何解读报告指标和复用历史基线做跨运行对比。

## 目录

- [一、CLI 子命令一览](#一cli-子命令一览)
  - [本地 Web 界面](#本地-web-界面)
  - [`run` 与 `auto` 常用参数](#run-与-auto-常用参数)
  - [单次评测怎么用（不用配 `compare`）](#单次评测怎么用不用配-compare)
  - [预检（`check`）与实时进度](#预检check与实时进度)
- [二、运行归档目录结构](#二运行归档目录结构)
- [三、报告指标怎么看](#三报告指标怎么看)
  - [可选：让 Agent 写报告与分析失败日志](#可选让-agent-写报告与分析失败日志)
  - [核心指标说明](#核心指标说明)
  - [单次评测里的“同题对比”怎么看](#单次评测里的同题对比怎么看)
- [四、复用已有基线与跨运行对比（`compare`）](#四复用已有基线与跨运行对比compare)
  - [严格的可比性核对](#严格的可比性核对)
  - [退出码一览与验收异常（`verification_error`）](#退出码一览与验收异常verification_error)
- [常见报错](#常见报错)

---

## 一、CLI 子命令一览

| 命令 | 用途 | 常用示例 |
| --- | --- | --- |
| `cap-eval config` | 管理全局模型、账号、机器和镜像 Profile | `cap-eval config init` / `show` / `use local-codex` / `check` |
| `cap-eval auto` | 免写 YAML 直接评测 Skill / Workflow | `cap-eval auto --workflow review=./wf.py --tasks ./tasks --verifier ./verify.py` |
| `cap-eval check` | 预检配置、题库、凭证、机器、镜像与空闲卡 | `cap-eval check eval.yaml` / `cap-eval check eval.yaml --json` |
| `cap-eval run` | 创建或续跑评测，输出 Markdown 和 `report.json` | `cap-eval run eval.yaml -o runs/v1` |
| `cap-eval ui` | 编辑配置、启动评测并查看进度与结果 | `cap-eval ui .` |
| `cap-eval report` | 重出已有归档的报告（支持重算价格或 AI 排版） | `cap-eval report runs/v1 --standard --prices litellm -o runs/v1-repriced` |
| `cap-eval analyze-failures` | 用 Agent 总结最终失败的日志并刷新报告 | `cap-eval analyze-failures runs/v1 --image <image-id> --model <model-id>` |
| `cap-eval compare` | 跨多次运行按题配对比较候选，核对可比条件 | `cap-eval compare --arm raw=runs/base:raw-agent --arm wf=runs/new:workflow` |
| `cap-eval usage` | 解析单次试验的原生日志并可选估算费用 | `cap-eval usage claude-code out.jsonl --prices official` |
| `cap-eval freeze-prices` | 从本地 LiteLLM 价目文件提取指定模型并锁定快照 | `cap-eval freeze-prices catalog.json --model foo --as-of 2026-12-01 -o prices.json` |
| `cap-eval import` | 向 `--prepare-only` 创建的归档导入外部结果 | `cap-eval import runs/ext results.json` |

### 本地 Web 界面

在评测项目目录运行 `cap-eval ui .`。默认打开 `http://127.0.0.1:18765/`，读取项目的 `eval.yaml` 和 `runs/`。需要指定其他配置或归档目录时，可以加 `--config` 或 `--runs-dir`。用 `--port` 更换端口，用 `--no-browser` 跳过自动打开浏览器。

#### 用离线示例走一遍

运行 `cap-eval init demo` 和 `cap-eval ui demo`，就能在网页里复现下面这次运行。示例用同一道单词计数题对比两个 Python Workflow，无需模型、API Key 或 Docker。

**编辑配置。** 在表单中设置候选、题库和验收方式。点「检查草稿」可先确认配置和环境，准备好后点「保存并开跑」。

![编辑配置页。左侧填写两个 Workflow、题库路径和验收脚本，右侧的配置预检显示通过](images/web-ui-config.png)

**运行进展。** 启动后可以查看已完成的试次数、各候选的验收状态，以及实时终端输出。图中的两个试次均已完成，日志保留了未通过的原因。

![运行进展页。两个试次均已完成，试次状态矩阵显示一通过一失败，右侧展示终端日志](images/web-ui-progress.png)

**结果看板。** 对照矩阵把同一道题上各候选的表现放在一起。可以按题目、候选或判定筛选，点格子查看试次详情。图中 `line-count-control` 把行数当成了词数，逐题明细记录了验收器给出的预期值和实际值。

![结果看板。对照矩阵和逐题明细显示 workflow 通过、line-count-control 失败，以及对应的耗时和失败原因](images/web-ui-results.png)

#### 配置保存、预检与访问方式

启动评测、修改配置和预检需通过启动端的回环地址访问，例如 `http://127.0.0.1:18765/`。用 `--host 0.0.0.0` 或 `--host ::` 监听所有地址时，浏览器会自动打开对应的回环地址。通过机器名或局域网地址进入的页面会标注「只读访问」，可以查看归档和运行进展。若只监听一个局域网地址，需要改用回环地址或通配地址监听，才能在本机编辑。

- 「仅保存」将当前可解析的 YAML 写入项目，环境尚未就绪时也能保留配置。
- 「检查草稿」直接预检当前编辑内容。表单保存会重新生成 YAML，在「YAML 源码」中编辑并保存可以保留注释。
- 「保存并预检」检查当前草稿，通过后写盘。继续编辑时，预检状态会变为「待预检」。
- 「保存并开跑」会对修改过的草稿，以及「仅保存」后尚未通过预检的配置进行预检。通过后才写盘并启动 CLI。预检失败时，配置页保留草稿并列出原因，已保存的配置继续留在磁盘上。CLI 在执行前也会检查当时的环境。

「AI 辅助填写」需要启动端能调用 Windows PowerShell，以及 Windows 上已登录订阅的 Codex。助手读取当前草稿和项目中选取的任务、候选及验收文件信息，生成字段差异和预检预览。确认后才填入表单，保存和开跑由你决定。

网页启动一次完整评测。要指定候选、调整并发、重试环境故障或续跑已有目录，请使用下方 CLI 参数。网页暂时没有中止运行的按钮。

结果页可以筛选试次，并查看归档题目、日志和交付物。AI 报告生成失败时仍可查看标准报告。点击「重试报告生成」后，页面会显示后台生成状态。逐题明细和 Markdown 共用自定义指标的列顺序、精度和单位。

### `run` 与 `auto` 常用参数

- `-o, --output, --run-dir <dir>`：指定输出目录；复用同一目录时会自动核对配置指纹并断点续跑未完成的轮次。
- `--profile NAME`：覆盖全局或项目 Profile，`none` 表示不继承；`check` 同样支持。见 [全局环境配置（Profile）](software-profiles.md)。
- `--only <candidate>`（可重复）：仅执行指定候选，常用于“基线已跑完，只补跑新版”。`check` 也支持此选项，用于检查这些候选所需的凭证和运行环境，仍会验证整个项目的配置。
- `--jobs <N>`：并发槽位数；单机默认 `1`，多机自动分卡时默认等于可用机器数。
- `--prepare-only`：只生成锁定清单 `manifest.json` 和输入快照，不实际执行。
- `--retry-infra`：修复环境或网络问题后，仅重跑之前遇到 `infra_error` 的轮次，已有效验收的 `pass`/`fail` 结果保持不变。
- `auto` 专属参数：`--skill <dir>`、`--workflow NAME=PATH`、`--with-baseline`、`--tasks <dir>`、`--verifier <py>`、`--harness {auto,codex,claude-code}`、`--machine <addr>`、`--image <tag>`、`--trusted-local-subscription`、`--dry-run`、`--json`（需配合 `--dry-run`）、`--write-config FILE`。

### 单次评测怎么用（不用配 `compare`）

如果你只是想评测几个候选（例如用 `cap-eval init my-eval --template skill` 对比 Skill 和裸 Agent），直接进入项目目录运行 `cap-eval check` 和 `cap-eval run` 即可（默认读取当前目录的 `eval.yaml`）。也可以直接传项目目录，例如 `cap-eval check my-eval`。

单次运行结束后，报告会自动把每个候选的**通过题数、有效验收次数、总 Token、总耗时**以及自定义指标并列展示出来；报告本身不做“加权打总分”，也不需要额外再跑一次 `compare`。

如果想在写 YAML 之前先用 `cap-eval auto` 试跑：
  - 先加 `--dry-run` 做免费预检，确认候选、题目和环境后去掉 `--dry-run` 开跑。用 `--dry-run --json` 可读取诊断和评测规模。
- 加 `--write-config eval.yaml` 可在预检通过后导出可编辑 YAML。CapEval 会创建缺失的父目录，并保留已存在的文件。
  - 在原项目目录导出时，会保留题目自动扫描及 `task.yaml` 的继承关系；
  - 本机项目导出到其他目录时，会把逐题配置展开到 `tasks.entries`（仍引用原绝对路径，无需复制文件）；
  - Docker 或宿主适配器项目依赖原项目根目录，请在原目录导出。
- `auto` 与标准 YAML 默认继承同一个软件 Profile，没有全局配置文件时使用内置可信本机环境；加 `--profile none` 可关闭继承。

### 预检（`check`）与实时进度

`cap-eval check eval.yaml` 会检查配置、文件、凭证、镜像和资源。预检不发模型请求，也不拉取镜像。配置结构无效时，先修复结构错误再重试。加 `--json` 可输出结构化 JSON。CI 可以读取 `ok` 判断是否通过，读取 `issues` 中每项的 `field`、`severity` 和 `message` 获取原因。输出还包括 `profile`、`candidates`、`tasks`、`machines` 和 `scale`。只有预检通过时才给出 `scale`。

网页服务和 CLI 都优先使用启动环境里的 `OPENAI_API_KEY`。未设置时，评测、预检、使用 OpenAI API 的报告和失败分析会读取网页保存的 Key。Windows 报告 Agent 使用它在 Profile 里的独立凭证。凭证位置见 [Profile 安全与凭证提示](software-profiles.md#内置-profile-一览)。

`cap-eval run` 启动前会在 stderr 显示候选运行环境及计费方式。stderr 连接交互终端时还会实时刷新完成进度、通过/失败/故障统计及执行机器和卡号。stdout 输出最终报告路径。

---

## 二、运行归档目录结构

每次 `cap-eval run` 会在 `-o <run-dir>` 下生成完整、可复现的归档：

```text
runs/my-eval/
  manifest.json          # 锁定的配置、题目与候选摘要、镜像 ID、价格快照与指纹
  report-latest.md       # 最新评测概览（始终优先看这个）
  report.md              # 首次生成的 Markdown 报告快照
  report.json            # 完整的结构化评测数据
  report-standard.md     # 标准 Markdown，可与 AI 报告对照
  report-agent.json      # 启用报告 Agent 时保存的配置
  report-agent-status.json # AI 报告进度、成功或回退状态
  report-author.json     # 报告 Agent 生成记录，随生成方式而异
  distributed-leases/    # 多机训练的资源租约
  execution-scope.json   # 累计记录选中过的候选，区分未选中和选中后缺少结果
  resource-wait.json     # （多机分卡）因等卡超时而暂缓的试验清单
  resource-leases.json   # （多机分卡）分卡占用状态，用于断线恢复与残留容器清理
  inputs/                # 锁定的任务输入与控制文件快照
  trials/<题目>/<候选>/<轮次>/attempt-0001/
    record.json          # 判决、执行信息与验收用量
    model-requests.jsonl # 启用模型代理时的宿主机请求明细
    usage.json           # 候选用量收据
    verdict.json         # 验收器收据
    candidate.stdout.log # 候选终端输出
    workspace/          # 交付工作区
```

---

## 三、报告指标怎么看

`report-latest.md` 保存当前报告。新生成的报告按 `report.md`、`report-2.md` 等编号归档，Windows 报告 Agent 命中缓存时沿用对应的编号。`cap-eval report RUN_DIR --standard` 刷新 `report-standard.md` 和 `report.json`，并输出标准报告路径。评测数据未变化时保留现有 AI 报告作为当前报告，数据变化时网页显示标准报告，并可重新生成 AI 报告。`--offline` 只刷新 `report.json`。

### 可选：让 Agent 写报告与分析失败日志

- **配置 `report_agent` 自动排版**：如果项目里配置了 `report_agent`，Markdown 报告会自动展开每一题每一轮的详细指标、耗时、用量、费用以及失败原因（通过则显示 `—`）。
- **事后补生成 AI 报告**：已有归档也可以用 `cap-eval report runs/v1 --agent codex --image <sha256:ID> --model <模型ID>` 让 Agent 写定制报表：
  1. 框架把模板交给 Agent，让它编写一个 Python 渲染脚本；
  2. 在断网容器里运行并校验所有数值和表格，算错最多打回修改 2 次；
  3. 校验通过的脚本会保存为 `report-renderer-*.py`，输入和配置不变时下次直接复用。
- **批量分析失败原因（`analyze-failures`）**：失败题目较多时，可用 `cap-eval analyze-failures` 让 Agent 自动阅读归档日志并总结原因，结论会写回报告对应列（不会篡改原来的判定和评测费用）。注意本机启动代理需要 Linux Docker，Windows / macOS 请加 `--host ssh://...` 指定远程 Linux 执行机。

### 核心指标说明

1. **通过率与状态分类**：
   - 逐题通过率的分母为**有效验收次数**（`pass + fail`）。
   - 环境/网络故障（`infra_error`）、验收脚本异常（`verification_error`）、待人工复核（`pending`）和未执行轮次单独列出，不拉低也不虚增有效通过率。
   - 多轮重复（`repeats = k`）时，单次报告展示通过次数、每轮均通过题数及至少通过一次题数。`compare` 的重复试验表仅列至少有两次有效验收的候选/题目，并给出 95% 置信区间以及 `pass@k` / `pass^k`。
2. **耗时统计**：
   - 分别统计**候选执行耗时**与**独立验收耗时**。受控 Docker 还会细分环境准备、Agent 执行与收尾时间。
   - **耗时中位数**：基于正常交付且通过的轮次计算。
3. **每次通过成本（Cost per Pass）**：
   - 基于**全部候选尝试**（包含失败、超时与重试）的总 token、总费用与总耗时，除以最终通过次数，真实反映完成一道题的实际代价。
   - 没有通过记录或缺少完整数据时，不计算每次通过成本。
4. **业务指标（`metrics`）**：
   - 当任务声明了指标方向（如 `speedup: higher`、`max_abs_error: lower`），且对比双方在该题的有效轮次都测到该指标时，报告会展示各指标的变化；完整指标始终可在 `report.json` 的 `matrix` 中查阅。
5. **模型身份未知时**：
   - 若日志未能确认实际运行的模型，报告保留实测 token 数，注明模型名来自请求配置，并留空依赖真实模型身份的费用估值。

### 单次评测里的“同题对比”怎么看

默认报告会把两个候选在同一道题、同一轮次的实测结果两两对照：列出**均通过、仅 A 通过、仅 B 通过、均失败**，以及**有一方没得出有效结果**（缺失、待人工确认、验收或环境报错——这些情况都不会被当成候选失败）。
重复失败原因按候选、判决类别及原因分组，逐题表和 `report.json` 仍保留每个试次的完整记录与日志链接。

> 说明：本机直接运行时虽然也会展示这些实测对照，但因为没有容器隔离，报告会标注为本地开发参考，不作为正式受控对比结论。

关于谁是“对比基准 A”：
- 显式设置 `reference: <候选 ID>` 时，该候选就是基准 A；
- `auto --with-baseline` 或使用默认 ID 的裸 Agent 在同一原生 CLI 对照中自动作为基准；
- 否则如果有一个候选 ID 叫 `baseline`，它就是基准 A；
- 都没有的话，逐对比较候选，以该对在配置中排在前面的候选为 A。差值按 `B - A` 计算，节省率为 `(A - B) / A`。

---

## 四、复用已有基线与跨运行对比（`compare`）

当基线已经跑完、你只想迭代新版 Workflow 或 Skill 时，无需重复花钱重跑基线：只需用 `--only` 单跑新方案，再用 `compare` 把两次归档按题配对对比即可：

```mermaid
flowchart LR
    B["历史归档 runs/baseline (raw-agent)"] --> CMP["cap-eval compare (核对题目 / 验收 / 环境指纹)"]
    N["本次归档 runs/new (--only workflow)"] --> CMP
    P["统一价格表 (--prices)"] --> CMP
    CMP --> OUT["comparison.md & comparison.json"]
```

```sh
# 1. 只跑新版候选
cap-eval run eval.yaml --only workflow -o runs/new

# 2. 与已有基线归档按题配对对比，并统一价目表
cap-eval compare \
  --arm raw=runs/baseline:raw-agent \
  --arm workflow=runs/new:workflow \
  --baseline raw \
  --prices litellm \
  -o runs/comparison
```

### 严格的可比性核对

`cap-eval compare` 会自动检查参与对比的几次运行是不是在“公平条件下”进行的：
- 题目内容与提示词摘要是否完全一致；
- 验收脚本或验收 Agent（包括评分标准 `rubric`、审查 Skill、检查工具和验收模型）是否一致；
- 实际隔离环境（Docker 镜像、机器和加速卡条件）、请求档位和重试预算是否一致。

**退出码与探索模式（`--exploratory`）**：
- 更换做题的模型时，在其他条件可比的前提下可以查看通过率、耗时和同口径的费用，直接比较 Token 差值还要求模型组合一致。更换判题的模型会改变验收条件。如果两边已确认的验收模型不同，比较会标为 `incompatible`。
- 如果条件有冲突，或者隔离证据不足（例如本机直接运行、外部手填导入、旧版归档），`compare` 仍会生成报告，但会返回**退出码 `2`** 提醒你“严格对比证据不足”。如果想在报告里直接看到非正式的参考差值，可以加上 `--exploratory`（注：硬条件冲突时加了也不会强行放行）。

### 退出码一览与验收异常（`verification_error`）

- **`0`**：流程正常结束，选定范围内至少有一条 `pass` 或 `fail`。仅准备归档的 `--prepare-only` 完成后也返回 `0`。
- **`1`**：配置文件写错、命令参数有误或系统执行出错。
- **`2`**：命令参数错误，或评测范围内没有有效判决，或 `compare` 严格可比证据不足。评测和对比生成的报告仍会保留。
- **`130`**：CLI 收到 Ctrl+C 后中断。
- **什么是 `verification_error`**：指的是**验收脚本/验收器本身**崩溃、超时或没写出合法的结果文件。框架不会把它算成候选失败，也不会自动重跑候选，而是直接在终端打印错误日志尾部和完整路径，方便你先修验收脚本。只有在发生环境或网络故障（`infra_error`）时，才会按策略自动重试。

## 常见报错

| 终端提示 | 可以怎么处理 |
| --- | --- |
| `Run manifest differs` | 原目录锁定了旧配置。继续原评测时恢复相同的配置、输入和执行选项，改动后的评测使用新的 `-o` 目录。 |
| `Run is locked` | 同一归档正在运行或被另一个命令更新。等该操作结束后再使用这个输出目录。 |
| 验收文件位于候选工作区 | 将验收脚本或私有材料移到工作区之外，再在 YAML 指向新位置。 |
| `Unsupported schema_version` 或清单格式不符 | 用生成这份归档的 CapEval 版本读取，或用当前版本重新评测。 |

跨次对比加 `-o DIR` 后，可在该目录查看 `comparison.md` 或读取结构化的 `comparison.json`。
