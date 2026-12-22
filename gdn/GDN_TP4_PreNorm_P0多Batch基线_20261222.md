# GDN TP4 Pre-Norm 多 batch 基线（P0）

2026-12-22 · Qwen3.5-9B · Zeus CycleSim · 普通场景

**12 组对照均通过。B4 现有融合版与分离版数值一致，设备周期却增加约 36%–38%。** 下一阶段建议先在 B2 复用独立 GDN 的 102 调度，分别以 25,099 和 24,326 cycles 作为 RMSNorm 和 Add RMSNorm 的分离基线。保留原 B4 作为功能回归对照。

## 1. 五种 batch 的分离基线

单位为 cycles/step。每组连续两步，两步总周期相同。GDN 列为该次分离执行中实际测得的独立 GDN，两种模式在同一 batch 的 GDN 周期一致。

| Batch | GDN 调度标记 | 独立 GDN | RMSNorm | RMSNorm + GDN | Add RMSNorm | Add RMSNorm + GDN |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 101 | 12,866 | 2,017 | **14,883** | 1,757 | **14,623** |
| 2 | 102 | 22,341 | 2,758 | **25,099** | 1,985 | **24,326** |
| 4 | 104 | 38,258 | 2,459 | **40,717** | 2,598 | **40,856** |
| 6 | 106 | 54,793 | 5,034 | **59,827** | 5,964 | **60,757** |
| 8 | 8 | 70,542 | 6,172 | **76,714** | 5,595 | **76,137** |

分离调用中，第二个 kernel 依赖第一个 kernel 的 BF16 结果。按每次 launch 的最晚完成核取周期，再对两次串行 launch 求和。B1 归一化仅启动 Core0，GDN 仍使用双核。该指标不包含主机发射开销、JIT、打包或 CPU 校验。未测整模型墙钟延迟。

使用工作版 balanced 权重。B8 的 GDN 实测复现 70,542 cycles。此前 64,308 cycles 为另一套按 Head 打包的独立 GDN，本轮未测该版本的分离或融合性能。

## 2. B4 现有融合对照

| 模式 | 分离 | 融合 Core0 | 融合 Core1 | 融合增加 | 增幅 |
|---|---:|---:|---:|---:|---:|
| RMSNorm | 40,717 | 55,371 | 55,480 | 14,763 | 36.26% |
| Add RMSNorm | 40,856 | 56,151 | 56,260 | 15,404 | 37.70% |

分离版 JIT 常量确认 GROUPED_GATE_IO=104。融合入口调用下游时使用默认 0，落到另一套 B4 调度。两条路径的卷积权重准备、编译选项也有区别。现有数据不足以把回退归因于 barrier、SRAM 或某个计算阶段。本轮关闭详细 Trace。

B2 首轮应保持 102 调度和相应权重准备，测量加上归一化与同步后，性能是否优于分离版。B4 后续可单独测试将相同的归一化前缀接入 104，分离调度差异的影响。此次未修改生产 kernel，B1/2/6/8 的融合仍待 P1 实施。

## 3. 正确性与复现条件

- TP4，单 rank、双核，启动偏移 0/0，context 524288 的历史检查点。ordinary 连续两步，共 24 步、44 次 kernel 启动、84 个核完成记录。历史 State 源自已有检查点，未用新增 pre-norm 重放整个前缀。
- BF16 输入，hidden size 4096，eps=1e-6，weight offset=1.0。归一化权重采用 0.9 至 1.1 的等距 BF16 值。Add 初始 residual 为 -0.05 至 0.05 的等距 BF16 值，每步先按 BF16 舍入并写回，第二步继承第一步结果。融合 B4 显式传入 norm_out。内部 scratch、其他场景及非默认参数未测。
- CPU 对每组重新计算归一化和 GDN，检查 norm、输出、卷积 history、递归 State、未触及的两类槽位和适用的 residual。未触及槽位及 residual 要求精确一致，其余沿用 atol=rtol=0.03 且相对 L2 ≤ 0.03。156 项均通过，最大相对 L2 约 0.00869。
- B4 还对相同输入与初始状态的分离和融合设备结果逐项交叉比较，两种模式、两步、全部 26 项最大绝对差均为 0。
- runtime-default，编译器 toolchain/gdn_20261221。检查源码、工具链、原生库、fixture 摘要，JIT 编译及 kernel 名称、调度标记、B4 ADD/EPS/OFFSET、启动和完成记录、失败计数。原实验框架的 9 项单元测试通过。

## 4. 自动化入口

在本机自包含环境执行。CycleSim 需允许绑定工作区内的 Unix socket。首次命令仅重新审计已有记录，第二条用新标签重新运行整个矩阵，不能覆盖旧标签。

```bash
cd /home/zhangds/workspace/gdn_repro
python-env/bin/python experiments/prenorm_p0.py p0dec22 --audit-only --jobs 6
python-env/bin/python experiments/prenorm_p0.py p0_repeat01 --jobs 3
```

结果目录为 `torch_zeus/codex_work/gdn_git_merge_20261210/`。本次汇总文件为 `p0dec22_matrix.json`。单项以 `p0dec22_b2_split_rms` 为例，目录内保留 run_receipt.json、functional.json、accepted_performance.json、JIT 元数据及实际结果。复审依赖本地原始文件及匹配的源码版本，后续实验应保持现有基线源码不变。

本轮在本地扩展 benchmark.py、run_cases.sh 和 audit.py，并增加 experiments/prenorm_p0.py。按约定 GitHub 仅提交评估文档，测试脚本与仿真数据留在工作区。
