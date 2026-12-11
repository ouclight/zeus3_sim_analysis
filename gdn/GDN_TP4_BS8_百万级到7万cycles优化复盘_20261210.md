# Qwen3.5-9B GDN：TP4 / BS8 从百万级到 70,542 cycles 的优化复盘

更新日期：2026-12-10。本文只总结 **GDN**，不包含 GQA、FFN 等其他模块的收益。

## 1. 结果与起点校准

“110w → 7w”可以概括这次百万级到七万级的优化，但现有完整 GDN 验收记录中的起点是 **1,281,701 cycles，约 128 万**，不是精确的 1,100,000。其卷积/State 阶段为 **1,255,388 cycles**。本文使用可追溯的记录，不把阶段耗时和完整模块耗时混算。[初始基线](torch_zeus/codex_work/gdn_tp4_bs8_c512k_20261126/report.md) · [同输入基线复跑](torch_zeus/codex_work/gdn_tp4_bs8_opt_20261126/baseline_trace2/accepted_performance.json)

| 指标 | 初始归档基线 | 当前采用版 |
| --- | ---: | ---: |
| 完整 GDN 单层 cycles | 1,281,701 | **70,542** |
| 时间，400 MHz | 3,204.2525 μs | **176.3550 μs** |
| 完整模块启动数 | 3 次 launch | **1 次 launch** |
| State 精度 | FP32 | **FP32** |
| 卷积历史、最终输出 | BF16 | **BF16** |
| DT 数据搬运 | 初始三阶段不与融合版混算 | **两核均为 0** |

按首末阶段的数值计算，累计少 **1,211,159 cycles**，耗时下降 **94.4962%**，阶段耗时比约 **18.1693×**。**这是演进里程碑的首末比值，不是使用同一份输入直接重跑得到的首末 A/B 倍数**：早期使用固定随机非零 State，后期补充了 CPU 实际历史递推检查点；各轮严格收益应以该轮冻结 fixture、工具链下的 A/B 为准。早期的 **1,281,701 → 84,000** 已有同 fixture 比较，近期的 **71,100 → 70,542** 也有逐位结果及生产复测证据。[早期比较合同](torch_zeus/codex_work/gdn_tp4_bs8_opt_20261126/report.md) · [最新复测](torch_zeus/codex_work/gdn_decode_report_20261210/report.html)

### 测量范围

- 输入为真实 **BS8 `[8,4096]`**，不是两次 BS4 的耗时相加。TP4 本地 shard：K/V heads 为 4/8，Dk=Dv=128，卷积宽度为 4。
- 一次测量覆盖输入投影、卷积、完整 State 更新、输出 Norm/gate 和输出投影；不含独立 pre-Norm、跨 rank all-reduce、调度器和首次布局准备。
- 单 TP rank 使用一个 die 的两个物理 core，每核有四路 VP。TP4 不表示这次 kernel 在四个物理核上执行。
- 原三阶段耗时按各 launch 的 `max(core0, core1)` 顺序累加；融合版取一次 launch 的两核最大值。`μs = cycles / 400`，不使用仿真墙钟时间。
- 使用冻结本地 C++ CycleSim；模拟器 SHA256 为 `058456aa408ef05231f34ba3e711db001daec037e6e1e0ffec5a8b25355789c7`，编译器 SHA256 为 `29102d73750956d09f64698908b6a47b34d306266763767dbbb5fea55668f44e`。未修改时间模型换取结果，没有使用 CUDA、Relay 或 VCS。

## 2. 最初为什么慢，为什么想到 packed

最初完整模块的分解如下：

| 阶段 | 实际 kernel | cycles | 占比 |
| --- | --- | ---: | ---: |
| 输入投影和门控 | `sgl_linear_bf16_gdn_in_kernel` | 17,079 | 约 1.33% |
| 卷积和递归 State | `sgl_fused_conv_recurrent_gdn_indexed_dvblocked_kernel_bf16` | **1,255,388** | **约 97.95%** |
| 门控 Norm 和输出投影 | `sgl_rms_silu_gated_o_proj_kernel` | 9,234 | 约 0.72% |
| 完整 GDN | 三阶段累计 | **1,281,701** | 100% |

因此，主要切入点是卷积/State 的布局、访问和执行方式。只优化输入或输出 PE，不足以解释百万级到七万级的变化。

packed 思路来自此前 TP4 / BS4 的实际经验，并由经验库中的 canonical→packed 复盘指导推广到 BS8，随后用实际编译指令和完整模块 A/B 验证。它不是偶然发现一个名字不同的 API：

1. **持久 State 改为消费者需要的 VK 顺序**，物理排列为 `[pool, Hv, Dv, Dk]`，让每个 value 行消费连续的 128 个 key 元素；保留完整 FP32 数值。
2. **卷积历史改为 tap-major 平面**，三个历史 tap 分别连续，匹配每核实际消费的 Q/K/V 通道。
3. 将已有配对 head、4VP 大块计算和 SRAM 中间结果复用扩展到完整八行。
4. 把输入投影、卷积、State、Norm/gate 和输出投影放入同一次真实 GDN 调用，减少阶段之间的布局与调度交接。
5. 在原公开入口中自动分派，实际 kernel 仍为 **`sglang_gdn_fused_tp4_kernel`**，名称、参数和默认接口不变，上层无需额外传 TUNED。

**这一轮是布局、融合和排程的组合收益。没有“只改变布局、其余全部固定”的完整消融，不能把 10.96× 全归因于状态转置，也不能把减少两次 launch 当成全部原因。** canonical→packed 的一次性准备在 Decode 计时外，之后每步完整 State 的读、改、写均在 kernel 计时内。[BS8 packed 推广与生产接入](torch_zeus/codex_work/gdn_tp4_bs8_opt_20261126/report.md)

## 3. 哪些手段有效：完整演进链

下表倍数按“本行优化前 ÷ 优化后”计算。相邻行展示历史版本演进，不代表每项收益在任意其他排程上都能独立叠加。

### 3.1 结构与布局：1,281,701 → 80,149

| 优化项 | 具体改动 | 作用 | 效果（cycles 变动） | 本步性能倍数 |
| --- | --- | --- | ---: | ---: |
| BS8 packed 完整融合 | 复用 VK State、tap-major history、配对 head 和 SRAM 结果，扩展为真实八行完整调用 | 消除 generic 路径的大量布局、分阶段和重复交接成本 | **1,281,701 → 116,925，−1,164,776** | **10.9617×** |
| SRAM bank padding | 仅在 GDN 本次 JIT 启用 padding，保留所有复用/同步校验 | 改善该排程下四 VP 的 SRAM 布局与访问交接 | **116,925 → 84,000，−32,925** | **1.3920×** |
| 输入预投影与两请求输出流水 | 分离 PE 投影与 VP 发布，提前下一组输入，分两行提交输出 | 增加 PE 与 State VP 的重叠 | **84,000 → 81,698，−2,302** | **1.0282×** |
| 卷积与固定权重 DT 清零 | 四 tap 直接 FP32 乘加；固定 BF16 权重首次排列为连续平面并缓存 | 取消运行期 history 拼接与权重重排；每核 28 条数据 DT、9 条 DT_MAIL 均降到 0 | **81,698 → 80,149，−1,549** | **1.0193×** |

验收：[packed 初版](torch_zeus/codex_work/gdn_tp4_bs8_opt_20261126/packed8_v1/accepted_performance.json) · [84K 生产版](torch_zeus/codex_work/gdn_tp4_bs8_opt_20261126/production_v1/accepted_performance.json) · [81,698 生产版](torch_zeus/codex_work/gdn_tp4_bs8_opt_20261126/pe_production_v2/accepted_performance.json) · [DT 清零生产版](torch_zeus/codex_work/gdn_tp4_bs8_opt_20261126/dt_production_v1/accepted_performance.json)

