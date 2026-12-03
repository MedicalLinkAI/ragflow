# MedLinkAI 测试环境文档解析端到端压测方案

## 验收口径

测同一波能提交多少整份 PDF，并让该波**每份文档从发起解析到业务结果可用都在 25 分钟内**。容量报告同时给出文档数和这些文档的 PDF 原始总页数。测试前完成文件上传，计时覆盖 MedLinkAI 处理解析请求、RAGFlow 排队、OCR、SmartSplitter、后续抽取、回写、索引和业务结果查询。

- 起点取客户端发出各文档解析请求的时间。已预上传的新文档使用 `POST /api/v1/documents/upload`，复用的文档使用 `POST /api/v1/documents/{doc_id}/parse`。同一波并行发送，最早和最晚发送时间相差最多 5 秒。
- 终点取客户端首次确认 RAGFlow 返回 `DONE`、索引 chunk 数大于零，且 MedLinkAI 按本次 `source_id` 能读到临床记录的时间。各文档用单调时钟单独计时。按临床记录类型计数核对最低可用性，抽样对照同样本低负载结果的记录类型、数量及源页定位，核查 OCR 跳页和回写错误。
- 1500 秒以内已确认结果可用才算准点。超过 1500 秒仍明确未完成即为超时。轮询跨过截止线且无法确定实际完成时间时，标为待核验，查任务和回写时间或复测。每波报告最慢文档、P50、P95、准点文档和页数、失败阶段，以及首个发出请求到全波确认终态的时间。
- `1500 秒内全部通过` 是档位达标线。失败、取消、空产物、明确漏页或部分回写均不能通过。提交状态不明、观测中断、起发窗口超标、存在显著外部流量或配置漂移的档位重测后给结论。

## 测试环境基线

