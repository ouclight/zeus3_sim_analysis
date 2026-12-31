# P3-L ｜ 延后 Head 1 外积，解除 Head 2 对写回的等待

2026-12-31 · Pre-Norm + GDN · BS=8 · TP4 单 rank · 两核纯 JIT

**推荐保留 L-delay 作为下一轮候选。** 相比 P3-C，RMS 从 91707 降到 91295，节省 412 拍（0.45%）。Add+RMS 从 91474 降到 91230，节省 244 拍（0.27%）。独立冷编译复测一致。正式单文件和编译器未改动。

## 1. 哪个顺序有效

[上一轮 K-first](GDN_TP4_PreNorm_P3K_State预取生命周期与跨行SRAM复用实测_20261231.md) 保住了提前预取，但 Head 1 的写回源与 Head 2 的外积目标复用 0x29320，VP 被 ST 阻塞。本轮只改第 3 行第一对本地 Head（BATCH=8、tile=1、row=1、hk=0，编号从 0 起）。保持 slot 检查、State 映射、单个 Head 内的运算和舍入顺序、同步保护及其他分支不变。

下表从 outer0 产生后开始。U0/U1 表示计算 updated0/1，O1 表示计算 outer1，LD2 预取 Head 2，ST0 写回 Head 0。表内为 C0 / C1 周期，按较晚完成核验收，括号为相对 P3-C 的周期增量。

| 版本 | 源码顺序 | RMS | Add+RMS |
|---|---|---:|---:|
| P3-C | O1 U0 U1 ST0 ST1 LD2 | 91707 / 91704 | 91474 / 91471 |
| K-first | O1 U0 LD2 U1 ST0 ST1 | 92597 / 92594 (+890) | 92532 / 92529 (+1058) |
| L-swap | U0 O1 LD2 U1 ST0 ST1 | 92837 / 92834 (+1130) | 92772 / 92769 (+1298) |
| **L-delay** | **U0 LD2 O1 U1 ST0 ST1** | **91295 / 91292 (−412)** | **91230 / 91227 (−244)** |
| L-store | U0 ST0 O1 LD2 U1 ST1 | 92805 / 92802 (+1098) | 92777 / 92774 (+1303) |
| L-split | U0 ST0 LD2 O1 U1 ST1 | 92837 / 92834 (+1130) | 92773 / 92770 (+1299) |

L-delay 在 sgl_gdn_tp4_tap_native_narrow_schedule 第 898–904 行先生成 updated0，再预取下一组 State，之后才生成 outer1。保留原有写回位置。关键顺序摘录如下，省略 sn 的地址构造。

```python
updated0 = _pair_update(raw0, d0, outer0)
prefetched_state = tl.load(sn)
outer1 = _pair_outer(delta1, kr)
updated1 = _pair_update(raw1, d1, outer1)
tl.store(sp0, updated0)
```

## 2. 为什么四组都解除了目标依赖，只有一组获益

下表取 RMS 第一步 Core 1 第 3 行，单位为 cycles。等待为 Head 2 外积首路 VP 的 MAIL_WAIT 记录数，包含其他依赖。

| 版本 | ST1 源 / Head 2 外积目标 | LD2 完成 | ST0 起止 | ST1 完成 | 外积启动 | 等待 |
|---|---|---:|---:|---:|---:|---:|
| P3-C | 0x8320 / 0x29320 | 44220 | 42897–45688 | 47063 | 44880 | 95 |
| K-first | 0x29320 / 0x29320 | 42506 | 42895–45303 | 46828 | 46870 | 2425 |
| L-delay | 0x4a320 / 0x29320 | 42506 | 42925–44703 | 46327 | 44897 | 95 |
| L-swap | 0x4a320 / 0x18b20 | 43900 | 42925–46481 | 47972 | 44730 | 95 |
| L-store | 0x4a320 / 0x685c0 | 43900 | 42925–46481 | 47972 | 44730 | 95 |
| L-split | 0x4a320 / 0x29320 | 43900 | 42925–46481 | 47972 | 44897 | 95 |

- 四组目标区间都从重叠 67584 字节变为零，外积首路 VP 接收掩码从 17 降到 1。L-delay 的 VP 已能在 ST1 结束前 1430 拍启动。两种模式、两步和两核均核对了地址及掩码。
- L-delay 保留了 K-first 的 LD2 时机，41482 启动，42506 完成。另三组 LD2 完成晚 1394 拍，ST0 用时从 1778 增至 3556 拍。只交换两次计算或同时提前写回都未达标。
- 仍有其他保护。L-delay 的 Head 0 与 Head 2 更新复用 0x39b20，同步报告给出 ^28:op#885(ST) → op#1007(VP)。Core 1 的 ST0 在 44703 结束，后续 VP #4355 在 44999 才开始记录邮件等待，不能将这段等待直接归因于 ST0。

## 3. 收益怎样传到终点

按两核较晚的屏障完成时刻比较。正数表示比 P3-C 提前。

| 模式 | B1 | B2 | B3 | B4 | 整步 |
|---|---:|---:|---:|---:|---:|
| RMS | 0 | 28 | 412 | 412 | 412 |
| Add+RMS | 0 | 28 | 412 | 244 | 244 |

RMS 的 B2 到达由 48805 / 49630 变为 49602 / 49602。Core 0 等待从 828 降到 3 拍，其中大部分来自 Core 0 自身晚到。放行仅从 49633 提前至 49605。

两种模式的 B2 至 B3 都再节省 384 拍。该区间两核各 280 条 commands.tsv 记录的相对 PC、单元、实例和指令字与 P3-C 一致。Core 0 行 4 最后一笔 State ST 完成提前 115 拍，行 5 四笔 ST 完成依次提前 199、199、410、412 拍。可观察到收益随访存时序变化扩大，尚未逐笔重放端口仲裁。Add+RMS 在 B3 至 B4 损失 168 拍。建议下一轮先查该段行 6/7 的双核 LD/ST 排队，验证能否保住这 168 拍。

## 4. 验证和复核

同事 A 环境，编译器 ee2da033065d、CycleSim 750cbb59cc7e、普通输入 6469b0fab2e7（SHA256 前缀），默认分析模型，启动偏移 0/0。四个独立候选均核验 JIT 路径、源码、编译器和运行库、镜像及 trace 完整性。普通 RMS、Add+RMS 各连续两步，逐步周期一致。每版 18 项检查均通过，CPU 相对误差不超过 0.03，输出、State、history 等哈希与冻结 P1 一致。未测其他 batch、特殊索引、详细内存模型或实机。

L-delay 独立空缓存复编后两种代码段和 32 份 TSV 均逐字节一致。两份 zbin 各仅在零起算偏移 57、58 的时间戳及 1535 的头部校验字节不同。RMS 同步诊断编译的代码段也匹配 433eb3ee7977。仿真退出时有共享内存清理提示，结束后检查 /dev/shm 未见 Zeus 残留。

候选源码位于本机 bjxx_assess_20261231/p1src_p3ldelay/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py，SHA256 为 822efe2e5fd36d4488f90573fdcc1e57c90950b9e6aac6f133035d637b1e88e1。生成与运行入口为 p3lgen.py、p3lrun.sh。仅提交报告，以下命令复核本机已有结果。

```bash
cd /home/zhangds/workspace/bjxx_assess_20261231
python3 -B p3lcheck.py kfirst lswap ldelay lstore lsplit
python3 -B p3lfinal.py
python3 -B p3lpath.py
python3 -B p3lwindow.py
python3 -B p3lconfirm.py
python3 -B p3lproof.py
```