这里最重要的两点是：

- **padding 对 116,925-cycle 版本有 32,925 cycles 的实测收益，但不是永远有效的万能开关。** 后期已有合适布局的版本再次启用，可能周期和 State 地址均不变。
- **DT 清零需要生产者直接产生正确布局。** 只删源码拼接，旧的 strided 权重切片仍可能在 lowering 时重新生成 DT；最终用连续的 tap 系数平面消除了这部分工作。原权重不被修改，缓存跟踪 Tensor 版本，运行中变更卷积权重会失效重建。

该阶段首次权重准备另测为约 **952.6 μs 主机墙钟时间**，后续权重不变时复用。这不是 kernel cycles；没有版本计数、无法安全缓存的输入仍需重新准备，不能把热态 kernel 延迟作为冷启动端到端延迟。[DT 清零与缓存语义](torch_zeus/codex_work/gdn_tp4_bs8_opt_20261126/DT清零优化报告_TP4_BS8_512K_20261127.md)

### 3.2 缩短生命周期和控制开销：80,149 → 74,957

| 优化项 | 具体改动 | 作用 | 效果（cycles 变动） | 本步性能倍数 |
| --- | --- | --- | ---: | ---: |
| 提前发布下一组输入 | 当前组首行 State 完成后发布下一组 QKV/Z/gates，复用已有屏障 | 缩短预投影结果的 SRAM 存活时间，改善复用等待 | **80,149 → 77,789，−2,360** | **1.0303×** |
| 缩小行内同步 | 取消组内第二行多余入口屏障，保留跨核数据发布所需屏障 | 降低等待，保留重复 slot 的更新顺序 | **77,789 → 77,684，−105** | **1.0014×** |
| 删除未消费的 recurrent scratch 写回 | 直接在 SRAM 消费 BF16 rounded，省去没有后续读点的临时 ST | 每核少 8 条有效 ST、8,192 B DMA；完整 State/history 仍写回 | **77,684 → 77,239，−445** | **1.0058×** |
| 合并连续 QKV 发布 ST | 合并 core1 源、目标均连续的两段 QKV | 少 4 条 ST、20 条 CT，无需新增拼接 DT | **77,239 → 77,188，−51** | **1.0007×** |
| 压缩 slot 范围判断 | 等价 unsigned 范围检查替代 int32 非负和上界双检查，保留边界路径 | 减少比较、分支和关联控制 | **77,188 → 74,957，−2,231** | **1.0298×** |

验收：[提前发布](torch_zeus/codex_work/gdn_tp4_bs8_opt_20261126/pe2_production_v1/accepted_performance.json) · [行内同步](torch_zeus/codex_work/gdn_tp4_pe_zero_plan_20261127/production_v1/accepted_performance.json) · [删除死写回](torch_zeus/codex_work/gdn_tp4_pe_zero_plan_20261127/production_v2/accepted_performance.json) · [QKV ST 合并](torch_zeus/codex_work/gdn_tp4_pe_zero_plan_20261127/p16_merge_publish_v1/accepted_performance.json) · [74,957 生产版](torch_zeus/codex_work/gdn_tp4_pe_zero_plan_20261127/production_v3/accepted_performance.json)

这里的有效“指令删除”都有消费者和边界语义证明。相反，PolarSight 中重复出现的 BR/CT 配置只是候选线索，不能仅因同一路径上数值相同就删掉；跨分支、隐式状态和 mailbox 仍需核对。[阶段周报与指令证据](torch_zeus/codex_work/工作周报_20261123-20261127_GDN优化与模型验证.md)

### 3.3 PE 映射、真实操作数预取与组间流水：74,957 → 71,365

| 优化项 | 具体改动 | 作用 | 效果（cycles 变动） | 本步性能倍数 |
| --- | --- | --- | ---: | ---: |
| PE 映射组合 | 两行输入使用 `KC, MTw=2, MTk=4, MTc=16`，输出使用默认映射 | 首个输入 PE 3,470→2,254，末输出 PE 718→630 cycles | **74,957 → 73,653，−1,304** | **1.0177×** |
| 合并 QKV 读取及选择性尾部 4VP | 后三组一次读取两行 QKV，输出尾部乘法/转换按依赖选择 4VP | 三处组尾空档由各 826 缩到 778 | **73,653 → 73,531，−122** | **1.0017×** |
| 合并 slot 分支 | 有效更新和无效输出共用 if/else | 减少 CT 与 LD/ST mailbox | **73,531 → 73,512，−19** | **1.0003×** |
| 提前准备 gamma | 首个输入投影期间准备后续 Norm 权重 | 让真实消费者的操作数提前就绪 | **73,512 → 73,479，−33** | **1.0004×** |
| beta 加载重排 | 首组先发下一组输入 PE，再读本组 beta | 改善 PE/VP 发射交接 | **73,479 → 73,426，−53** | **1.0007×** |
| 卷积历史预取与组间流水 | 当前行历史更新后预读下一行 tap；调整发布与输出 PE 位置 | 保留重复 slot 顺序，将跨行准备与当前工作重叠 | **73,426 → 73,197，−229** | **1.0031×** |
| 卷积加法选 2VP | 三处加法 4VP→2VP，较大乘法仍用 4VP | 降低短任务拆分和配置成本 | **73,197 → 73,135，−62** | **1.0008×** |
| 复用 gate 常量 | 每核提前读取一次 dt、aexp，四组发布复用 | 避免重复常量准备 | **73,135 → 73,008，−127** | **1.0017×** |
| 输出 PE 与末组 VP 重叠 | 第 5–6 行 gated 输出就绪后先发其输出投影，VP 继续处理第 7–8 行；提前 slot 索引 | 将末尾串行投影移入现有 VP 窗口 | **73,008 → 71,814，−1,194** | **1.0166×** |
| 首行 BF16 tap 预取与末组检查合并 | 首个 PE 期间预取首行 2 KiB 历史；最后两行均有效时共用 slot 检查 | 减少首行操作数等待与末组控制交接 | **71,814 → 71,365，−449** | **1.0063×** |
| 选择行的短操作 4VP | 只对行索引 5、7 的两次输出 Norm 乘法启用 4VP | 普通整核持平，慢核 State 空泡 8,098→7,986 | **71,365 → 71,365，0** | **1.0000×** |

证据：[PE 映射](torch_zeus/codex_work/gdn_tp4_pe_zero_plan_20261127/GDN_BS8_P21_PE映射与VP合批.md) · [QKV/尾部4VP](torch_zeus/codex_work/gdn_tp4_pe_zero_plan_20261127/GDN_BS8_P22_State_VP空档.md) · [73,512](torch_zeus/codex_work/gdn_tp4_bs8_state_math_20261203/deployed_checked/accepted_performance.json) · [gamma](torch_zeus/codex_work/gdn_tp4_bs8_vp_prefill_20261204/deployed_checked/accepted_performance.json) · [历史预取](torch_zeus/codex_work/gdn_tp4_bs8_vp_z_prefill_20261204/handoff_deployed_checked/accepted_performance.json) · [73,008](torch_zeus/codex_work/gdn_tp4_bs8_vp_z_prefill_20261204/firstgate_deployed_checked/accepted_performance.json) · [输出PE流水](torch_zeus/codex_work/gdn_tp4_bs8_vp_z_prefill_20261204/VP预取与PE输出流水_20261207.md) · [首行预取](torch_zeus/codex_work/gdn_tp4_bs8_vp_z_prefill_20261204/VP操作数预取与末组同步_20261207.md) · [选择性4VP](torch_zeus/codex_work/gdn_tp4_bs8_vp_z_prefill_20261204/GDN全4VP与分组4VP对照_20261207.md)

