# GDN TP4 P2-A · B4 融合调度修复

2026-12-22 · Qwen3.5-9B · Zeus CycleSim · ordinary 连续两步

**B4 两种模式在本次仿真中均消除了原有回退。** 相对旧融合版，每步少用 14,870 和 15,490 cycles。相对独立 Pre-Norm + GDN，净节省 107 和 86 cycles。后者只有约 0.2% 的余量，尚不能据此判断真机端到端收益。

## 1. 两种对照

| 模式 | [旧融合版 P1-D](GDN_TP4_PreNorm_P1D_B8融合实测_20261222.md) | [P0 分离版](GDN_TP4_PreNorm_P0多Batch基线_20261222.md) | 新版 Core0 | 新版 Core1 | 较旧融合节省 | 较分离节省 |
|---|---:|---:|---:|---:|---:|---:|
| RMSNorm | 55,480 | 40,717 | **40,610** | 40,607 | 14,870（26.80%） | 107（0.26%） |
| Add RMSNorm | 56,260 | 40,856 | **40,770** | 40,767 | 15,490（27.53%） | 86（0.21%） |

单位为 cycles/step。每次启动取最晚完成核。分离版依序执行两个 kernel，RMSNorm 为 2,459 + 38,258，Add RMSNorm 为 2,598 + 38,258。新融合版每步启动一次，普通和 Add 模式相对独立 GDN 分别增加 2,352 和 2,512 cycles。

旧版比 P0 慢 36.26% 和 37.70%，这里以 P0 为分母。新版相对旧版降幅则以旧融合版为分母。

## 2. 调度差异与修复

旧 B4 融合传入 GROUPED_GATE_IO=0，进入旧的四行处理路径。分离版传入 104，调用 _packed_gdn_tp4_small_batch，按两个双行 tile 组织输入投影、门控、history、递归和输出投影。此前两条路径还使用不同的卷积权重格式与编译选项。

本轮先保持归一化计算不变，成套切换三处实现。

1. B4 融合改用 104。外层 BATCH=4，内层对 B1、B2、B4、B6 统一计算 100 + BATCH，B8 继续使用 8。
2. B4 融合与分离入口共用 _prepare_tp4_bs8_conv_weight，按核重排 Q/K/V 通道和四个 tap，按权重版本缓存。104 路径按此格式读取卷积权重。
3. 两条入口采用相同的 VP 缓冲区保护、同步校验、bank padding 和 inflight replay 选项。实测 JIT 元数据确认编译选项与 P0 的独立 GDN 一致。

这一步使普通模式降至 40,610，Add 降至 41,066。三项一起切换，本轮不将收益拆分归因。新旧两版融合 TTIR 中均可见 6 个静态 barrier，不能用减少屏障数量解释本次改善。未采集详细 Trace。

## 3. 消除 Add 剩余的 210 cycles 回退

| 实验 | Add cycles | 相对分离节省 | 观察 |
|---|---:|---:|---|
| p2a22 | 41,066 | −210 | 104 调度，保留旧逐行处理 |
| p2atest_vp4 | 41,020 | −164 | 直接复用独立 VP4 归一化函数 |
| p2atest_addblock | 40,862 | −6 | 共用 B8 的两行 Add 块 |
| p2atest_early | 41,477 | −621 | 在 residual 加和前加载权重 |
| p2atest_late | 40,940 | −84 | 将加载权重移到 residual 写出后 |
| p2atest_wide | 41,073 | −217 | 提前加载权重，扩大 VP4 提示范围 |
| p2atest_hybrid | **40,770** | **86** | 写出 residual 后加载权重，只对舍入结果加 VP4 提示 |

选中方案按核同时读两行，Core0 处理 Row0–1，Core1 处理 Row2–3。Add 先在 FP32 中相加，按 BF16 舍入并写回 residual。归一化从该舍入值转换回 FP32，使用 (value × gamma) × scale。两种模式均写出 BF16 norm_out，保留投影前的双核同步。

