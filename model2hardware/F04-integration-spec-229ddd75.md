# M2-F04 · Norm、单组路由与输出链产品接入规格

2026-12-23 · **待评审，尚未实施**。本轮审阅对象为第 1 节五项决策。F04-A/B/C 已完成静态核验，用户同意起草接入规格。下文的 v4、公式和数值均为实施建议及验收预期。适用范围仅为固定 KIMI 3 文本单请求、单步 Decode。

## 1. 建议决策

| 编号 | 建议 | 选择理由与限制 |
| --- | --- | --- |
| F04-D01 | 用现有 `--runtime-profile` 显式启用独立 v4，完整继承 v3。保留默认、C5、v2、v3 | 新的分派和计费假设只影响主动选择者，已签核 v3 仍可重建 |
| F04-D02 | 69 层 KDA 输出门控 RMSNorm 选连续输入的 FLA Triton CUDA 条件，eps=1e-5 | 可唯一归属原位写回和 rstd。native 另有复制，暂留独立对照 |
| F04-D03 | 92 层 MoE 选普通模块化 CUDA 融合 grouped_topk，单组 896 选 16 | 与图中分母常数一致，有限同分优先小索引。PyTorch 回退的零和、同分规则不同 |
| F04-D04 | 选普通 BF16 LM head、无额外处理的 greedy、FP32 块归约。限定无 NaN 的 logits 和固定 Triton 并列规则 | 可解释整行复制何时省去，防止把 kernel 加载转型计为 FP32 整行写回 |
| F04-D05 | 按配置、门控 Norm、路由、输出、离线交付五步推进。先接入已证调用边界，权重格式、元数据和跨区生命周期分别留 F05～F07 | v4 的可见变化为条件语义和读写小计。完整资源量继续未知，最终基准 HTML 单独审阅 |

## 2. 条件、来源与兼容

- 建议文件 `evals/m2/kimi3_runtime_semantics.json`、`evals/m2/kimi3_semantics_conditions.json`，profile ID 为 `kimi3.decode.unsharded.kda_conv_mla_semantics.v4`。复用现有 scenario、build-kimi3、validate 和离线导出入口。保持 Artifact schema、输入限额、旧公式及历史文件不变。不得由环境探测、空设置或加载 v3 自动激活 v4。
- 模型提交 `c7945ea0e737dcaddd22c68ddb7639b1407c081c`，vLLM v0.34.0 提交 `62d4bc3c7e33b1b6c906e233e6af2d3506c482ca`。绑定 v3 profile、MLA 与卷积条件文件摘要，继承 SM100 条件、B=1、并行度均为 1、普通 eager、非投机、无专用 Decode、非 batch-invariant、Marlin W4A16、NoDPEP Standard、Triton KDA 与 TRITON_MLA。遵守既有 slot、分页和 S+1 约定。实际设备、可部署性和运行结果不作保证。
- 在 `evals/m2/` 固定并复验 gated_norm_sources、routing_kernel_sources、native_boundary_sources、output_sources、output_dependencies、linear_path_sources 和 torch_linear_sources 各 JSON 收据及所引用文件，复用既有模型、权重头部、F01 和 C17 证据。PyTorch 2.14.0 的 CI pin 指向 Triton `675c59878aa2280b31f722aaf42b825fcee21de8`，仅作本案例参考。报告分列来源事实、选定条件和仍未知项，运行时绑定留 M4。
- 共享只读校验器，从配置与快照推导层号、头部、shape、算子、边、消费者、别名及条件。先校验原图，再验证 v4 变换和区域成员。三个审计入口继续接受原 v3 数据。产品不得依赖审计输出、递归构建旧 Artifact、联网或执行第三方代码。
- 缺证、哈希不符、条件冲突、遗漏层、拓扑错误、重复收费均拒绝构建，不写部分结果、不静默回退。无法从快照验证的运行值须显式标为假设。超出本案例的输入不继承条件结论。未覆盖资源项继续显示 unknown 或 incomplete，其他 unsupported 不变。

## 3. 图与计费规则

保留节点 ID、层级、依赖和消费者。仅在对应阶段通过核验后，v4 将 69 个 attention.output_norm.epsilon 标为 represented，将 92 个 ffn.router.runtime_routing 和 1 个 logits_processing.unexpanded 的 operator 改为现有 identity 并标为 represented。保留 ID 便于跨版本定位，显示标签和证据改写为已选择的条件。边界 identity 仅表达数学值透传，不能据此推断零复制。以逐项访问计划决定读写。