**这里“VP fill/预取”指提前准备后续消费者确实使用的数据，不指清零。** 首行 2 KiB BF16 历史 LD 在 977–1,160 执行，落在首个输入 PE 的 868–3,122 窗口内，重叠 183 cycles。跨行历史预取则必须在当前行更新该 slot 的历史之后，否则遇到相同 slot 会读到旧值。

PE 的忙区间缩短也不等于整核同比例缩短：上述映射使 PE 并集约少 5.3K，但部分 PE 本来就被 State VP 覆盖，所以整核净省 1,304。PE 看起来空白很多，也可能是在等待必需的 State 结果，而非存在同量可删除指令。

### 3.4 七万级内继续压缩：71,365 → 70,542

| 优化项 | 具体改动 | 作用 | 效果（cycles 变动） | 本步性能倍数 |
| --- | --- | --- | ---: | ---: |
| 跨 head 延后输出缩放 | 暂存首对 head 的归约结果，后面集中发射短向量缩放 | 整核更快，但空泡恶化，属于阶段取舍 | **71,365 → 71,100，−265** | **1.0037×** |
| 最后 State 分块写回与 PE 重叠 | 最后一个 head 的 64 KiB State 拆为屏障前 32 KiB、最后输出 PE 期间 32 KiB；剩余 State ST 在输出 ST 前入队 | 提前发布最终 Z，避免输出 ST 等 PE 时堵住 State 写回 | **71,100 → 70,642，−458** | **1.0065×** |
| 恢复较低空泡的缩放位置，并融合 BF16 端点 | 每个 head 的缩放与原 BF16 转换合并，直接汇入 BF16 SRAM；BS8 输出末段短操作选 1VP，大块 State 仍4VP | 减少短任务和配置指令，保留数值舍入与末段写回重叠 | **70,642 → 70,542，−100** | **1.0014×** |

第一项曾被按整核速度采用，现已被最后一项的组合排程替代；不能把它写成当前仍保留的独立优化。当前保留的是 **packed 基础、有效预取/流水、选择性并行、大块 State 4VP、缩放/BF16 融合、末段分块写回**。[71,100阶段](torch_zeus/codex_work/gdn_tp4_context_bs_matrix_20261208/GDN_TP4_多BS六档上下文优化报告_20261208.md) · [32+32KiB重叠](torch_zeus/codex_work/gdn_tp4_vp_pe_20261209/analysis.html) · [最终采用与低空泡对照](torch_zeus/codex_work/gdn_tp4_vp_restore_20261209/analysis.html)

最后写回的原生时序证据是：71,100-cycle 基线的慢核末输出 PE 为 **70,113–70,743**；分块后为 **69,655–70,285**，启动提前 458 cycles，PE 时长仍为 630。第二半 State ST 为 **69,450–70,248**，与该 PE 重叠 **593 cycles**。State 总字节未少，每核 State ST 从 32 增到 33，收益来自排程而不是省掉持久化。[逐指令对照](torch_zeus/codex_work/gdn_tp4_vp_pe_20261209/analysis.json)

## 4. 哪些尝试无效，为什么没有采用

不同表行属于不同阶段，各自应对比当时基线；不能把所有候选周期直接排名后推算单项贡献。编译或精度失败没有有效性能值。

### 4.1 布局和 DT：源码看似少搬运，实际可能多搬运

| 尝试 | 实测或诊断 | 未采用原因 |
| --- | --- | --- |
| 仅删除 tap 拼接，仍切片旧权重 slab | 81,698→82,076；每核仍有28条数据DT | lowering 重新物化了旧权重布局，源码无拼接不等于二进制无DT |
| 直接逐 tap 读取 canonical 权重 | DT降到4，但整核165,754 | strided读取被拆成大量细碎LD，省DT未覆盖新增加载/配置 |
| 运行期 one-hot/VP选择固定权重 | 可做到DT=0，但119,888；保持BF16系数后仍93,892 | 每步重复计算固定布局，慢于80,149的缓存方案 |
| 把卷积四tap改为共享窗口乘法＋归约 | 77,239→82,283；有效VP970→778，但新增DT | 构造窗口的复制成本大于指令缩减收益 |
| 两个head连续拼接后统一输出归约 | 近期候选150,794 | SRAM拼接实际产生DT，不能假设 `sram_update_subview` 一定零成本 |
| 两head合并估计、delta和更新 | 展平修复后先遇到607,344 B超过523,264 B可用SRAM；改为可运行表达后1,041,259 | 广播、布局物化和中间缓冲显著放大，未得到预期共享收益 |

证据：[DT清零消融](torch_zeus/codex_work/gdn_tp4_bs8_opt_20261126/DT清零优化报告_TP4_BS8_512K_20261127.md) · [卷积语义归约](torch_zeus/codex_work/工作周报_20261123-20261127_GDN优化与模型验证.md) · [近期合并实验](torch_zeus/codex_work/gdn_tp4_vp_restore_20261209/experiments.csv)

### 4.2 预取和双缓冲：提前一笔 LD 可能把等待转移到另一笔

| 尝试 | 实测或诊断 | 未采用原因 |
| --- | --- | --- |
| 将下一组64KiB State LD提前到更新前 | 目标LD提前799，但首笔State LD晚865，另一个head LD晚1,563；73,531→82,929 | 新数据和旧数据生命周期重叠，改变SRAM分配并把依赖等待转移 |
| 单head沿V细分4/8KiB | 某轮8KiB为135,637，4KiB为179,848 | 实现边搬边算，但DMA命令、CT和同步大幅增加 |
| 在71,365基线上把第三个head分4/8块 | 114,040 / 136,878，空泡24,454 / 30,443 | 更早开始局部VP，没有缩短完整路径 |
| 首行预取两个完整State head | 531,776 B超过523,264 B可用SRAM | 当前工作集和长生命周期中间量容不下；不能取消容量校验 |
| 首行预取一个完整State head | 92,998；移到发布后仍88,483 | 可运行但排程退化，不是没有真实预取，而是收益未覆盖后续成本 |
| 更多行的卷积乘积提前到PE期间 | 某候选与PE确有259 cycles重叠，整核77,068 | FP32中间量跨行驻留增加压力，局部重叠没有转化为整核收益 |
| 跨行延后Norm并预取真实Z | 自身对照71,387→70,668；分两笔LD窗口执行为71,106 | 确有候选内部收益，但仍慢于70,542，未覆盖生产版 |

证据：[State定点依赖](torch_zeus/codex_work/gdn_tp4_pe_zero_plan_20261127/GDN_BS8_P26_State定点依赖与组尾同步.md) · [分块与架构模型](torch_zeus/codex_work/gdn_tp4_bs8_vp_z_prefill_20261204/GDN_BS8_行内解耦优化计划_20261207.md) · [近期完整记录](torch_zeus/codex_work/gdn_tp4_vp_restore_20261209/analysis.html)

### 4.3 4VP与语义融合：物理指令和下游等待才决定收益