对比 late 与 hybrid，两者的源码差异是对 residual 舍入结果的 VP4 提示，实测差 170 cycles。TTIR 可以验证提示的存在。本轮没有测量各 VP 的实际忙闲时间。普通模式保留原双行归一化，直接复用独立 VP4 函数时为 40,844 cycles，比选中方案多 234 cycles。

## 4. 验收与边界

最终候选 p2afinal22 使用 TP4 单 rank 双核，context 524288 的历史检查点，启动偏移 0/0，balanced 输入权重，runtime-default，eps=1e-6，offset=1.0。普通场景每组连续两步，组间复位，组内传递 history、State 和适用的 residual。

| 路径 | RMSNorm | Add RMSNorm | 检查 |
|---|---:|---:|---|
| B4 融合，显式 norm_out | 40,610 | 40,770 | 对照 P0 分离和 P1-D 融合 |
| B4 融合，内部 scratch | 40,610 | 40,770 | 对照两版可见张量 |
| B4 分离 | 40,717 | 40,856 | 与 P0 一致 |
| B1 融合 | 14,477 | 14,307 | 与 P1-D 一致 |
| B2 融合 | 23,690 | 23,976 | 与 P1-D 一致 |
| B6 融合 | 59,060 | 59,974 | 与 P1-D 一致 |
| B8 融合 | 74,770 | 74,602 | 与 P1-D 一致 |

计时仅统计设备 kernel 周期。新增的 B4 卷积权重准备在缓存未命中时包含主机侧拷贝、重排和传回。权重存在版本号且版本不变时可复用缓存，取不到版本号时会重复准备。上述周期不含这部分主机工作、JIT 或发射开销。上线前应在实际调用方式下检查缓存命中及端到端时延。本轮未测其他场景、非默认参数、权重变更或真机。

最终 14 组测试通过 178 项 CPU 校验和 64 条核完成记录检查。设备间零容差比较共 226 项，包括对另一组 B4 参考的 48 项复核，最大绝对差为 0。CPU 参考最大相对 L2 为 0.00869。检查包括 norm_out、适用的 residual、输出、history、State 及未触及槽位。内部 scratch 仅检查外部可见结果。实验框架 9 项单元测试通过。仿真退出时报告共享内存清理警告，复查本轮 210 个名称均已释放。

## 5. 交付与复现

候选在 `/home/zhangds/workspace/gdn_repro/experiment_data/prenorm_b4_104_hybrid/`。相对 P1-D 的 113 份源码仅更改 `source/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py`，第 4041 行为 B4 双行归一化，第 4157 行为权重准备与编译选项，第 4236 行选择内层调度。

- `p2a.patch` 为相对原始 torch_zeus 的完整补丁，含 P1 阶段多 batch 支持。 `p2a_from_p1d.patch` 为相对 P1-D source 的增量补丁。两者均通过 git apply --check。
- 汇总见 `p2afinal22_matrix.json`，原始凭据在 `torch_zeus/codex_work/gdn_git_merge_20261210/p2afinal22_b*`。原生产入口未替换，按约定仅推送评估文档。

以下命令依次复核已审计结果、检查逐行数据及编译信息、用新标签重跑全部 14 组。需保留本地 P0、P1-D 参考，CycleSim 需绑定本地 Unix socket。

```bash
cd /home/zhangds/workspace/gdn_repro
python-env/bin/python experiment_data/prenorm_b4_104_hybrid/verify.py p2afinal22
python-env/bin/python experiment_data/prenorm_b4_104_hybrid/rows.py p2afinal22
bash experiment_data/prenorm_b4_104_hybrid/run.sh p2a_repeat01
```

下一步建议进入 P2-B，先建立按 Head 打包的 B8 独立 Pre-Norm + GDN 基线，再接入 2+2 行融合。此前的 64,308 cycles 仅覆盖独立 GDN，不能直接作为融合总周期的对照。
