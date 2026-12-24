# M2-F07 · 激活访问与临时存储产品接入规格

2026-12-24 · **待审草案，F07-D01～D05 尚待确认，I01 尚未启动。** 审阅对象是以下五项决策。本文包含独立审阅所需的条件、数字与验收方法。现有 v6 和已签核报告保持原样。

目标是让使用者在 KIMI 3 单请求、单步文本 Decode 的节点详情中，查到当前条件下新增的激活读写、发生位置及仍未知的费用。下文的数值均为静态条件推导，未做 Profiling。

## 1. 待审决策

| 编号 | 建议 | 需要接受的边界 |
|---|---|---|
| F07-D01 | 仅由现有 `--runtime-profile` 显式选择 v7，继承完整 v6 条件和来源链 | 默认和旧计划不迁移。v7 只覆盖第 2 节的单行路径 |
| F07-D02 | 提供两份互斥的固定 v7 配置，分别假设 MLA 的 sigmoid 融合或单独物化。首份用作验收基准 | 两份均采用分投影和 MoE 直接归约。无自动选择、无混用，不依据 eager 猜测编译结果 |
| F07-D03 | 在已有叶计划增补激活访问，KDA 复制归递推出口，隐藏行选取归最终 Norm 入口。逐事件对账，父级只汇总一次 | 不增语义算子，不改已有计算或权重、缓存、状态、寻址费用。完整读写未知时只增已知小计 |
| F07-D04 | 节点说明标明条件、范围和排除项。临时存活样例保留在开发审计，产品不增容量或峰值指标 | 局部样本不进入驻留量、带宽或硬件总容量。保留未知、不支持和不完整标识 |
| F07-D05 | 分配置、跨层与首尾、MoE、Attention、离线验收五批实施 | 两份配置都做数据核验。仅融合案例的基准 HTML 提请人工审阅，其他案例不继承该签核 |

## 2. 配置与证据

### 2.1 拟用入口

保留 scenario、build-kimi3、validate 和离线导出流程，不改 CLI、Artifact schema、CSV 列、256 MiB 输入上限或 UI。以下文件名和 ID 为设计值，待 I01 实施。

| 项目 | 融合案例 | 单独物化案例 |
|---|---|---|
| evals/m2 下 profile 文件 | kimi3_runtime_activation_fused.json | kimi3_runtime_activation_materialized.json |
| profile ID | kimi3.decode.unsharded.activation_fused.v7 | kimi3.decode.unsharded.activation_materialized.v7 |
| plan ID | kimi3.decode.vllm_0_34_0.latent_mla.activation_fused_v7 | kimi3.decode.vllm_0_34_0.latent_mla.activation_materialized_v7 |
| mla_sigmoid_case | fused | materialized |

两份配置均保留 v6 原有的 `activation_case` 等全部值，另加 `activation_access_case=k3_single_row_split_mla_direct_marlin_v1` 和表列的 `mla_sigmoid_case`。用一份 `evals/m2/kimi3_activation_access_conditions.json` 记录两案条件、v6 锚点及来源摘要。I01 对两份 profile 和条件文件分别固定原始字节摘要，配置、ID、plan 与案例严格一一匹配。缺项、多项、类型错误、错配或篡改均拒绝，失败不输出部分结果或静默退回 v6。

### 2.2 固定证据与适用条件

- KIMI 3 快照 `c7945ea0e737dcaddd22c68ddb7639b1407c081c`，vLLM v0.34.0 `62d4bc3c7e33b1b6c906e233e6af2d3506c482ca`。父配置 `kimi3_runtime_hybrid.json` 的 SHA-256 为 `ffacfa590a3ee04e9abc287bc5fb6c1df9c48260c637a61e4d3408d6d20cc074`，`kimi3_hybrid_conditions.json` 为 `b4b433369016c0d2d50d90ab11d95a567a3620f9942e80223664059c30b7e451`。
- 沿主仓库 `docs/M2_F06_INTEGRATION_SPEC.md` 第 2 节递归验证旧条件。按 `docs/M2_F07_ACTIVATION_SPEC.md` 第 6～11 节逐文件核对来源、commit、摘要与引用范围。包括 `mla_activation_sources.json`（SHA-256 `2d9a21a5362c406b031c156bcfede08f1aacd98c0fe708a48ad63969d4bde5a1`）和线性层、量化分派、模型、运行时、专家及输出相关收据。复用同一版本文件，冲突拒绝。I01 给出完整清单，报告可追溯至 profile、条件、源码与规则版本。
- 延续 v6 的单设备 SM100、TP/PP/DP=1、无 SP、有效单行纯 Decode 和 greedy。直接文本查表，普通 BF16 eager，无在线量化覆盖、投机、额外嵌入、辅助采集或专用 Decode。S=0 仅为公式边界，不推断实际调度或存在上一生成 token。目标速率不决定物化方式。
- KDA 采用合并投影、Triton 递推、连续 core 和原位门控 Norm。MoE 采用 Marlin W4A16、NoDPEP Standard、直接写归约目标、CUDA SiTU 与 vllm_c RMSNorm。要求目标对象身份成立，不能由 NoOP 名称推断无复制。排除独立复制对照。
- MLA 采用 NoPE、单 rank Triton。模型传递辅助流，普通 MXFP4 配置的线性层使用 UnquantizedLinearMethod，单行低于 512 行阈值，QKV 与 gate 分两次投影。门控函数具有独立编译装饰，故提供两案。两次调用不证明实际并发或执行成功。
- 产品只从快照、配置、IR 和已核验的原计划推导。禁止依赖 outputs、导入开发审计结果、运行上游源码、探测 GPU 或递归生成旧 Artifact。F07-G 的四场景摘要白名单仅用于验收，不限制产品支持的合法 S 或速率。