| 尝试 | 实测或诊断 | 未采用原因 |
| --- | --- | --- |
| 所有短操作都强制4VP | 历史组合75,864 / 7,279慢核空泡，对照71,365 | 空白减少，但拆分后的VP/CT配置与执行区间变长 |
| 将大State的4VP降为2VP | 同一71,365基线对照为99,190 | 大矩阵实际依赖四路吞吐，不能全局使用同一种VP宽度 |
| delta全部改4VP | 71,100→71,367；空泡10,121→9,923 | 空泡少198，整核反而多267 |
| 两行完整输出尾部合批 | 84,998 / 86,620，或近期85,888 / 85,955 | 增加scratch写后重读、长生命周期和同步；不同阶段均未胜出 |
| 预先批量算gate或更多初始操作数 | 近期gate4为77,389，更多操作数提前为90,917 | 不能仅凭“与PE并行”认定收益，后续排程被拉长 |
| 原位更新或改写State算式 | 某些写法生成完全相同指令与周期；`d·(S q)+δ·(k q)`版本为100,102 | 原生估计/输出已融合MUL0+ACC，更新已融合MUL0+SUM1；源码合并不一定继续减少命令 |
| 将query缩放提前到归一化内部 | 一版首步输出relative L2约6.489，超过0.03 | 精度失败，不采用、不报告有效加速 |
| 共享query缩放但保持整块输出转换 | 当前表达被exact 4VP split legality拒绝 | 归约结果和物理lane/输出布局不兼容，未关闭校验强行运行 |

证据：[历史4VP对照](torch_zeus/codex_work/gdn_tp4_bs8_vp_z_prefill_20261204/GDN全4VP与分组4VP对照_20261207.md) · [较新语义实验](torch_zeus/codex_work/gdn_tp4_vp_pe_20261209/experiments.csv) · [归约布局和融合限制](torch_zeus/codex_work/gdn_tp4_vp_restore_20261209/experiments.csv)

### 4.4 同步、Bank与核心分工：减少屏障不等于消除真实依赖

| 尝试 | 实测或诊断 | 未采用原因 |
| --- | --- | --- |
| 缩小组尾同步为选择性token | 某版本CPU输出relative L2=2.4468>0.03；其他版本跨块/指针anchor无法合法lowering | 必须保证跨核发布可见，不能删校验或忽略输出错误 |
| 双核启动错开500 cycles | 旧版三处778-cycle组尾仍存在 | 改相位没有缩短这些局部依赖，不能直接认定假共享已解决 |
| 任意换SRAM区域或加padding | 后期已有padding开关的对照周期、State地址均不变；其他换区把等待转移 | 64KiB连续数据覆盖全部128个Bank，仅移动起点不等于获得互斥Bank集合 |
| 按各核心消费的Q/K/V/Z/gate重新准备输入权重 | 保留屏障71,515；去部分发布屏障91,141，另一组合91,206 | 正确但更慢，还引入额外权重缓存；保留作实验，不进入生产 |
| 交换head ST顺序或只减少CT | 某轮CT少82，但77,239→87,435 | 静态/动态指令少并不代表关键路径短 |
| 独立FIFO、额外LD的命令级敏感性模型 | 零改动校准可复现71,365；所测假设仍71,365 | 仍有旧VP读依赖和指令呈现限制；它是反事实模型，非新增硬件上的真实运行，也不证明硬件永远无益 |

证据：[同步/启动错峰](torch_zeus/codex_work/gdn_tp4_bs8_group_tail_20261203/plan.md) · [依赖及FIFO模型边界](torch_zeus/codex_work/gdn_tp4_bs8_vp_z_prefill_20261204/GDN_BS8_行内解耦优化计划_20261207.md) · [核心分工实验](torch_zeus/codex_work/gdn_tp4_vp_restore_20261209/analysis.html)

## 5. VP 空泡为什么曾低于8K，后来又到10K

首先统一指标：后期 State 空泡以源码确认的 State ST 为锚点，从首笔 ST 开始前1,700 cycles到最后一笔ST完成，对四路VP有效数据指令取区间并集，剩下的是四路同时空闲；纯MAIL单列。它与原生Viewer整核首末VP之间的“内部空闲”不是同一窗口。

早期bank padding让整核VP内部空闲 **52,339→24,289**，确实下降约53.59%，但不能据此声称后期State窗口的减半目标已达成。后期的轨迹如下：

| 版本/目的 | 整核cycles | Core0 State空泡 | Core1 State空泡 | 解释 |
| --- | ---: | ---: | ---: | --- |
| P22组间流水阶段 | 73,531 | 11,022 | 10,181 | 曾用于提出“空泡减半”目标 |
| 跨行历史预取后 | 73,197 | 9,716 | 8,808 | 实际操作数和发布重排有效 |
| gate常量复用后 | 73,008 | 9,580 | 8,752 | 继续降低交接开销 |
| 首行预取/末组检查/选择性4VP | 71,365 | 8,966 | **7,986** | 历史低于8K的记录真实有效 |
| 跨head延后缩放 | 71,100 | 11,014 | 10,121 | 整核省265，慢核空泡多2,135；是明确取舍 |
| 保留延后缩放＋末段分块写回 | 70,642 | 11,592 | 10,564 | 最后State写回窗口延长；共同窗口中的VP空泡未改善 |
| **当前采用组合** | **70,542** | **9,965** | **8,985** | 恢复较低空泡的缩放位置并融合转换，保留写回重叠 |
| 低空泡4VP组合，保留对照 | 72,991 | 9,204 | **7,888** | 保留32+32KiB写回，但比当前生产慢2,449；两核并非都低于8K |

历史7,986版在相同条件下已重新跑出 **71,365 / 7,986**，不是误记。简单叠加末段写回为 **71,187 / 8,709**，没有得到68K。当前低空泡组合虽然达到7,888，整核却为72,991。[恢复与组合的真实测试](torch_zeus/codex_work/gdn_tp4_vp_restore_20261209/analysis.json)

这不是统计上的矛盾。以70,642版与低空泡组合比较：

- 慢核State窗口长度 **64,776→66,933**，变长2,157；VP忙区间并集 **54,212→59,045**，增加4,833。
- 空泡因此少2,676，但完整模块反而多2,349。
- 有效VP **958→1,174**，CT **6,327→6,813**；DMA总字节、33笔State ST和DT=0都没变。

**空泡是“没有执行”的时间；用更多、更慢或更多配置的VP指令占住它，也能让空泡下降，但不会自动让最终结果更早完成。** 所以不能用 `70,642−(10,564−7,888)` 推算性能。

当前70,542版对70,642版则同时改进：有效VP **958→926**、CT **6,327→6,211**；慢核空泡 **10,564→8,985**。共同窗口 `[5,472,70,147)` 内，空泡 **10,463→8,985**，真实减少1,478，并不只是把窗口末端缩短。完整模块净省100 cycles，因为这些变化与在途LD/ST/PE和其他交接重叠，不能要求空泡减少量等于总周期减少量。[共同窗口统计](torch_zeus/codex_work/gdn_tp4_vp_restore_20261209/analysis.json)

## 6. 还遗留哪些问题

### 6.1 当前生产版没有实现VP空泡低于8K或68K整核

当前普通BS8最优采用版是 **70,542 cycles / 慢核8,985空泡**。低空泡对照可到7,888，但整核72,991。68,000、此前再省5K/10K和State空泡减半目标均未在当前生产版实现；不能把候选的空泡和采用版的周期拼成一个结果。

当前慢核State窗口为 `[5,472,70,147)`，主要等待位置如下：

| 空档结束后的下一项VP工作 | 窗口数 | 空泡合计cycles |
| --- | ---: | ---: |
| 下一行卷积首tap | 6 | **2,558** |
| 输出归约后的缩放/BF16端点 | 32 | **1,280** |
| State窗口末尾 | 1 | **1,097** |
| PWLF激活 | 15 | 592 |
| `beta × (value − estimate)` | 16 | 560 |
| gate softplus链 | 6 | 504 |
| 其他转换、Norm和更新交接 | — | 2,394 |
| **合计** | — | **8,985** |

