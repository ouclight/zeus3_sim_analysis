# GDN TP4 BS8 | P0-D1 第 5 行 State 写回与 B5

2026-12-20 · [P0-C 等待分析](GDN_TP4_BS8_P0C_VP等待与State写回分析_20261220.md) · [P0-C 时序图](GDN_TP4_BS8_P0C_timeline_20261220.html)

**保留交错版 p0d1_mid 作为普通场景下一轮候选。** 慢核从 68,605 降至 68,581，节省 24 拍（0.035%）。两核 B5 均提前 24 拍，收益保持到整步结束。优先完成第一路的 first 消除了 114 拍写回空档，整步却慢了 99 拍。

## 1. 实验设计

从 p0c_splitz 独立复制。行号从 0 开始，只改 tile == 2、local_row == 1 的最后一对 Head（hk + 1 == KPC）。本核四块 State 中，第 0、1 路分别表示第 3、4 块。未改投影布局、其他行的调度、NORM_VP、Z 转换精度或屏障。第 5 行 IS_SPLIT 为假，first 扩展 EARLY_STATE 到这一行不改变 Z 顺序。

- **first** 完成第 0 路并发起写回后才计算第 1 路估计 e1。
- **mid** 在 outer0 之后、updated0 之前插入 e1。仍提前写第 0 路，给第二路和后续门控留出时间。实际分支位于候选源码 L3662–3671，sp1 沿用公共写回路径。

```python
elif ROW5_MIX and hk + 1 == KPC:
    e0 = _decayed_estimate(raw0, kr, d0)
    delta0 = _delta_from_decayed_estimate(e0, d0, v0, b0)
    outer0 = _pair_outer(delta0, kr)
    e1 = _decayed_estimate(raw1, kr, d1)
    updated0 = _pair_update(raw0, d0, outer0)
    tl.store(sp0, updated0)
    delta1 = _delta_from_decayed_estimate(e1, d1, v1, b1)
    outer1 = _pair_outer(delta1, kr)
    updated1 = _pair_update(raw1, d1, outer1)
```

## 2. 实测结果

| 方案 | Core 0 | Core 1 | 慢核变化 | B5 完成（Core 0 / 1） | 跨 B5 的 VP 空档 |
|---|---:|---:|---:|---:|---:|
| P0-C splitz | 68,496 | 68,605 | — | 52,441 / 52,438 | 783 |
| P0-D1 first | 68,595 | 68,704 | +99 | 52,540 / 52,537 | 296 |
| **P0-D1 mid** | **68,472** | **68,581** | **−24** | **52,417 / 52,414** | **455** |

Core 1 第一步的绝对时钟如下。ST 就绪按 CMD_EN + 13 计算。第 2 块 State 均在 48,324 启动，49,594 释放 ST 通路。

| 事件 | splitz | first | mid |
|---|---:|---:|---:|
| 第 3 块 State 就绪 | 49,708 | 49,509 | 49,684 |
| 第 3 块 State 启动 | 49,708 | 49,594 | 49,684 |
| 第 2 到 3 块的通路空闲 | 114 | 0 | 90 |
| 第 4 块 State 启动 | 50,978 | 50,864 | 50,954 |
| 门控 ST 就绪 | 51,645 | 52,231 | 51,949 |
| 门控 ST 启动 | 52,248 | 52,231 | 52,224 |
| 门控 ST 完成 | 52,431 | 52,414 | 52,407 |
| 下一组 QKV 加载完成 | 51,944 | 52,530 | 52,248 |
| B5 前最后一条 VP 完成 | 51,792 | 52,378 | 52,096 |
| CT 收信通过 | 52,435 | 52,534 | 52,411 |
| B5 完成 | 52,438 | 52,537 | 52,414 |
| 下一行 p0 启动 | 52,575 | 52,674 | 52,551 |
| 末条输出投影 PE 完成 | 68,248 | 68,347 | 68,224 |

## 3. 对上一轮推演的修正

之前的局部模型只估算最后一笔 ST，预测 first 可能提前约 18 拍完成门控写回。实测提前 17 拍，但 B5 还要等下一组 QKV 加载。三组 Core 1 时钟都满足以下关系。

```text
B5 完成 = max(门控 ST 完成, 下一组 QKV LD 完成) + 7
```

这是本批 Trace 的观测关系，其他变体仍需检查 CT 的全部收信来源及另一核到达时间。

**first 的瓶颈换到了 LD。** 相对基线，下一组 QKV 加载延后 586 拍，完成时比门控 ST 晚 116 拍。门控提前的 17 拍抵消后，B5 净推迟 99 拍。更短的 VP 空档也可能来自空档起点变晚。

**mid 保留了 LD 余量。** 门控计算和下一组 QKV 加载均推迟 304 拍，门控 ST 仍可提前 275 拍就绪，QKV 加载比门控 ST 早 159 拍完成。B5 至 p0 的间距三组都是 137 拍。mid 的 VP 空档缩短 328 拍，其中 304 拍来自空档起点推迟，24 拍来自下一行实际提前。

### 为什么 QKV 加载也要等

first 的调试复编和实跑 JIT 从 0x1780 到末尾逐字节一致。同步报告 vp.report 中 token#603 从 ^45 op#18 发往 ^45 op#25，同时包含 WAR 与 WAW。前者是 L4104 的 decay 路径中的 VP 参数加载，读写 SRAM [16160, 16928)。后者是 L4108 的下一组 QKV 加载，写 [16160, 20256)。两者重叠 768 B。Core 1 的 VP #6351 在 52,295 完成，LD #6369 在 52,330 启动，52,530 完成。这个等待来自物理地址复用，无需假定 QKV 的数值依赖 decay。不能直接去掉同步。

下一轮可单独尝试分离这两个缓冲区或提前加载 QKV，观察能否使 first 的 LD 在门控 ST 前完成。即使完全隐藏现有 first 的 LD，按当前门控 ST 完成时钟估算仍会比 mid 晚 7 拍。要进一步超过 mid，还需要同时提前门控或在 mid 上改进第二路计算与写回的交错。第 5 行的规律不能直接套用到还有发布任务的第 0、2、4 行。

## 4. 验收与复核

按约定仅运行 ordinary，BS8、context 524288、双核零启动偏差。first 一组，mid 两次独立 JIT，每组连续两步。三组 CPU golden 各 10/10，合计 30 份实际张量与冻结 A 逐字节一致。mid 四步的双核周期完全相同，两次 JIT 从 0x1780 开始的 SHA256 均为 c7926d19c87fbca5feb352aa2aecc8602cb9df767bb95365d2ffa8fc61c33dba。复核了原 P0-C 普通场景归档。其他场景未跑，保留原基线。

本地从 gdn_repro 进入。优选源码在 experiment_data/diagnostics/jit_layout/p0d1_mid/source/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py，SHA256 为 03e38b62b209f83141ed1833fb80b90b1d4154a903fe64619f5808e48fa6eae0。下列命令读取已有归档。

```bash
j=experiment_data/diagnostics/jit_layout
d=torch_zeus/codex_work/gdn_git_merge_20261210
bash "$j/p0b/verify.sh" p0c_1219_splitz_ordinary_b p0d1_1220_{first_ordinary_b,mid_ordinary_b,mid_ordinary_repeat}
python3 "$j/p0d1/b5.py" "$d"/p0c_1219_splitz_ordinary_b "$d"/p0d1_1220_{first_ordinary_b,mid_ordinary_b,mid_ordinary_repeat}
```
