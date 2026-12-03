# MedLinkAI 测试环境模型 GPU 基线

2026-11-28 12:46（北京时间）在测试节点 `10.16.3.16`（`a800-116`）复核。节点有 **8 张 NVIDIA A800-SXM4-80GB**，每张 **81,920 MiB（80 GiB）**，合计 **640 GiB**。驱动版本为 `570.158.01`，8 张卡均关闭 MIG，`nvidia-smi topo -m` 中卡间连接均显示 `NV8`。

## 模型实例与实际用卡

| 模型 | 容器 | 实例端口 | 宿主 GPU（TP0、TP1） | 显存容量 | 核对时 vLLM 进程显存（TP0、TP1） |
| --- | --- | --- | --- | --- | --- |
| `qwen3.8-27b` | `qwen3.8-27b-UgiHn-run-0` | `42061` | GPU 0、GPU 3 | 2 × 80 GiB | 75,096、75,632 MiB |
| `qwen3.8-27b` | `qwen3.8-27b-v84Fp-run-0` | `42015` | GPU 4、GPU 5 | 2 × 80 GiB | 75,102、75,498 MiB |
| `qwen3-vl-30b`（OCR） | `qwen3-vl-30b-a3b-fp8-tp2` | `8090`（容器内 `8000`） | GPU 1、GPU 2 | 2 × 80 GiB | 77,302、77,234 MiB |

两种目标模型合计使用 6 张物理卡。GPU 6、GPU 7 当前由 `huatuogpt3-27b` 使用。GPU 编号取自宿主机，通过 GPU UUID、`nvidia-smi` 计算进程 PID 和 `docker top` 三方对应。表中进程显存为核对时的快照。

## 推理服务配置

| 参数 | `qwen3.8-27b` 两个实例 | `qwen3-vl-30b` OCR 实例 |
| --- | --- | --- |
| `/v1/models` 返回的模型 ID | `qwen3.8-27b` | `Qwen/Qwen3-VL-30B-A3B-Instruct-FP8` |
| 张量并行 | 每实例 TP=2 | TP=2 |
| vLLM / PyTorch | `0.27.1+cu129` / `2.13.0+cu129` | `0.23.0` / `2.11.0+cu130` |
| 精度与量化 | BF16，启动日志为 `quantization=None` | FP8 权重量化，运行 dtype 为 BF16 |
| 最大上下文 | 262,144 token | 65,536 token |
| 调度序列上限 `max_num_seqs` | 每实例 8 | 256 |
| 启动时报告的 GPU KV 缓存容量 | 每实例 1,282,442 token | 1,149,504 token |
| 缓存与调度 | 启用前缀缓存，`max_num_batched_tokens=8192`，MTP 投机解码 3 token | 启用前缀缓存和 chunked prefill，显存利用率参数为 `0.9` |

参数来自节点的容器启动配置、vLLM 启动日志和实例 `/v1/models`。后续压测按实际请求入口记录实例范围，区分单个 TP=2 实例和经网关的流量。调度上限和 KV 缓存容量属于部署参数，压测结果另行记录。

## 病案解析流水线并发配置

测试环境流水线对应 `user_canvas.id = 3be6fcd058ce11f1ab13b5606b24de97`，项目内保存为 [pipeline_v7.2_medical_order.json](../../dsl_versions/pipeline_v7.2_medical_order.json#L857)。

| 配置 | 配置位置与取值来源 | 并发含义 |
| --- | --- | --- |
| `MAX_CONCURRENT_TASKS` | RAGFlow worker 启动环境变量。测试节点的 MedLink RAGFlow 有 4 个 worker 进程，均未设置该变量，部署代码默认值为 5。 | 每个 worker 最多执行 5 个解析任务，4 个进程合计最多执行 20 个文档解析任务。已提交的其余任务在 Redis 队列等待。 |
| `vl_global_concurrency` | DSL 的 `Parser:MedLink` → `setups.pdf.vl_global_concurrency`，项目内保存的 DSL 配置为 26。 | 每个 worker 进程共享 26 个在途 VL HTTP 请求槽位。单个 Parser 实例的页级并发和单次 Extractor 执行的 chunk 级并发均为 `26 // 2 = 13`。 |

4 个 worker 都执行这份 DSL 时，合计最多有 `4 × 26 = 104` 个在途 VL HTTP 请求。在途请求包含等待 vLLM 调度的请求，同一页也可能先后发出分类、内容提取和坐标定位请求。实际同时推理的页数取决于请求构成和 vLLM 调度。

代码位置见 [文档任务限流](../../rag/svr/task_executor.py#L168)、[DSL 配置读取](../../rag/flow/parser/parser.py#L464)和 [VL 请求信号量](../../rag/flow/extractor/vl_rate_limit.py#L113)。

## 2026-11-28 VL 页面并发复测

本轮在测试节点 `10.16.3.16` 上直连 `127.0.0.1:8090` 的 `Qwen/Qwen3-VL-30B-A3B-Instruct-FP8` 实例（GPU 1、GPU 2，TP=2）。从 `test/document/badcase/docs` 的 15 份去重 PDF 渲染得到 497 个不同页面，各档使用相同的样本顺序（随机种子 42）。每页顺序执行 OCR 分类和正文或表格提取。该口径覆盖 VL 模型调用，流水线调度、坐标定位和后处理耗时未纳入计时。

每档先填充 30 秒，持续补页测量 180 秒，再排空剩余请求。吞吐按测量窗口内成功完成两步 OCR 的页数计算。P95 取测量窗口内开始且成功完成的页面，包含其排空耗时。全轮失败率包含排空阶段的超时和输出截断。vLLM 指标每 2 秒采样，运行与等待峰值分别取各自最大值。

| 页面并发 | 测量窗口成功页数 | 成功页/分钟 | 单页 P95 | 运行请求峰值 | 等待请求峰值 | KV Cache 峰值 | 全轮失败率 | 超时 / 截断 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 32 | 143 | 47.67 | 66.47 秒 | 32 | 0 | 14.46% | 3.37%（6/178） | 1 / 5 |
| 64 | 135 | 45.00 | 112.43 秒 | 64 | 14 | 27.37% | 5.03%（10/199） | 7 / 3 |
| 96 | 112 | 37.33 | 125.12 秒 | 96 | 43 | 40.04% | 4.33%（9/208） | 6 / 3 |
| 104 | 105 | 35.00 | 123.17 秒 | 104 | 44 | 43.05% | 4.78%（10/209） | 7 / 3 |

32 页档在这批样本中吞吐最高、P95 最低。104 页档观察到 104 个请求进入运行状态，吞吐较 32 页档低 26.6%。四档均无 vLLM 抢占，复测结束后运行和等待请求均归零。原始 JSON 中的超时记录保留为 `status=transport_error`、`error_type=timeout`，表中按异常类型计入超时。

[压测脚本](../../test/document/badcase/vl_page_capacity/benchmark_vl_page_capacity.py) · [原始结果 JSON](../../test/document/badcase/vl_page_capacity/results/20261128_164126.json)