以上按“下一位消费者”定位，**不是根因分类，也不是可直接回收的周期预算**。应继续沿PC、源码、mailbox和缓冲生命周期追踪。[当前逐空档明细](torch_zeus/codex_work/gdn_tp4_vp_restore_20261209/production_b8_t524288/gap_audit.json)

### 6.2 SRAM复用和ST→LD依赖仍在

BS8每步处理64个128×128的FP32 State矩阵。完整读改写至少约 **8MiB/rank**，两核各约4MiB逻辑State流量；单核SRAM不能同时驻留全部State、投影和所有中间结果。

现有证据已确认部分下一组LD目标与旧VP读取区域重叠，必须等旧消费者释放。把某一笔LD换区或提前，可能使另一笔LD/ST等待更长。没有逐Bank请求/grant数据时，不能把这些等待全部判为Bank冲突、寄存器spill或带宽打满，更不能宣称达到硬件极限。

### 6.3 跨核同步粒度与编译器布局仍有限制

精确ST发布、token消费者跨基本块、带偏移reshape、紧凑Tree-C结果的物理归属、三维广播和exact4VP拆分仍是若干方案的实际障碍。已有可运行失败和具体诊断，不应停留在“理论上双缓冲/FIFO一定会快”。后续若修改编译器，需要独立的布局、别名和同步证明，不能关闭门禁。

### 6.4 DT清零不等于没有数据搬运

当前为零的是 **DT单元的数据布局转换**；State仍通过LD/ST完成加载与持久写回。`VP_DTSR`属于VP指令，不能因名称含DT就当成DT引擎搬运。

大块State估计和输出归约已能生成 `MUL0+ACC`，更新已有 `MUL0+SUM1`。继续语义融合要消除真实物化、参数配置或交接，不能只把源码多行改为一行。32次归约尾部交接仍值得研究，但能否保持原BF16边界、紧凑结果布局和四路合法性，是下一步的验证重点。

### 6.5 模块收益尚未全部转化为新的整模型Graph实测

最新单层70,542折算24层为 **4,232.52 μs**。原Decode报告BS8实际Graph中GDN累计为 **78,026.22 μs**，两者比值18.43×；这个比值与前述模块首末阶段比18.17×的分母、分子范围不同。

**当前值仍是单层实测×24，不是新的24层Graph回放结果。** 实际上层路由、全部24层的布局生命周期、冷态权重准备、独立Norm、通信和模型精度仍需在整模型正确性参考齐备后验证。模块支持更长历史也不表示原Graph的KV容量/调度失败已解决。[最新Decode统计与范围](torch_zeus/codex_work/gdn_decode_report_20261210/report.html)

## 7. 正确性、复测和可追溯材料

采用标准始终同时检查：

1. 调用实际生产公开入口，记录源文件、编译产物和工具链哈希，确认上层确实会调用到采用代码。
2. 对CPU参考检查输出、完整卷积历史、完整FP32 State；未触及slot要求逐位不变。沿用已有 `atol=rtol=0.03`，并增加相对L2≤0.03及活动行/slot检查，未靠放宽误差取收益。
3. 对声称保持数值的改动，额外用 `torch.equal` 对比新旧实际结果；这与“CPU浮点结果逐位相等”是两回事。
4. 两核均有启动、cycles和完成记录，所有失败计数及截断为0，`ended=1`、`drain_stalled=0`、`queues_pending=0`、`mailbox_empty=1`。
5. 覆盖普通、重复、无效、全同slot、多步慢衰减和运行中修改卷积权重，检查默认启动配置；保留其他batch和已有接口。

2026-12-10按默认生产配置重测BS1/2/4/6/8、六档历史共30组合，每组两步，共 **300项CPU检查、300项新旧逐位检查、120项单核完成门禁、756项活动行/slot误差检查**通过。这里是全矩阵合计，不能全部记为BS8；BS8六档子集为60项CPU比较、60项新旧逐位比较和24项单核门禁，均为70,542 cycles。[本次验收](torch_zeus/codex_work/gdn_decode_report_20261210/validation.json) · [30组CSV](torch_zeus/codex_work/gdn_decode_report_20261210/gdn_decode_statistics.csv)

历史数据来源也已区分：

- 最初“512K”基线使用固定随机非零压缩State，只是场景标签，没有执行512K prefill，不能当成长历史正确性证明。
- 后期使用冻结合成权重和周期hidden，在CPU实际逐token递推形成8,192至261,120的检查点，并继续递推到524,288；不是只修改标签。它仍不是自然语言和真实模型checkpoint的全模型prefill。[512K检查点生成](torch_zeus/codex_work/gdn_tp4_vp_restore_20261209/extend_512k.py) · [fixture清单](torch_zeus/codex_work/gdn_tp4_vp_restore_20261209/fixtures/manifest.json)

当前生产源码是 [sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py](torch_zeus/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py)，SHA256：

```text
9f2ba00b77bd829724f2a5049a536eac5589fa80557fdaf108d498b61ec514fd
```

近期只在该GDN生产文件中采用改动，三个公开入口名称、参数和默认值保持一致。本文整理没有新增生产代码、没有提交或推送Git；生成物留在本地`codex_work`。

PolarSight分析使用与实际zbin匹配的PC/opcode和原生CycleSim区间。原生/统一Viewer已补充PE形状、计算量、供数理论值、重叠/独占、VP类型/模块、汇编/源码和mailbox说明，并实际刷新与悬停验证；最新入口的L2未归属访问为0。[统一Viewer：基线/采用版/7,888空泡对照](torch_zeus/codex_work/gdn_tp4_vp_restore_20261209/polarsight/viewer.html) · [浏览器验收](torch_zeus/codex_work/gdn_tp4_vp_restore_20261209/viewer_validation.json)

## 8. 后续优化的取舍

BS8应优先研究 **2,558-cycle卷积首tap交接、32次归约尾部交接和State写回生命周期**，以真实依赖和完整模块耗时筛选候选。保留当前32+32KiB写回重叠；任何更激进预取都要检查是否延长其他缓冲存活、引入DT或增加LD/ST。继续单纯扫描VP数量、移动一条LD或填满白色区域，近期已显示收益很小。

若按下一阶段投入产出排序，BS6、BS2值得优先做专项：最新生产分别为54,793、22,341 cycles，尚未采用本轮BS8的全部专项融合与写回安排。BS6较慢核State空泡约9,139，BS2约2,874；BS1约1,163，重点是固定交接和末尾写回。这些仍是待验证空间，不预先承诺可直接减少同量cycles。[各batch原生定位](torch_zeus/codex_work/gdn_tp4_vp_restore_20261209/batch_opportunity_20261210.json)

这次优化的主要经验是：**先让持久布局和生产者输出匹配消费者，消除结构性搬运与分阶段成本；再按真实依赖安排PE/VP/LD/ST重叠；最后才做短指令和控制压缩。完整模块更快、状态完整且正确，是采用依据。**

## 9. 提供给同事的 BS8 性能复现环境与操作方法

追加日期：2026-12-10。以下命令面向共享服务器上的现有环境，只运行 **GDN 模块、TP4 本地 shard、BS8、512K 历史检查点**。CPU 主机执行本地 C++ CycleSim，不需要 CUDA、Relay、VCS 或整模型测试。

### 9.1 先明确复现哪一版

