# GDN TP4 BS8 | P0-B 提前写回倒数第二块 State

2026-12-19 · [ST 通路模型](GDN_TP4_BS8_ST执行机制与优化方案_20261219.md) · [前一轮 P0-A](GDN_TP4_BS8_P0A_提前计算卷积p0实验_20261219.md)

**普通场景建议采用 p0b_first 作为后续实验起点。慢核由 68,791 降到 68,643 cycles，减少 148 拍（0.215%）。** 两次独立 JIT、每次连续两步，四步双核周期完全一致。原六场景基线保持不变。

## 1. 改动及对照

使用 hg_reload 的 sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py。仅对从 0 开始计数的第 1、3 行启用 EARLY_STATE，即 local_row == 1 and tile < 2。每核每行写四块 State，只改最后一对（hk + 1 == KPC）的计算顺序。该对的第 0 路是本核倒数第二块，第 1 路是最后一块。两路共享 key，各自的旧 State、value、decay 和 beta 独立。

基线按阶段交错做两路估计、残差、外积和 State 更新，之后发出两笔写回。p0b_first 在同一对内改为以下顺序，raw1 仍在前面加载。这里的顺序是源码顺序，VP 各路仍能重叠发射。

```python
e0 = _decayed_estimate(raw0, kr, d0)
delta0 = _delta_from_decayed_estimate(e0, d0, v0, b0)
outer0 = _pair_outer(delta0, kr)
updated0 = _pair_update(raw0, d0, outer0)
tl.store(sp0, updated0)
e1 = _decayed_estimate(raw1, kr, d1)
delta1 = _delta_from_decayed_estimate(e1, d1, v1, b1)
outer1 = _pair_outer(delta1, kr)
updated1 = _pair_update(raw1, d1, outer1)
# sp1 沿用公共写回路径
```

未改变各路内部算术顺序、写回数据量、history、BF16 转换或跨核 barrier。沿用相同的按 Head 权重布局、原 JIT 和同步生成流程。

| 版本 | 调度差异 | Core 0 | Core 1 | 慢核变化 | 两处 ST 空闲 |
|---|---|---:|---:|---:|---:|
| hg_reload | 基线 | 68,682 | 68,791 | — | 116 / 116 |
| p0b_outer | 保留两路估计在前，outer0 移到 delta1 前，写 sp0 早于 updated1 | 69,034 | 69,143 | +352 | 292 / 292 |
| p0b_mid | outer0 后插入 e1，再做 updated0 和写回 | 68,632 | 68,741 | −50 | 91 / 91 |
| **p0b_first** | **先完成第 0 路并发起写回，再算第 1 路** | **68,534** | **68,643** | **−148** | **0 / 0** |

## 2. 116 拍如何利用

以下均取第一步 Core 1。上一笔完整 State 的 ST 启动后 1,270 拍可以接下一条，ST 空闲按本笔启动减上一笔通路释放时钟计算。两个核均观察到两处空闲从 116 降到 0。

| 事件 | 第 1 行基线 | 第 1 行 first | 第 3 行基线 | 第 3 行 first |
|---|---:|---:|---:|---:|
| 前一笔 ST 通路释放 | 16,994 | 16,994 | 33,357 | 33,294 |
| updated0 最后一路 VP 完成 | 17,093 | 16,893 | 33,456 | 33,193 |
| 写 sp0 就绪（CMD_EN + 13） | 17,110 | 16,910 | 33,473 | 33,210 |
| 写 sp0 启动 | 17,110 | 16,994 | 33,473 | 33,294 |
| 写 sp1 启动 | 18,380 | 18,264 | 34,743 | 34,564 |
| 门控 VP 完成 | 18,985 | 19,570 | 35,326 | 35,848 |
| 门控 ST 排队 | 648 | 0 | 670 | 0 |
| 门控 ST 完成 | 19,833 | 19,770 | 36,196 | 36,048 |
| 下一行 p0 启动 | 19,882 | 19,819 | 36,285 | 36,137 |

第 1 行基线在 15,578 开始计算 e0，直到 16,712 才开始更新第 0 路。first 在相同起点下将更新提前到 16,499，结果早 200 拍就绪。写回在通路释放前 84 拍已准备好，从而用满 116 拍窗口。第 3 行相对本行起点也有相同效果。outer 的 updated0 反而在 17,253 才结束，写回到 17,286 才启动。

## 3. 为什么只节省 148 拍

第一路优先会推迟第二路及门控。门控的 ST 排队时间降至零，其中一部分来自 VP 生产变晚。以门控完成时钟和后续 barrier 计算净收益。

- 第 1 行门控计算晚 585 拍，排队少 648 拍，净省 63 拍。下一处 barrier 从 28,082 提前到 28,019。
- 第 3 行进入时已有 63 拍收益。扣除这部分后，本行门控计算晚 585 拍，排队少 670 拍，净省 85 拍。下一处 barrier 从 44,469 提前到 44,321。
- 最后一条 PE 从 68,434 提前到 68,286 完成，整步保留 63 + 85 = 148 拍收益。

两处 ST 通路已经连续，继续单独提前第 0 路没有额外窗口。下一轮可以在保持两次写回连续的条件下，尝试缩短第 1 路到门控的 VP 路径。当前门控 ST 启动相对通路释放还晚 53 / 31 拍，仅代表局部余量，不能直接作为整步收益。

## 4. 复核方式

按约定只测 ordinary，BS8，context 524288，双核零启动偏差。三个变体加 first 独立复跑共四组，每组连续两步。每组 CPU golden 10/10 通过，四组共 40 份实际张量与冻结 A 逐字节一致，覆盖输出、State、history 和未触及区域。未验证其他场景。

本地从 gdn_repro 进入。基线源码为 experiment_data/runs/r20261219_134720_17a0c185/source。候选位于 experiment_data/diagnostics/jit_layout/p0b_first/source，内核位于其下 sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py，SHA256 为 3aeb79e66adc4f106939c5f245a0dcd65bd249fd36164d34860495bf95a8726b。

两次 first 的 JIT 产物从 0x1780 到末尾 SHA256 均为 0ddc464290568c7a95e81a7ad6abc06322c5ff337fbd4031851aad12c9699f59。first 和 outer 的调试复编均核对了这段内容与各自实际执行的 JIT 产物一致。mid 直接从实际 Trace 和事件取时。可运行下列命令复核现有归档。

```bash
bash experiment_data/diagnostics/jit_layout/p0b/verify.sh \
  p0b_1219_first_ordinary_b p0b_1219_first_ordinary_repeat \
  p0b_1219_mid_ordinary_b p0b_1219_outer_ordinary_b
```
