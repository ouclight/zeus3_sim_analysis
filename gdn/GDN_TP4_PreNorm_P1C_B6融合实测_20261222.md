# GDN TP4 P1-C · B6 Pre-Norm 融合实测

2026-12-22 · Qwen3.5-9B · Zeus CycleSim · 普通场景连续两步

**B6 两种模式都保留 GDN 106 调度。** 普通 RMSNorm 每核按 2+1 行分块，Add RMSNorm 每核逐行计算并预取下一行。以 [P1-B 的数值一致版本](GDN_TP4_PreNorm_P1B_B1融合实测_20261222.md) 为父版本，生产源码及既有基线保持不变。

## 1. 同口径设备周期

| B6 模式 | 独立 Norm | 独立 GDN | [P0 分离总计](GDN_TP4_PreNorm_P0多Batch基线_20261222.md) | 融合 Core0 | 融合 Core1 | 每步节省 | 周期降幅 |
|---|---:|---:|---:|---:|---:|---:|---:|
| RMSNorm | 5,034 | 54,793 | 59,827 | **59,060** | 59,057 | 767 | 1.28% |
| Add RMSNorm | 5,964 | 54,793 | 60,757 | **59,974** | 59,971 | 783 | 1.29% |

单位为 cycles/step。分离版的两个串行 launch 各取最晚完成核后相加，融合版只有一个 launch，取最晚完成核。相对独立 GDN，两个融合版本分别增加 4,267 和 5,181 cycles。中间 BF16 张量仍然写出并重读，两核在进入投影前仍需同步。本轮不含主机发射、JIT 和打包时间，未采集详细 Trace，无法单独归因屏障或访存耗时。

## 2. 为什么普通模式改为每核 2+1 行

普通 RMSNorm 对照均使用相同上下文、输入、权重和初始状态。设备结果逐项对照 P0，包含第二步沿用的递归状态。

| 实验标签 | 实现 | cycles | 与 P0 设备结果比较 |
|---|---|---:|---|
| p1c22 | 复用 B2 逐行预取，先乘权重再乘归一化系数 | 60,964 | CPU 容差通过，设备零容差失败 |
| p1ctest_scale | 保持逐行预取，改为先乘归一化系数再乘权重 | 59,701 | 一致 |
| p1ctest_loop | 直接调用独立 RMSNorm 的通用行循环 | 70,904 | 一致 |
| p1ctest_pair | 保留独立版的乘法顺序，前两行成块，末行单独处理 | **59,060** | 一致 |

初版第 1 步只有 Row5 的 2 个 BF16 归一化元素不同，最大绝对差 0.015625。该行输出有 2,254 个元素不同。第 2 步归一化值已一致，但该行仍有 1,843 个输出元素不同。只比较当前步归一化会遗漏跨步差异。

独立版计算 `(x * scale) * gamma`，首版为 `(x * gamma) * scale`。FP32 乘法的结合顺序会影响最终 BF16 舍入。恢复独立版顺序后，三条不同路径均通过设备零容差检查。2+1 分块比逐行修正版再省 641 cycles。编译后的归一化区段中，普通模式每核只需两次输入块读和两次结果块写，第三行独立处理，避免越界。具体省时来源仍需时序对照。

## 3. 行分配与同步

| 核 | 基址偏移，单位为 BF16 元素 | 普通模式 | Add 模式 |
|---|---:|---|---|
| Core0 | 0 | Row0–1 成块，Row2 单独计算 | 首读 Row0，依次预取 Row1、Row2 |
| Core1 | 12,288 | Row3–4 成块，Row5 单独计算 | 首读 Row3，依次预取 Row4、Row5 |

- 普通模式每核加载一次权重。第二块从本核基址加 8,192 个元素开始，形状为 1×4096。两行块沿各行独立归约。
- Add 模式沿用 pre_norm_write_tp4，ROWS_PER_CORE=3。每行先对 hidden 与 residual 的和做 BF16 舍入并写回 residual，再归一化。只有本核还存在下一行时才预取 hidden 和 residual。
- 两核都写出 norm_out 后执行前置 barrier，再消费全部六行。原 106 路径仍按三个双行 tile 处理，保留末 tile 的调度和输出投影的 4+2 行划分。JIT 核对外层 BATCH=6 和 ADD，内层标记由 100 + BATCH 选择，B4 仍传 0。

## 4. 验收范围

仅用 ordinary 连续两步，TP4 单 rank 双核，启动偏移 0/0，context 524288 的历史检查点，balanced 权重、runtime-default、eps=1e-6、offset=1.0。各组从相同快照复位，组内传递 history、State 和适用的 residual。未测真实硬件、其他场景或非默认参数。

| 最终候选 p1cpair22 | 对照 | RMSNorm | Add RMSNorm | 两步检查项 |
|---|---|---:|---:|---:|
| B6 显式 norm_out | P0 分离 | 59,060 | 59,974 | 26 |
| B6 内部 scratch | P0 分离 | 59,060 | 59,974 | 22 |
| B6 分离回归 | P0 分离 | 59,827 | 60,757 | 26 |
| B1 融合回归 | P1-B | 14,477 | 14,307 | 26 |
| B2 融合回归 | P1-A | 23,690 | 23,976 | 26 |
| B4 融合回归 | P0 融合 | 55,480 | 56,260 | 26 |

最终候选通过 12 组测试，共 152 项 CPU 校验、152 项设备零容差比较和 56 条核完成记录。CPU 参考最大相对 L2 为 0.00869。设备对照的最大绝对差为 0，包含最终输出、卷积 history、递归 State、未触及槽位、适用的 residual 和显式 norm_out。内部 scratch 仅检查外部可见结果。额外逐行检查六行及 TTIR 的首个屏障前读写范围，均通过。原框架 9 项单元测试通过。仿真器退出时报告共享内存清理警告，复查本轮记录的 162 个共享内存名称均已释放。

## 5. 本地复现与交付

推荐候选为 `experiment_data/prenorm_b6_pair/`。相对 P1-B 的 113 份源码只改动了 `source/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py`。第 4021 行为普通模式分块函数，第 4087 行为入口校验，第 4203–4221 行为归一化分发、同步和调用下游的位置。

工作目录下的完整补丁 `experiment_data/prenorm_b6_pair/b6.patch` 以 torch_zeus 为根，包含前序阶段共享辅助函数的调整。增量补丁 `b6_from_b1.patch` 仅包含本轮 GDN 修改，以 P1-B 的 source 目录为根。两份补丁已通过 git apply --check。

以下命令依次复核审计结果、检查每行及 TTIR、用新标签重跑全部 12 组。需要保留本地 P0、P1-A、P1-B 实测基线，仿真时需允许本地 Unix socket。

```bash
cd /home/zhangds/workspace/gdn_repro
python-env/bin/python experiment_data/prenorm_b6_pair/verify.py p1cpair22
python-env/bin/python experiment_data/prenorm_b6_pair/rows.py p1cpair22
bash experiment_data/prenorm_b6_pair/run.sh p1c_repeat01
```

汇总为 `experiment_data/prenorm_b6_pair/p1cpair22_matrix.json`，原始记录在 `torch_zeus/codex_work/gdn_git_merge_20261210/p1cpair22_b*`。按约定仅推送评估文档，源码、补丁和仿真产物留在工作区。首版 `prenorm_b6` 未通过设备零容差检查，请使用带 `_pair` 后缀的候选。

下一阶段建议在此候选上扩展 B8。先用相同 balanced 布局对照 P0 的 76,714 和 76,137 cycles，保留原有 B8 调度标记 8。按 Head 打包版本另做同布局对照。