本文第1—8节中的“当前采用版”指 `torch_zeus-master` 工作区内的手动 PE 映射版。随后合入 `../tmp/torch_zeus` 时，保留了目标分支已有的自动 PE 映射改动，形成了另一份已验收版本。两者不能混称为同一个结果。

| 复现对象 | 实际模型源码根目录 | PE 映射 | Core0 cycles | Core1 cycles | 单步 GDN cycles | 单步时间，400MHz |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| A：本地优化采用版 | `/DATA210/Application/zhangd/torch_zeus-master` | 手动映射 | 70,433 | 70,542 | **70,542** | **176.355 μs** |
| B：已合入同事分支版 | `/DATA210/Application/zhangd/tmp/torch_zeus` | 自动映射 | 71,649 | 71,758 | **71,758** | **179.395 μs** |

两份记录使用同一512K fixture、同一冻结编译器和CycleSim，连续两步均得到表中周期。每份两步测试通过 **10项CPU比较、4项单核完成门禁**；这些数量不代表28场景整体验收的全部检查数。B比A多1,216 cycles，约1.72%，不能把A的70,542写成B提交的实测结果。

- A的GDN源码SHA256：`9f2ba00b77bd829724f2a5049a536eac5589fa80557fdaf108d498b61ec514fd`。
- B的GDN源码SHA256：`86926eb94abfb10cc0f543ac1d7448be3a244a622854775aa0467958e80b9940`。
- B的当前commit：`4ec036c61dc285d4b139d840c795eebefebfcd66`，分支 `lcxx/qwen3.5-9b-kernel-optimization-tp4`，Author为 `zhangd <zhangd@bjxx.tech>`，**尚未push**。此前的`26b250309`已因修改Author而被此commit替代，代码树不变。
- 对照原始证据：[A的实测周期](torch_zeus/codex_work/gdn_git_merge_20261210/source_current_b8_512k/accepted_performance.json)、[A的运行环境](torch_zeus/codex_work/gdn_git_merge_20261210/source_current_b8_512k/run_receipt.json)、[B的实测周期](torch_zeus/codex_work/gdn_git_merge_20261210/installed_b8_t524288/accepted_performance.json)、[B的运行环境](torch_zeus/codex_work/gdn_git_merge_20261210/installed_b8_t524288/run_receipt.json)。

测量范围仍是单TP rank的一次完整GDN融合launch：输入投影、卷积、FP32 State更新、输出Norm/gate、输出投影。取 `max(core0, core1)`；不含上游TP all-reduce、独立pre-Norm、主机打包/首次状态恢复，也不是整模型Decode实测。

### 9.2 三个代码仓库、目标分支与 Python 环境的完整路径

| 依赖 | 完整路径 | 本次核对的版本或用途 |
| --- | --- | --- |
| Torch-Zeus主工作区 | `/DATA210/Application/zhangd/torch_zeus-master` | HEAD `450081a093e0dca243e7cca7db251564503a82ed`；分支 `zd-qwen3.5-9b-kernel-optimization`；提供A源码、原生runtime、扩展、测试工具和数据 |
| 合入后的Torch-Zeus仓库 | `/DATA210/Application/zhangd/tmp/torch_zeus` | HEAD `4ec036c61dc285d4b139d840c795eebefebfcd66`；提供B源码 |
| triton_shared源码 | `/DATA210/Application/zhangd/triton_shared` | HEAD `bc56b6a71e16c846c131c2bc76b21eebfd2231e6`，分支 `master`；包含后端Python扩展和仿真支持文件 |
| triton_qmnpu源码 | `/DATA210/Application/zhangd/triton_qmnpu` | HEAD `0fdbed5902308ddffc69097722beceb073d31a15`，分支 `master`；提供Triton Python前端和`libtriton.so` |
| 本次计时所用编译器源码快照 | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_tp4_latest_compiler_fix_20261123/compiler_source` | 冻结的triton_shared插件源码；不是直接使用上面主目录的最新编译结果 |
| 冻结编译构建目录 | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_tp4_latest_compiler_fix_20261123/build` | `CMAKE_HOME_DIRECTORY`指向`triton_qmnpu`，`TRITON_PLUGIN_DIRS`指向上述`compiler_source` |
| 环境激活脚本 | `/DATA210/Application/zhangd/torch_zeus-master/tools/activate_torch_zeus_vcs.sh` | 由测试launcher自动source；文件名带vcs不表示本次使用VCS |
| 测试使用的Python入口 | `/DATA210/Application/zhangd/torch_zeus-master/.venv/torch_zeus_vcs/bin/python` | Python **3.13.12**，PyTorch **2.10.0+cpu**，Triton **3.6.0** |
| Python真实解释器 | `/DATA210/Application/liumx/miniconda3/envs/torch_zeus/bin/python3.13` | 上述Python入口解析后的真实路径 |
| Python基础环境 | `/DATA210/Application/liumx/miniconda3/envs/torch_zeus` | 提供CPU版PyTorch及Python依赖 |
| Triton Python目录 | `/DATA210/Application/zhangd/triton_qmnpu/python` | 激活脚本会加入`PYTHONPATH` |
| 当前加载的后端语言实现 | `/DATA210/Application/zhangd/triton_shared/backend/language.py` | `triton_qmnpu/python/triton/backends/triton_shared/language.py`解析到这里 |
| JIT适配代码 | `/DATA210/Application/zhangd/torch_zeus-master/torch_zeus/python/zecc_jit/__init__.py` | 必须使用这份支持per-launch编译选项的实现 |
| 本地仿真管理代码 | `/DATA210/Application/zhangd/torch_zeus-master/zeus_sim_run` | `SharedSimDaemon(device_count=1)`管理一个die、两个core |
| PS1拓扑文件 | `/DATA210/Application/zhangd/torch_zeus-master/zeus_sim_run/topologies/zeus3_ps1_topology.json` | 以下复现命令显式选择该拓扑 |

主机实测环境为 **Ubuntu 20.04.6 LTS / x86_64 / glibc 2.31**。本次核对时`triton_shared`和`triton_qmnpu`的已跟踪源码均干净；`torch_zeus-master`包含大量本地修改，**仅checkout其HEAD不能恢复A版优化代码或全部测试依赖**，必须同时核对GDN源码与冻结二进制哈希。完整Python加载路径和前端哈希见 [Python环境记录](torch_zeus/codex_work/gdn_git_merge_20261210/reproduction_python_environment.json)。

测试B时，只把模型/相关Python源码切到目标仓库，原生C++ runtime和扩展仍固定使用`torch_zeus-master`的已构建产物；它与“在目标仓库重新构建整套后端”的环境不是同一口径。

### 9.3 实际执行的二进制及校验值

下列路径均已与验收记录逐项核对。要复现表中数字，应使用这组文件；仅使用名字相同的其他版本不能保证相同cycles。