## 3. 计费归属与状态

### 3.1 条件增量

以下为 B/单请求 Decode 步。V = 7168 × 2 = 14336 B。事件数按 F07-G 归属项统计，单项可含多个字段。最后两行二选一。

| 区域 | 事件 | 新增读 | 新增写 | 归属 |
|---|---:|---:|---:|---|
| AttnRes | 187 | 16930816 | 5347328 | 每次调用的 cast_back |
| Embedding 与隐藏行选取 | 2 | 14336 | 28672 | embedding.lookup 与 output.final_norm.square |
| 首层 dense | 3 | 217088 | 217088 | gate_proj、situ.cast_back、down_proj |
| MoE | 1104 | 49647616 | 47339520 | 92 层各 12 项 |
| KDA | 483 | 6107328 | 12890304 | 69 层各 7 项 |
| MLA 融合 | 168 | 2629632 | 2608128 | 24 层各 7 项 |
| MLA 单独物化 | 192 | 3219456 | 3197952 | 每层另加 output_sigmoid |

- AttnRes 有 b 个旧块、delta 标志 d、保存标志 w 时，读 (1+b+d)V，写 (1+d+w)V。187 次调用共读块 816 次，178 次带 delta，8 次保存。第 0、12、24、36、48、60、72、84 层 pre_ffn 改指向 attention 输出，不另收复制。最后一个 FFN 由 final_attnres 消费。
- 查表只补写 V。隐藏行选取只补读写各 V。token 转换、索引、采样控制和交接不在增量中。首层 gate/up 共用投影，SiTU 内部 FP32 中间值不另计，三份权重读保留。
- MoE 每层按 F07 分析规格第 7.2 节的 12 项读写核对。原输入分别被 router、latent down 和共享投影读取。归约与共享合并分开，保留路由 logits 消费，merge 后续读取归下一次 AttnRes。
- KDA 每层按第 8 节的 q_proj、f_b_proj、recurrence.gate_bias、recurrence.beta_sigmoid、recurrence.cast_back、复制到 core、o_proj 核对。保留卷积、状态和门控归一化已有费用。
- MLA 每层按第 9.2 节的 q_a_proj、g_proj、q_norm.affine、kv_norm.affine、q_b_proj、gate_mul、o_proj 核对。前两项分别读 V，写 4224 和 24576 B。单独物化另读写各 24576 B，gate_mul 改读物化结果，保持其字节数。保留既有吸收投影、KV 和 pv。未启用的 output_sigmoid 不新增读写，也不把原未知强改为零。

### 3.2 运行时事件与旧值保护

建立内部事件清单，以完整模块路径、操作、方向和字段区分。先核对原计划的状态、单位、值、小计、别名、输入输出和消费者，再一次性合并到叶，最后沿已有父链汇总。新增同一事件两次、缺项、错层、重复覆盖或冲突时拒绝。不得直接改根指标。保留旧依据并补充条件、增量、公式与未知原因。

| 事件 | 产品归属和必须核验的结果 |
|---|---|
| 每层 runtime.copy_to_core | 归本层 recurrence.cast_back。保留递推内部读 0 的依据。独立临时输出写 24576 B，随后复制读写各 24576 B。原叶读 known 0、写 incomplete 小计 0。扩展范围后读写为 incomplete 小计 24576 / 49152 B，注明包含复制。后续门控 Norm 读 core 不变 |
| runtime.hidden_selection | 归 output.final_norm.square。原叶读写 incomplete 小计 14336 / 0 B，增加选行后为 28672 / 14336 B。须能区分选行源读和 Norm 再读。8 B 索引排除，final_attnres 仅保留自己的输出写入 |

以上 70 个运行时事件不创建新语义叶。KDA 的 69 个复制事件与已有递推出口新增项共用归属，选行使用一个独立的现有叶。融合案 1947 项对应 1878 个变更叶，物化案 1971 项对应 1902 个变更叶。每项在独立对账中仍可追踪。

