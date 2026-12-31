# Pre-Norm + GDN ｜ P3-H 局部重构能否消除 SRAM 地址重叠并加速整步

2026-12-31 · BS=8 · TP4 单 rank · 同事 A 原版编译器 · 纯 JIT · 双核 CycleSim

**保留 P3-C，RMS 为 91707 cycles，Add+RMS 为 91474 cycles。** 八组候选中，五组消除了第三组 hidden 与行 2 核内 head 1 更新目标的 16 KiB 重叠，五组均回退。其余三组持平。按[前次评估](GDN_TP4_PreNorm_JIT源码重构与SRAM地址复用评估_20261231.md)的停止条件，结束对这一处地址的调度枚举。

## 1. P0 仅在当前组内调整 hidden 加载

在 `_head_even_pairs` 的 tile 1 中，将行 4、5 的 2×4096 BF16 hidden 显式加载，再用 `_split_in(..., INPUT=third_act, LOCAL=True)` 传入。保持 B1、PE 调用顺序和槽位检查，不跨 B1 预取。

表中地址、head 1 更新首路 VP 启动、B2 和 B3 均取 RMS 第一步 Core 0。整步每步取双核最大值，再对连续两步求均值。时间单位均为 cycles。

| 标签与位置 | hidden / updated1 | VP 启动 | B2 放行 | B3 放行 | RMS | Add+RMS |
|---|---|---:|---:|---:|---:|---:|
| P3-C | 0x8320 / 0x8320 | 34133 | 49633 | 71157 | 91707 | 91474 |
| hsame 原位置显式加载 | 0x8320 / 0x8320 | 34133 | 49633 | 71157 | 91707 | 91474 |
| hhist 在首笔 history 加载前 | 0x651c0 / 0xa320 | 34150 | 50077 | 73392 | 93920 | 93699 |
| hidx 在索引加载前 | 0x651c0 / 0xa320 | 34288 | 49829 | 73544 | 93952 | 93887 |
| hgate 在门控取 a/b 之前 | 0x64bc0 / 0xa320 | 34653 | 53334 | 74602 | 95130 | 94909 |

hhist 中第三组 PE 在 34388 完成，head 1 早于 PE 结束 238 拍启动。但相对 P3-C，head 1 仍晚了 17 拍。到 B2 已晚 444 拍，B2 至 B3 又增加 1791 拍。

### 为什么到 B3 时落后更多

检查行 4 后发现，hhist 将 head 1 新 State 与 head 3 原 State 的缓冲区都分到了 0xa320。ST 读完前，LD 不能覆盖它。RMS 第一步 Core 0 如下。

| 事件 | P3-C | hhist |
|---|---|---|
| head 1 写回的 SRAM 源 | 0x6d9c0 | 0xa320 |
| head 3 加载的 SRAM 目标 | 0xa320 | 0xa320 |
| head 1 ST 区间 | 56942–58460 | 57004–58488 |
| head 3 LD 区间 | 55361–55984 | 58523–59146 |
| LD 接收掩码 | 0 | 17 |

hhist 的 ST #5377 发送掩码为 128，LD #5430 出现 MAIL_WAIT，直到 58508 才收到 CMD_EN。LD 完成晚了 3162 拍。该差值与其他计算重叠，不能直接计为整步损失。

## 2. P1 局部调整 State 临时量

回到 P3-C 的原始 hidden 加载位置。只改行 2 的第一对 head，保持每个 head 的 FP32 乘加顺序、输出归约、BF16 边界与槽位语义。此处的 scaled1 是 raw1 乘衰减系数的结果，outer1 是更新量与 key 的外积。

| 标签与改动 | updated1 地址 | VP 启动 | B2 放行 | RMS | Add+RMS |
|---|---|---:|---:|---:|---:|
| hinline 展开 head 1 的乘法和加法 | 0x8320 | 34133 | 49633 | 91707 | 91474 |
| hscaled 将 scaled1 移到 outer1 前 | 0x8320 | 34133 | 49633 | 91707 | 91474 |
| hdelay 将 outer1 推迟到 updated0 后 | 0x29320 | 34448 | 51166 | 93240 | 93007 |
| hswap 先生成 updated1，再生成 updated0 | 0x4a320 | 33595 | 51937 | 93393 | 93328 |

- hinline、hscaled 两种模式的设备代码段哈希均与 P3-C 一致。hsame 虽然周期相同，代码哈希不同。
- hdelay 的 updated1 避开了 0x8320，但 outer1 的首路 VP #3182 转而写 0x8320，接收掩码为 4，在第三组 PE 结束后才启动。等待移到了上游。
- hswap 使 head 1 提前 538 拍，但 updated0 和后续 head 3 加载共用 0x18b20。行 2 的 head 0 ST #3226 在 36228 完成，head 3 LD #3286 到 36263 才启动，37251 完成，比 P3-C 的 36214 晚 1037 拍。最终 B2 晚 2304 拍，整步晚 1686 拍。

## 3. 验收和复核

八组各独立冷编译两个 JIT 镜像，普通场景连续两步，共 32 步、144 项张量检查。输出、归一化、适用的残差、history 和完整 State 通过 CPU 相对误差 ≤ 0.03 及冻结 P1 张量哈希检查。逐步核对两核，目标地址是否重叠及 VP 接收掩码的判断在两种模式下一致。各核 DMA 字节数与 P3-C 相同，传输时序有变化。hhist、hdelay、hswap 的独立缓存回放逐核复现。

未修改编译器、正式交付源码或基线。未测其他 batch、特殊场景和实机。仿真退出时有共享内存清理提示，结束后复查未见 Zeus 共享内存残留。

本机 p3hgen.py 和 p3hlife.py 生成候选，p3hresults.json 保存双核时序摘要。以下命令复核现有记录。

```bash
cd /home/zhangds/workspace/bjxx_assess_20261231
python3 -B p3hcheck.py hsame hhist hidx hgate hinline hscaled hdelay hswap final
python3 -B p3hnext.py cselect hhist hidx
python3 -B p3hvp.py cselect hdelay hswap
python3 -B p2repeat.py p3hhist_8 p3hdelay_8 p3hswap_8
```

**下一步建议** 回到 [P3-G](GDN_TP4_PreNorm_P3G_B1到B2时序分解与State依赖实测_20261231.md) 发现的 P3-C 行 3 首笔 State 写回差异。先对齐两核 ST 的发射、排队、完成和并发 LD，区分等待来源，再决定是否调整写回。此次新出现的行 4 ST→LD 等待属于重构候选，不能用来直接解释 P3-C 原有的行 3 差异。
