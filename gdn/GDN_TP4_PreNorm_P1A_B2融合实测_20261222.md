# GDN TP4 P1-A · B2 Pre-Norm 融合实测

2026-12-22 · Qwen3.5-9B · CycleSim · 普通场景连续两步

**B2 两种融合模式均通过。** 相比[分离基线](GDN_TP4_PreNorm_P0多Batch基线_20261222.md)，RMSNorm 每步节省 1,409 cycles，Add RMSNorm 每步节省 350 cycles。现有 B4 融合和 B2 分离调用的实测周期及输出均未变化。实现位于独立候选目录，原始 P0 和生产入口保持不变。

## 1. 设备周期与对照

| B2 模式 | 独立 Norm | 独立 GDN | 分离总计 | 融合 Core0 | 融合 Core1 | 融合总计 | 节省 | 降幅 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| RMSNorm | 2,758 | 22,341 | 25,099 | 23,690 | 23,687 | **23,690** | 1,409 | 5.61% |
| Add RMSNorm | 1,985 | 22,341 | 24,326 | 23,976 | 23,973 | **23,976** | 350 | 1.44% |

分离时对串行的两个 launch 分别取最晚完成核，再相加。融合时每步只有一个 launch，取最晚完成核。两步结果相同。显式传入 norm_out 和内部申请 scratch 得到相同的周期。此处只统计设备周期，不含主机发射、编译、权重准备和验证。

Add 模式收益较小，可以从两个端点解释。独立 Add 路径已经比普通 RMSNorm 少 773 cycles，融合 Add 路径又比普通融合多 286 cycles，合计使净收益减少 1,059 cycles。相对独立 GDN，两个融合版本分别增加 1,349 和 1,635 cycles。这些差值包含调度变化。本轮未采集详细 Trace，无法分解为 VP、写回和 barrier 的各自耗时。

## 2. 实现

- 在 gdn_fused_tp4 中放开 B2，保留 B4。共享 validate_pre_norm 默认仍校验 B4，仅 GDN 传入实际 batch。约束 hidden、residual、norm_out 的形状、设备及 BF16 类型。
- 归一化辅助函数 pre_norm_write_tp4 增加编译期 ROWS_PER_CORE，默认两行，B2 取一行。Core0 访问第 0 行，Core1 访问第 1 行。地址、块范围、循环和预取上界都按行数计算。Add 先将加和舍入至 BF16 并写回 residual，再用该值做归一化。
- 两核写出 BF16 归一化结果后执行一次前置 barrier。两核各自的输入投影都需要两行数据。没有移除这个同步，也没有消除中间张量写读。
- 融合 kernel 用 BATCH=2 选择 GROUPED_GATE_IO=102，沿用 B2 的卷积权重准备及已有编译选项。B4 仍选 0，普通路径继续使用 packed_pre_norm_rows。JIT 元数据确认 BATCH、ADD、EPS、OFFSET，内层 102 由源码的编译期分支确定。

## 3. 验收

| 测试 | 组数 | 两步 CPU 校验数 | 对照结果 |
|---|---:|---:|---|
| B2 融合，显式 norm_out | 2 | 26 | 与 P0 B2 分离版最大绝对差 0 |
| B2 融合，内部 scratch | 2 | 22 | 可见结果与 P0 最大绝对差 0 |
| B2 分离回归 | 2 | 26 | 25,099 / 24,326 cycles，数值不变 |
| B4 融合回归 | 2 | 26 | 55,480 / 56,260 cycles，数值不变 |

8 组共 100 项 CPU 校验、100 项设备结果交叉比较和 40 条核完成记录通过。检查最终输出、history、State、未触及槽位、适用的 residual 和显式 norm_out。内部 scratch 无法直接读取。CPU 参考最大相对 L2 为 0.00869，阈值 0.03，未触及槽位及 residual 要求精确一致。设备结果相对 P0 最大绝对差均为 0。原实验框架 9 项单元测试通过。

使用 P0 的 context 524288 历史检查点、ordinary、TP4 单 rank 双核、balanced 权重、启动偏移 0/0、runtime-default、eps=1e-6、offset=1.0。未覆盖其余场景、非默认参数或真实硬件。退出时仿真器提示创建进程尚存活，复查本轮记录的 48 个共享内存名称均已释放，临时登记文件仍在本地。

## 4. 本地复现

从 /home/zhangds/workspace/gdn_repro 执行。第一条命令复核已审计结果，第二条用新标签重跑 8 组。需保留 P0 结果，仿真时需允许本地 Unix socket。

```bash
python-env/bin/python experiment_data/prenorm_b2/verify.py p1a22
bash experiment_data/prenorm_b2/run.sh p1a_repeat01
```

- 候选源码在 `experiment_data/prenorm_b2/source/sgl-kernel-zeus-triton/python/qw35_9b/` 下的 `gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py` 和 `norm/sgl_rmsnorm_triton.py`。
- 本地 `experiment_data/prenorm_b2/b2.patch` 以工作版 torch_zeus 为根，已通过 git apply --check。汇总为同目录的 `p1a22_matrix.json`。原始证据保存在 `torch_zeus/codex_work/gdn_git_merge_20261210/p1a22_b*`。
- 本次仅推送评估文档，源码、补丁和测试产物保留在工作区。

下一步建议沿用该候选开展 B1。仅 Core0 归一化并写出唯一一行，Core1 跳过归一化访存，两核均参与 barrier，再进入 101 调度。分离对照为 14,883 和 14,623 cycles。