历史核对在 `10.16.3.16`。节点有 8 张 A800 80GB，VL OCR 是 1 个 TP=2 实例，27B 是 2 个 TP=2 实例，余下 2 卡服务其他模型。历史配置为 4 个 RAGFlow worker，每 worker 默认 5 个文档任务槽、26 个在途 VL 请求槽，单份 PDF 的页级线程池最多 13。开跑前在节点确认有效部署、绑定和队列。快照记录服务版本、目标知识库及 Canvas、DSL 指纹、worker 并发、实际模型路由和双实例分流、缓存和现行超时及重试策略。 [测试环境记录](codex://threads/01a211c6-38de-77d2-841d-dc402e7817e4) · [节点与部署基线](2026-11-28-medlinkai-model-gpu-baseline.md)

用户已确认修复 27B 的 thinking 开关失效问题，并已回退分窗代码。冒烟轮核对实际 SmartSplitter 请求的 thinking 开关已关闭，随后按现行流水线测试。27B 的阶段基线、瓶颈判断和扩容预算均使用修复后的本轮端到端数据。 [27B 压测会话](codex://threads/01a22199-65cf-7441-ad5b-a858d2f5571f)

VL 直压的历史吞吐拐点是 32 个在途页任务，104 档等待增加且延迟变长。该数据用于对照本轮 VL 指标。端到端输入是带页序的整份 PDF，流水线包含同一页的多次调用和后续定位。 [VL 压测会话](codex://threads/01a2207d-25ef-77e3-aca9-8158b41099b2) · [VL 压测报告](2026-11-28-medlinkai-vl-performance-test-report.md)

## 样本和档位

本地清点得到 **20 份不同的 PDF，共 657 页，单份 13–96 页**。按 SHA-256 核验去重，每波使用独立 PDF 原件，每份最多出现一次，原页内容和页序保留。测试专用知识库内已有同一 PDF 时优先复用其文档 ID。其余样本预上传测试副本，副本只改元数据以生成唯一的文件指纹。保留部署的正常前缀缓存策略，记录跨波重用样本时的缓存命中情况。

先跑 18 页样本 D12 核验链路，再跑最长的 96 页 D06。混合档固定包含 D06，其余 PDF 按页数分成三组，用固定种子 42 交叉选取。档位使用同一顺序的前缀，使提档增加的是完整文档。若 D06 单文档经复测仍未在 25 分钟内成功，报告同时交付这个单文档限制及失败阶段，暂停扩到更高混合档。可用 70 页 D15 和代表性短文档做对照来定位长度或复杂度的影响。

| 每波文档数 | 总页数 | 用途 |
|---:|---:|---|
| 1 | 18 | 业务链路冒烟，D12 |
| 1 | 96 | 长文档基线，D06 |
| 2 | 114 | 长短混合起点 |
| 4 | 180 | 提档 |
| 8 | 269 | 提档 |
| 12 | 377 | 提档 |
| 16 | 494 | 提档 |
| 20 | 657 | 完整样本池，核对历史 worker 任务槽附近表现 |

逐档推进至首个可判定失败档，按文档数在相邻档间补测。最高通过档和最接近的失败档各复测 2 次，最高通过档需有 3 波全部准点。若较低档也出现偶发失败，报告波动及样本差异，并保留较低的稳定达标档。若 20 份均达标，报告 **至少 657 页这一实测下界**及样本分布。继续找上限时，补入更多独立 PDF，再测超过历史 20 个 worker 任务槽时的排队影响。

## 每波执行步骤

1. 审定由用户指定的测试专用知识库，核对它绑定的 Canvas 和业务回写目标与现行链路一致。测试在确认的空闲窗口内执行。查看 RAGFlow `lag`、`pending`、在跑任务和三个模型实例的运行、等待队列。前一波任务及相关重试排空后再开下一波。
2. 按本地 SHA-256 在指定测试知识库核对已有 PDF，记录 `doc_id`、`patient_id`、病案分类和旧 `process_begin_at`，确认未处于 `RUNNING` 且回写目标属于测试环境。重解析保留 PDF 和病案信息，按现有接口重建该文档的索引和临床记录。新样本在计时前串行上传，核对 `UNSTART` 和空索引，并用当前疾病字典生成病例表单。两条入口保留哮喘等样本的正常处理分支。
3. 脚本默认每 5 秒轮询。1500 秒截止后继续只读观察原任务，发起请求满 40 分钟后停止发起新轮询，记录迟到完成与未排空。HTTP 提交结果不明时只读确认，防止重复入队。排空观察到期后在节点核对对应任务和模型队列，排空再继续。出现鉴权问题、队列故障、模型重启或明显非测试负载时暂停后续档位。
4. 每波留存 `events.jsonl` 和 `summary.json`，含首次解析或重解析入口。重解析只有观察到新的 `process_begin_at` 后才采信 `DONE`。冒烟时核对部署中的 `Invoke` 会检查回写应答，确认 `status=ok` 且 `failed` 为空才能进入索引。用本轮任务的回写日志或 trace 复核，状态查询中的 `orm_synced` 及旧临床记录可用于辅助排查。结合对应文档的漏页、部分回写和外部流量证据确认档位。日志仅摘取任务或文档 ID 和所需的结构化时间、状态、计数。测试副本通过文档 ID 清单交接，清理单独确认。

## 瓶颈取证与扩容建议

全程只通过 MedLinkAI 入口发解析流量。读取三个实例的 `/metrics`，记录运行与等待请求峰值、KV Cache、前缀命中、抢占、token 及 queue/prefill/decode 时间计数。以 `nvidia-smi` 采集每卡 GPU 利用率和显存，同时记录 worker CPU、内存、队列及回写和索引延迟。按文档和任务 ID 对齐入队、worker 开始、Parser、SmartSplitter、抽取、回写、索引及对外完成时间，从服务器日志和已有 trace 提取各阶段用时、重试和错误类型。

OCR 并发优先用现有 trace 中可关联的唯一 `doc_id + page_no` 及请求起止区间计算。同页多次调用只计一个在运行页。单有 VL `/metrics` 时仅报告 OCR 实例运行与等待的请求峰值，并说明与页数的对应限制。扩容优先定位相邻通过档和失败档之间增加最多的阶段延迟，并用该阶段饱和证据佐证。

| 实测现象 | 报告给出的扩容路径 |
|---|---|
| OCR 阶段变长，VL 排队持续且 GPU 饱和 | 增加同规格 TP=2 VL 副本，先按每副本 2 张 A800 预算。验收页面分流是否均衡、端到端全波是否准点。 |
| SmartSplitter 排队或 27B decode 变长且两个副本负载均衡 | 先用本轮有效请求量、长文档 token 分布及慢档证据估算同规格 TP=2 副本数。若只有一个实例忙，先验证网关分流。若低负载时长文档也超时，先定位单文档生成和重试，横向副本数不能直接换算其每篇耗时。 |
| Redis 排队、worker 槽位占满，GPU 有余量 | 先按每个 worker 的实际文档槽和 CPU、内存余量估算 worker 增量。小步提高消费能力后复测下游排队和超时。 |
| 抽取、回写或索引成为主要延迟 | 按实际依赖给出抽取模型、业务服务、数据库或索引的扩容项，验证该阶段的容量后重跑端到端。 |

测后报告给出 **最高稳定达标档、最近失败档、关键阶段耗时和资源峰值**。针对最近未达标档给出优先改动、预计新增副本及 A800 卡数区间，并列出假设和同负载复测口径。若同时需要更高目标容量，可用实测稳定页数的 1.5 倍和 2 倍列预算情景。每个 GPU 阶段按该档实际页请求或有效 token 需求、实测每副本可持续服务量和 SLA 余量向上估算实例数，再减去现有可用实例。现有节点的 GPU 6、7 历史上有其他服务占用，算力预算须按开跑时复核的可用资源制定。

## 脚本

使用 Python 3.12+、`requests`、`PyMuPDF`。`plan` 只读取本地 PDF，输出样本和档位。`run` 一次只测一波，要求明确传入测试环境根地址、测试知识库和新输出目录。按实际鉴权设置 `MLA_API_KEY` 或 `MLA_BASIC_AUTH` 环境变量。 [压测脚本](../../test/document/benchmark_e2e_capacity.py)

```powershell
python test/document/benchmark_e2e_capacity.py plan
python test/document/benchmark_e2e_capacity.py plan --docs 1 --sample D12
```

以下为确认后的单波命令模板。在可以访问三实例指标的客户端运行，端点和知识库按当日核对值填写。

```powershell
python test/document/benchmark_e2e_capacity.py run --docs 1 --sample D12 `
  --base '<测试环境 MedLinkAI 根地址>' --dataset-id '<测试专用知识库 ID>' `
  --metrics 'vl=http://<节点>:8090/metrics' `
  --metrics 'split-a=http://<节点>:42061/metrics' `
  --metrics 'split-b=http://<节点>:42015/metrics' `
  --out '.bench-results\medlink-e2e-smoke'
```

`--case-profiles` 可选，JSON 按 `Dxx` 为键填写 `gender`、`age`，以及 `illness_code_l1` 到 `illness_code_l3`、`illness_label_l1` 到 `illness_label_l3`。端点和指定知识库待用户审定后使用。

对已存在的测试文档，加 `--existing-docs '<已核对的映射 JSON 路径>'`。以 `Dxx` 为键，每项填写从测试知识库核对的 `doc_id`、`patient_id` 和原 PDF 的 `sha256`。脚本用本地 PDF 的指纹校验映射，并查询文档在目标知识库的当前状态。命中的样本直接走重解析，其余样本使用预上传流程。

准备阶段中断后，可用 `--staged-docs '<已核对的预上传映射 JSON 路径>'` 接续已上传的独立副本。每个 `Dxx` 对应 `doc_id`、副本标识 `copy_id` 和原样本 `sha256`。脚本重新确认文档仍为 `UNSTART`、索引为空、没有同步结果，随后在本轮通过首次解析入口统一启动。预上传等待单独记录。

## 测试环境和正式环境持续补单

两个环境各开一个终端，使用预填了地址和知识库 ID 的入口。正式入口把 API 请求、样本准备、调度和报表放在一个文件里，可以独立执行。正式环境使用获准投放的 PDF 样本和绑定实际解析链路的压测知识库。按 `--seed` 固定样本轮转顺序。 [测试环境入口](../../test/document/benchmark_e2e_steady_testenv.py) · [独立正式环境脚本](../../test/document/benchmark_e2e_steady_prod.py)

在仓库根目录运行，依赖 Python 3.12+、`requests` 和 `PyMuPDF`。在两个终端分别设置目标环境的 `MLA_API_KEY` 或 `MLA_BASIC_AUTH`（`user:password`）。`plan` 读取本地样本和档位，`check` 只读验证知识库和鉴权，`run` 也会先执行该检查，确认可读取后再上传。默认样本目录为 `test/document/badcase/docs`，也可传 `--pdf-dir` 指向准备好的样本目录。

```powershell
python -m pip install requests PyMuPDF

# 在测试环境终端执行
python test/document/benchmark_e2e_steady_testenv.py check
python test/document/benchmark_e2e_steady_testenv.py run

# 在正式环境终端执行
python test/document/benchmark_e2e_steady_prod.py plan
python test/document/benchmark_e2e_steady_prod.py check
python test/document/benchmark_e2e_steady_prod.py run
```

默认输出分别写到 `.bench-results/medlink-e2e/test/<UTC 时间戳>/` 和 `.bench-results/medlink-e2e/prod/<UTC 时间戳>/`，开跑时会打印绝对路径。两套入口分别通过各自的 MedLinkAI API 访问知识库 ID `fb850778372011f195bd2a5fbb884e34`。

预上传在计时前完成。每份样本先以原 PDF 字节请求预上传，让接口按文件哈希在目标知识库内查重。若收到 `409 DUPLICATE_FILE` 且接口给出已有文档 ID，则准备重解析。已有文档仍在解析时，准备阶段提示文档 ID，等待原任务结束后再重试。

### 正式环境独立压测

正式环境先跑 **9 份在途**，再跑 **10 份在途**。两档共用同一批样本，每份一个文档 ID。每档从首个解析请求起连续计量三个 25 分钟窗口，结束一个任务就补一个。第 75 分钟停止补单，9 份档排空后再进入 10 份档。单任务观察上限默认 90 分钟，若 9 份档仍有任务未确认结束，本次只汇总 9 份档。运行中按一次 Ctrl+C 可停止补单并继续观察在途任务。开跑前按本地历史日志，通过正式 API 检查前次尚未确认结束的文档。

正式环境通过 MedLinkAI API 确认本次任务 `DONE`、索引非空且同一 `source_id` 有临床结果，将整份 PDF 原始页数记入业务结果首次可查询的窗口。窗口边界为 `[0,25)`、`[25,50)`、`[50,75)` 分钟。`summary.json` 给出各窗交付页数和三窗平均页数，收尾交付单列。`events.jsonl` 保留单篇观测耗时。已经核对过的文档可用 `--existing-docs` 或 `--staged-docs` 复用，映射格式见前面的单波脚本说明。

### 测试环境补单与诊断

测试入口默认按 15、20 份在途依次运行，每档预热 25 分钟后连续计量三个 25 分钟窗口。可通过 `--windows` 和 `--levels` 调整，可用 `--start-at` 指定带时区的开跑时间。新样本默认最多两个轮转副本，可传 `--copies 1` 为每份样本只准备一个文档 ID。已经核对的重解析副本可用 `--existing-docs` 复用。`summary.json` 提供每窗 API 就绪页数、平均吞吐和单篇耗时 P50、P95、最长值。

测试环境可在 `run` 命令追加 `--worker-log '<worker 日志通配路径>'` 核验逐页覆盖，也可在拿到本轮全部 worker 日志后执行 `audit`。同一文档 ID 的多次解析按服务端起点和日志中的任务前缀归属。`complete_pages` 和 `mean_complete_pages_per_25m` 只计算通过逐页核验的业务交付。`on_time_pages` 和 `mean_on_time_pages_per_25m` 单列其中单篇也在 25 分钟内交付的页数。逐页证据不全时，两个核验后的平均值标为 `null`。如需把 `DONE` 作为完全回写的依据，测试环境应核对 `SyncChunks` 会将部分回写或失败传递为任务失败。日志时区默认 `+08:00`，UTC 日志传 `--log-utc-offset=+00:00`。仅测试入口提供 `--metrics 'vl=http://<节点>:<端口>/metrics'`。

```powershell
python test/document/benchmark_e2e_steady_testenv.py audit `
  --out '<本轮打印的输出目录>' `
  --worker-log '<目标环境 worker 日志目录>/task_executor*.log*'
```