下表按单步、单次调用列出**新增已知贡献**，单位 B。每项只归属一个叶，父级仅聚合。未列的未知读写不能自动填零。同一方向同时有已知项与未知项时，value 保持 null，仅将已知部分写入 incomplete 的 known_subtotal。已核实融合内部无独立物化的中间值可标条件零，说明覆盖范围。不同调用的生产写和消费读各计一次，不因共用地址而抵消。已登记的访问必须先核对并复用或替换。下表不包含硬件分块重载、HBM 事务或工作区峰值。

### 3.1 KDA 门控 Norm

仅匹配 69 个 KDA attention 子树。对每头 128 个元素计算 `x / sqrt(mean(x²) + 1e-5) × w × sigmoid(g)`。x、g 各 96×128 个 BF16 元素，w 跨头共享。转 FP32 计算，按 x 类型写回。选择 FLA 的 forward_cuda，连续 x、有效 gate 行步长、无 bias、残差或 prenorm。单独验证输出与 x 同址、外部 copy_ 确为自拷贝。递推选 Triton 本身不足以选择此路径。

| 归属叶 | 读 | 写 | 说明 |
| --- | ---: | ---: | --- |
| output_norm.square | 24576 | 0 | 读 recurrence.cast_back.out 一次，normalize 复用 |
| output_sigmoid | 24576 | 0 | 读 g，output_gate_heads 仅视图 |
| output_norm.rsqrt | 0 | 384 | 96 个 FP32 rstd 辅助写，不伪造图边 |
| output_gated | 0 | 24576 | 写回 x 一次，自拷贝无额外流量 |

output_norm.affine 的 w 读仍未知，F32 头部不证明加载后类型。沿用既有额外副本条件，不新增驻留量。递推和 g_proj 的生产写不在此区，保留既有已知项与未知原因，后续按 F07 处理。原 epsilon 已按参数无关加法计 96 FLOP/层，不再增加。不得修改 AttnRes、Q/K 或其他 Norm。

### 3.2 单组路由

限定层 1～92、有效非 padding token、非 MegaMoE、无 EPLB 重映射或模拟。显式要求融合开关、可用 CUDA 分支、FP32 校正偏置、单组、归一化及比例 1。按 s=sigmoid(logits)，用 s+b 选专家，按原 s 取权，再乘以 `1/(Σs+1e-20)`。保留 IR 数学除法与比例节点，禁止叠加实现指令。有限同分取较小专家 ID。有效分全零时输出零。全部无效时权重 1/16，ID 无保证。正常案例要求至少 16 个有效候选，异常例只验行为，不能据此选定专家或推导 bank 访问。

| 归属叶 | 读 | 写 | 说明 |
| --- | ---: | ---: | --- |
| sigmoid | 3584 | 0 | 接收 projection 的 896 个 FP32 logits |
| corrected | 3584 | 0 | 读一次偏置。v3 已计其驻留容量 |
| topk | 0 | 64 | 16 个 INT32 ID，仅限 grouped_topk 出口 |
| runtime_routing | 0 | 64 | 16 个 FP32 最终权重 |

融合区从 sigmoid 到 runtime_routing，projection 在区外。gather、sum、epsilon、renormalize、scale 及选择中间量不另收边界流量。保留 topk 到所有专家消费者的边。下游索引转换和专家侧读写未核验，不向全图传播 INT32。topk 比较指令数仍未知。

### 3.3 输出链

普通 V1 GPU runner 先选一行，compute_logits 应用一次最终 RMSNorm，eps=1e-5，按既有 native/vllm_c 同型输出条件。无偏置、普通未量化 BF16 头，TP1 无 gather，词表无填充，scale=1，无 soft cap、head_dtype 覆盖、语法约束、惩罚、强制生成、回放、logprobs 或自定义处理。temperature=0，top_k 禁用、top_p=1、min_p=0。无额外整行复制。FP32 头覆盖和处理器触发的 FP32 副本只作反例。

| 归属叶 | 读 | 写 | 说明 |
| --- | ---: | ---: | --- |
| output.final_norm.square | 14336 | — | 选中行作为输入，按一次 Norm 调用计 7168 个 BF16 元素 |
| output.final_norm.affine | — | 14336 | 最终归一化结果，内部临时访问和权重读未知 |
| lm_head.projection | 14336 | 327680 | 输入行和 163840 个 BF16 logits，权重读另留未知 |
| logits_processing.unexpanded | 0 | 0 | 透传同一行，无独立物化 |
| sampling.argmax | 328328 | 1928 | 包含两级归约间交换和最终 INT64 结果 |