| 组件 | 完整路径 |
| --- | --- |
| zeus-compiler | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_tp4_latest_compiler_fix_20261123/build/third_party/triton_shared/tools/zeus-compiler/zeus-compiler` |
| zecc | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_tp4_latest_compiler_fix_20261123/build/third_party/triton_shared/tools/zecc/zecc` |
| triton-shared-opt | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_tp4_latest_compiler_fix_20261123/build/third_party/triton_shared/tools/triton-shared-opt/triton-shared-opt` |
| 冻结CycleSim | `/DATA210/Application/zhangd/torch_zeus-gqa_qkv/out/cycle_replay/gqa_qkv_master_vs_optimized_20261022/full_all_operators_default/master/zeus3sim` |
| 仿真支持目录 | `/DATA210/Application/zhangd/triton_shared/sim_check/Zeus3FunctionalSimulator` |
| Runtime动态库 | `/DATA210/Application/zhangd/torch_zeus-master/runtime/build/libzert.so` |
| ZENL动态库 | `/DATA210/Application/zhangd/torch_zeus-master/zenl/build/libzenl.so` |
| torch_zeus原生扩展 | `/DATA210/Application/zhangd/torch_zeus-master/torch_zeus/_C.cpython-313-x86_64-linux-gnu.so` |
| sgl-kernel原生扩展 | `/DATA210/Application/zhangd/torch_zeus-master/sgl-kernel-zeus-triton/python/_C.cpython-313-x86_64-linux-gnu.so` |
| Triton原生前端 | `/DATA210/Application/zhangd/triton_qmnpu/python/triton/_C/libtriton.so` |

| 组件 | SHA256 |
| --- | --- |
| zeus-compiler | `29102d73750956d09f64698908b6a47b34d306266763767dbbb5fea55668f44e` |
| zecc | `2d83ebc68c675eddea8f928b99f9fb8a840981e75dfca96d1ca8176c1ae5e593` |
| triton-shared-opt | `e21194b25a6721a36eb41016169f64d5c615eebb481050e4b2e8aa8a3acfd590` |
| CycleSim | `058456aa408ef05231f34ba3e711db001daec037e6e1e0ffec5a8b25355789c7` |
| libzert.so | `bb9b43ac0be44a741ac7c5228d0141a4107f418f8d7402345084b6bfc9490cad` |
| libzenl.so | `ce58316cf79b521196fe36279e799148df58a9e289f57525694accbd3657701c` |
| torch_zeus原生扩展 | `27b40ddc71a9b334ab10ef7c6d60ea7f60f0ab8b8341f3a8dda7ffc4237a7807` |
| sgl-kernel原生扩展 | `deceb0264f86f6f1a3dbb8830dbd979bd99d55009775ffaa10c44d083b52207d` |
| JIT适配代码 | `4e0dd924b7f53e87cc76891793974903b5babb3b66e7b187283ced28e41787b8` |
| libtriton.so | `c456da329497e46192325d3b79341954f2dd0d1b556310d41a5553a7342d6053` |

原生runtime采用既有 `USE_REAL_RUNTIME=OFF` 的仿真构建。此处不要求同事重新执行`make rebuild`；重新编译或替换任一组件后，应重新测基线并记录新环境，不能继续沿用上述结果。`benchmark.py`会覆盖激活脚本设置的编译器路径，确保实际使用这套冻结工具。CycleSim路径中包含`gqa_qkv`只是二进制的归档目录名，本测试实际执行的算子仍是GDN。

### 9.4 测试脚本、CPU参考和fixture依赖的完整路径

| 文件或目录 | 完整路径 | 作用 |
| --- | --- | --- |
| 推荐shell入口 | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/run_cases.sh` | 激活环境、选择CycleSim、禁用CPU fallback、创建本地缓存和日志 |
| 模块测试脚本 | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/benchmark.py` | 冻结源码检查、读取CPU golden、打包权重/state、两步Decode及对拍 |
| 周期与完成门禁验收 | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/audit.py` | 检查CPU结果、两核完成、实际kernel和编译产物，输出`accepted_performance.json` |
| 源码冻结清单 | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/sources.json` | `current`对应A，`merged_auto`对应B；记录相关Python源码哈希 |
| 本测试的fixture清单 | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/fixtures/manifest.json` | 解析上下文对应的fixture绝对路径及哈希 |
| 目标源码加载器 | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_tp4_merge_20261119/bootstrap.py` | 将A/B源码加载到同一冻结原生runtime，生成的overlay也在本地`codex_work` |
| 工具链/原生库冻结依据 | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_tp4_bs8_c512k_20261126/attempt2/run_receipt.json` | 测试启动时据此校验编译器、仿真器和原生库 |
| CPU参考实现 | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_tp4_bs8_c512k_20261126/cpu_reference.py` | 多步、其他batch或特殊slot测试时重新计算CPU预期值 |
| 完成日志解析器 | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/skills/torch-zeus-cyclesim/scripts/summarize_qwen35_full_model.py` | `audit.py`只复用其中的cycles/gates解析规则，不启动整模型 |
| 512K检查点fixture | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_tp4_vp_restore_20261209/fixtures/context_524288.pt` | 约54.9MB，包含初始权重/state、后续两步hidden和CPU期望结果 |
| 历史hidden序列 | `/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_tp4_bs8_context_1k_128k_20261208/fixtures/history_inputs_cpu.pt` | 确定性的257-token周期输入；普通两步测试也会核对其哈希 |
| 主工作区的模型包 | `/DATA210/Application/zhangd/torch_zeus-master/sgl-kernel-zeus-triton/python/qw35_9b` | A版GDN及模型内Python依赖 |
| 合入仓库的模型包 | `/DATA210/Application/zhangd/tmp/torch_zeus/sgl-kernel-zeus-triton/python/qw35_9b` | B版GDN及模型内Python依赖 |
| 共用Python算子依赖 | 两仓库各自的`sgl-kernel-zeus-triton/python/common`目录，见下方完整路径 | 权重打包、tile选择等公共代码，不能只复制一个GDN `.py` |

两个common目录的完整路径分别为：

```text
/DATA210/Application/zhangd/torch_zeus-master/sgl-kernel-zeus-triton/python/common
/DATA210/Application/zhangd/tmp/torch_zeus/sgl-kernel-zeus-triton/python/common
```

512K fixture的SHA256为 `fc6bbb43f6594f4925626a96b915c4f833d45fd65c9a2c63f3aa7b3e6e4c5ed6`；历史hidden文件为 `89cb9689bb8e87d4cd40b63ae8953ff41a0303831ea2fefdbfd6101d659878a7`。fixture来自CPU实际逐token递推形成的524,288步压缩状态，是冻结合成输入的模块参考，不是真实模型全量prefill快照。普通两步复现直接读取已有CPU golden，不需要重新执行512K递推；特殊slot或六步测试会重新调用CPU参考。

这些测试依赖位于本地`codex_work`，**不包含在GDN生产commit内**。若向其他机器交付，应携带本节所列脚本、清单、fixture、运行库和冻结工具链，并调整脚本中的绝对路径；只clone生产仓库或只发`run_cases.sh`不能完整复现。共享服务器上按下面的现有绝对路径运行即可。

### 9.5 生产入口与调用方法

A的生产实现：

```text
/DATA210/Application/zhangd/torch_zeus-master/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py
```

B的生产实现：

```text
/DATA210/Application/zhangd/tmp/torch_zeus/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py
```

测试通过Python公开入口调用，链路为：

```text
from sgl_kernel_zeus_triton import qw35_9b as K
K.gdn_fused_tp4(...)
  -> sglang_gdn_fused_tp4_kernel[(2,)](...)
     -> packed_gdn_tp4_same_abi(...)
        -> BS8 packed调度