非零增量仅允许叠加到核对过的 unknown 或 incomplete 方向，唯一例外是上表扩展范围的 KDA 读。unknown 从无已知部分开始记录增量，incomplete 保留旧小计再加。变更方向统一保持 incomplete、value=null，不承诺完整覆盖。增量为零的方向逐字段保持，不能把 unknown 当作已知零。新增依据与旧字段不一致时停止。仅按核验后的新计划重新生成父级说明和小计。

## 4. 展示与容量边界

- 复用现有场景条件、指标说明及公式依据。根和 Decode 标明所选门控假设、单步逻辑字节及漏项。叶能查到本次增量、原有部分、归属事件和限制。不从节点重新推算资源，不修改展示层。在报告中明确两种配置都是条件推导。
- 保持原驻留容量、权重、状态和存储别名。临时激活、锁、工作区预留不写入 resident_extras。F07-G 交接模型最大已列载荷 157696 B，S=4096 时 186 个内部事件的最大已列载荷 1938624 B。两数只用于开发对照，不相加、不乘层数、不进入产品容量。
- 保留完整临时峰值、激活总访问与物理流量未知。未覆盖辅助流时序、分配器预留、部分控制字段、排序、初始化、Mid_O 流量及实际释放。不得推导实测 HBM 带宽、E2E、TTFT 或 TPOT。

## 5. 独立验收目标

相对 v6，融合案增加读写 75546816 / 68431040 B，单独物化案增加 76136640 / 69020864 B。差额每个方向均为 24 × 24576 = 589824 B。下表为拟接入后的根逻辑已知小计，单位 B/步。依据是 F06-I04 的根指标和 F07-G 独立账目，尚无 v7 产品实跑结果。

| 场景 | S | token/s | 融合读 | 融合写 | 单独物化读 | 单独物化写 |
|---|---:|---:|---:|---:|---:|---:|
| first | 0 | 20 | 137537747924 | 532963332 | 137538337748 | 533553156 |
| baseline | 4096 | 20 | 137650994132 | 532963332 | 137651583956 | 533553156 |
| rate | 4096 | 40 | 137650994132 | 532963332 | 137651583956 | 533553156 |
| history | 8192 | 20 | 137764240440 | 532963336 | 137764830264 | 533553160 |

验收程序独立从原始 v6、层类型、公式及父子关系重建两案预期，再与 F07-G、产品 JSON 和 CSV 逐项比对。四场景各核对 374 条交接和 186 个内部样本。重复基准字节一致。改变速率不改变每步数值。另测 S=5758、5759、5760、5761，保持 v6 跨页差异，激活增量恒定。两案数字差异只允许在 24 个 MLA output_sigmoid 及其祖先出现。

## 6. 实施顺序与退出条件

| 批次 | 拟用规则版本 | 本批退出条件 |
|---|---|---|
| I01 配置与兼容 | m2-resource-14-addressing-consumer | 分别固定两案来源与配置，验证场景、构建、往返、拒绝路径。指标等于 v6，明确标注尚未增加激活访问 |
| I02 跨层与首尾 | m2-resource-15-activation-boundaries | 覆盖 AttnRes、Embedding、选行和首层 dense。192 项，较 I01 增加 17162240 / 5593088 B。核对 8 次前缀替换、最终调用及选行 |
| I03 MoE | m2-resource-16-activation-moe | 较 I02 增加 49647616 / 47339520 B。验证 92 层、三路输入、共享合并和目标身份。拒绝重复归约、误收复制和重复路由消费 |
| I04 Attention | m2-resource-17-activation-attention | 接入 KDA 与两种 MLA 案例。核对 69 次复制、24 层分投影、门控差额、第 3 节叶计数与第 5 节所有小计。拒绝错误投影、复制遗漏、误加已计读取、错误区间和峰值冒充容量 |
| I05 离线验收 | 沿用 I04 | 两案四场景及重复基准数据对账。两案各导出 baseline、rate、history，Chromium 和 Firefox 核对下钻、说明、未知项及下载一致性。仅融合案 baseline 的 report.html 按完整摘要另行人工审阅 |

各批使用 `outputs/m2f07/integration/` 下的新目录，分开保存两案。逐批执行自动化测试、静态检查和离线来源核验。保证默认、C5、v2～v6 的 JSON/CSV 字节不变。保持 18392 个节点、16195 个算子、18954 个 tensor、17683 个存储、349 个 unsupported、原算术计数、空运行时绑定及 partial/not_verified。保留旧报告与 previews，不沿用 F06 签核。回退时显式选原计划或相应批次代码。

**当前关口**　请审阅第 1 节 F07-D01～D05。确认后从 I01 开始。确认规格不代表数据验收、人工图审或关闭 F07、Q05 和 M2。