“—”表示本行不新增该方向的计划。Norm 按调用边界列贡献，不断言其内部融合。保留行选择和采样元数据等未覆盖项的未知状态。argmax 的读为 327680 + 160×4 + 8，写为 160×4 + 160×8 + 8。每块 1024 个元素，加载后转 FP32，温度为零不加噪声。合并 160 个块时屏蔽补至 256 的无效项，只读取胜出块的一个 ID。相等最大值取最小全局 ID，块内 NaN 行不保证结果。不得把数组字节再次记为驻留或将局部归约再加到语义比较次数。

## 4. 验收预期

以 v3 同场景为对照，逐项在产品代码之外复算。每步增量与 S、目标速度无关。

| 来源 | 新增逻辑读 B | 新增逻辑写 B |
| --- | ---: | ---: |
| 69 × 门控 Norm | 3391488 | 1722240 |
| 92 × 路由 | 659456 | 11776 |
| 1 × 输出链 | 357000 | 343944 |
| 合计 | 4407944 | 2077960 |

| 场景 | S | Token/s | v4 根读小计 B/步 | v4 根写小计 B/步 | 驻留小计 B |
| --- | ---: | ---: | ---: | ---: | ---: |
| first | 0 | 20 | 1120363760 | 464532232 | 1097825152 |
| baseline | 4096 | 20 | 1233609968 | 464532232 | 1211071360 |
| rate | 4096 | 40 | 1233609968 | 464532232 | 1211071360 |
| history | 8192 | 20 | 1346856176 | 464532232 | 1324317568 |

完整值均保持 null。baseline 的 MAC/FLOP 已知小计仍为 114661310464 / 229826999403，LM head 为 1174405120 / 2348810240，argmax 语义比较 163839 次。相同 S 下 20→40 Token/s 只按速率改变需求和时间预算，不能输出实测性能或预测时延。历史增长沿用 v3 缓存差额。保持 partial、not_verified 和空 runtime binding，不以节点状态改善推定 M2 完成。

## 5. 实施顺序与退出条件

| 步骤 | 交付与公式 | 必须核验 |
| --- | --- | --- |
| I01 配置与兼容 | 仅增加显式 v4，暂沿用 m2-resource-5-mla-projection | plan 与案例精确绑定，拒绝未知键、错版、篡改、跨计划混用。v4 与 v3 数值一致。默认、C5、v2、v3 基准 JSON/CSV 逐字节复现 |
| I02 门控 Norm | m2-resource-6-gated-norm | 69 个权重及全部消费者，近零区分 eps，非连续输入或 native 不得使用原位规则，错误副本及重复计费拒绝 |
| I03 单组路由 | m2-resource-7-grouped-routing | 92 层 184 个头部及动态索引边，覆盖跨 warp 并列、零和、无效槽、误用校正分数和回退开关 |
| I04 输出链 | m2-resource-8-decode-output | 两个头部及 9 个算子，检查投影方向、重复 Norm、处理器覆盖、1023/1024 并列、全负无穷、NaN、末端 ID 与 BF16 舍入 |
| I05 交付 | 沿用 I04 公式，独立复建、导出与审阅 | 四场景数据对账。baseline、rate、history 三份离线报告，重复基准四文件字节一致。双浏览器断网检查，单独审阅基准 HTML |

每步用 `outputs/m2f04/integration/` 下不同新目录，旧结果只读。逐层校验成员数、方向、宽度、归属、父级并集、未知原因和幂等性。每步只接受该步累计差额，检查旧计划回归和完整预检。独立公式禁止读取产品生成的小计作为期望。I05 复核 HTML 内嵌数据、JSON、CSV 和详情一致，检查 KDA 原位写回、路由偏置与并列、输出旁路与块间交换。仅审核本批指定摘要的 HTML，不继承 F03 图审、不自动更新 previews。F04 关闭须有技术证据和人工结论，Q04 与 M2 分别评估。

仓库依据为 `docs/M2_F04_SEMANTICS_SPEC.md` 第 2～7 节、`docs/M2_F03C_INTEGRATION_SPEC.md` 第 8～9 节和 `docs/M2_MODEL_ANALYSIS_SPEC.md` 的 F05～F07 分工。本文可独立审阅。