```

关键调用示意如下；实际完整参数准备已包含在`benchmark.py`，同事无需重写：

```python
wi = K.linear_bf16_gdn_in.pack(
    f['qkv_w'], f['z_w'], f['a_w'], f['b_w'],
    f['a_log'], f['dt_bias'], layout='balanced',
)
wo = K.rms_silu_gated_o_proj.pack(f['o_proj'], 128, core_num=2)
packed = K.prepare_gdn_tp4_state(f['conv_state'], f['state_pool']).to(device)
output = K.gdn_fused_tp4(
    hidden, wi, wo, conv_weight, norm_weight,
    packed.conv_state, packed.state, cache_indices,
)
```

| 主要张量 | BS8 / TP4的形状与dtype |
| --- | --- |
| hidden / output | `[8,4096]`，BF16 |
| conv_weight | `[2048,4]`，BF16；对外仍传标准权重，封装负责内部重排和缓存 |
| norm_weight | `[128]`，BF16 |
| conv_state | 逻辑形状`[13,2048,3]`，BF16；底层为packed tap平面 |
| state | `[13,8,128,128]`，FP32，VK布局 |
| cache_indices | `[8]`，INT32；普通场景为slot 1至8 |

这里必须区分“Python公开封装”和“底层JIT直接launch”：封装负责临时缓冲、卷积权重排列、batch编码与per-launch编译选项。不能只复制`sglang_gdn_fused_tp4_kernel`的旧直接launch参数就声称复现了BS8。尤其`GROUPED_GATE_IO`在新实现中用于batch分派，而不再只是布尔开关。

`--policy runtime-default`表示脚本将**全局**`ZEUS_COMPILER_EXTRA_FLAGS`置空；普通BS8入口仍会给自己的launch附加如下配置，不影响其他模块的全局配置：

```text
--preserve-vp-out-of-place
--inject-sync-verify-vp-out-of-place
--avoid-vp-inflight-reuse
--inject-sync-verify-reference-model
--enable-bank-conflict-padding
--incremental-inflight-replay=all
```

此外，脚本选择`ZEUS_QWEN35_GDN_PROJECTION=balanced`，关闭CPU fallback，并在真实调用前后同步设备、打印`MEASURE gdn_stepN BEGIN/END`。此模块测试不依赖SGLang框架，也不使用此前的`native_tp4_bridge.py`；测试通过不能据此认定上游SGLang的旧分阶段调用链已经接入融合入口。

### 9.6 可以直接复制执行的命令

运行账号需要能读取上述代码、fixture和动态库，并能执行编译器/Python/CycleSim；还需要对`codex_work/gdn_git_merge_20261210/`和`codex_work/.gdn_tmp/`有写权限。当前两个目录权限为755，其他账号通常不能直接写入，须先由目录所有者提供合适的输出目录权限；以下命令以具备这些权限的共享服务器账号为准，不会自动修改目录权限。

**A：复现主工作区手动映射版，预期70,542 cycles。** 每次使用新label，避免覆盖已验收记录。

```bash
cd /DATA210/Application/zhangd/torch_zeus-master/codex_work
export ZEUS_SIM_TOPOLOGY=/DATA210/Application/zhangd/torch_zeus-master/zeus_sim_run/topologies/zeus3_ps1_topology.json
gdn_manual_label="colleague_manual_bs8_512k_$(date +%Y%m%d_%H%M%S)"

bash /DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/run_cases.sh \
  --candidate current --production-root \
  --batch 8 --context 524288 --scene ordinary --steps 2 \
  --policy runtime-default "$gdn_manual_label"

/DATA210/Application/zhangd/torch_zeus-master/.venv/torch_zeus_vcs/bin/python \
  /DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/audit.py \
  --label "$gdn_manual_label"
```

**B：复现已合入仓库自动映射版，预期71,758 cycles。** `--model-root`显式指向真实目标仓库，避免误测本地候选源码副本。

```bash
cd /DATA210/Application/zhangd/torch_zeus-master/codex_work
export ZEUS_SIM_TOPOLOGY=/DATA210/Application/zhangd/torch_zeus-master/zeus_sim_run/topologies/zeus3_ps1_topology.json
gdn_auto_label="colleague_auto_bs8_512k_$(date +%Y%m%d_%H%M%S)"

bash /DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/run_cases.sh \
  --candidate merged_auto \
  --model-root /DATA210/Application/zhangd/tmp/torch_zeus \
  --batch 8 --context 524288 --scene ordinary --steps 2 \
  --policy runtime-default "$gdn_auto_label"

/DATA210/Application/zhangd/torch_zeus-master/.venv/torch_zeus_vcs/bin/python \
  /DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/audit.py \
  --label "$gdn_auto_label"
```

launcher已负责环境激活和编译器/仿真器覆盖，无需另外运行Relay服务。脚本将`TMPDIR/TMP/TEMP`设到 `/DATA210/Application/zhangd/torch_zeus-master/codex_work/.gdn_tmp`，不会把本次缓存、Unix socket和测试输出放到`/tmp`。

以任一实际label代替`<label>`，结果位置为：

```text
/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/<label>.log
/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/<label>/accepted_performance.json
/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/<label>/functional.json
/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/<label>/run_receipt.json
/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/<label>/loaded_modules.json
/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/<label>/trace/
/DATA210/Application/zhangd/torch_zeus-master/codex_work/gdn_git_merge_20261210/<label>/jit_dump/
```

缓存和编译dump原始位置分别是本测试目录下的`cache/<label>/`和`dump/<label>/`。`accepted_performance.json`由第二条验收命令生成；只有运行日志或`functional.json`还不足以判定性能验收通过。

### 9.7 如何判定同事复现成功

对照下面几项验收，不能只看某一核打印的cycles：

1. `functional.json`为`passed=true`，两步各比较output、conv、state，以及untouched conv/state；dtype和shape一致，未触及slot逐位不变，其他输出沿用`atol=rtol=0.03`与relative L2≤0.03。
2. `accepted_performance.json`为`passed=true`，`cpu_checks=10`、`core_gates=4`。两步实际kernel均为 **`sglang_gdn_fused_tp4_kernel`**，每步只有一次双核launch。
3. 两核均启动并正常完成；`dma_failed/dt_failed/vp_failed/pe_failed/lw_failed/desc_trunc`为0，且`ended=1`、`drain_stalled=0`、`queues_pending=0`、`mailbox_empty=1`、`desc_trunc_pi=0`。
4. A的两步各为`max(70433,70542)=70542`；B的两步各为`max(71649,71758)=71758`。`μs=cycles/400`，不要将程序运行的墙钟秒数当成硬件时间。
5. `run_receipt.json`里的`source_root`和`loaded_modules.json`确实指向所选A/B目录，GDN源码SHA256、fixture和工具链哈希与上表一致。trace中的两核`units.DT.commands`均为0。

本次B版本另有28场景整体交付验收：500项CPU比较、200项核完成门禁、1,296项活动行/slot精度检查以及50项候选到目标实际输出逐位比较通过，见 [合入验收](torch_zeus/codex_work/gdn_git_merge_20261210/delivery_validation.json) 与 [当前commit和性能汇总](torch_zeus/codex_work/gdn_git_merge_20261210/merge_summary.json)。同事只复现上面的BS8两步时，不应把这些整体验收数量写成自己的测试数量。

实际遇到过的复现阻断及处理：

- 报`bind: Operation not permitted`：本地CycleSim的Unix socket权限被执行沙箱禁止；应在允许本地Unix socket的普通终端或获授权环境运行同一脚本，不改成Relay/VCS冒充同一测试。
- 报源码、fixture或工具哈希不一致：先核对A/B目录与冻结文件，不能删除断言后继续沿用70,542/71,758作为预期。若更换工具链，记录新环境并重新测两版。
- 报结果目录已存在：使用新的时间戳label，不覆盖已有结果。
- 找不到`codex_work`中的bootstrap、CPU参考、fixture或冻结编译器：这些是测试交付的实际依赖，生产commit没有携带，需按9.4补齐。

本节追加时已核对两套源码冻结清单、二进制哈希、实际Python加载路径和记录中的两核性能；未修改生产代码，未新增Git提交或push，未启动整模型测试。
