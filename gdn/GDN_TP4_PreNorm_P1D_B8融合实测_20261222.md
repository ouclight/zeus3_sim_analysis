# GDN TP4 P1-D · B8 Pre-Norm 融合与五种 batch 回归

2026-12-22 · Qwen3.5-9B · Zeus CycleSim · ordinary 连续两步

**B8 普通 RMSNorm 融合为 74,770 cycles，Add RMSNorm 融合为 74,602 cycles。** 相比相同 balanced 权重布局的 [P0 分离基线](GDN_TP4_PreNorm_P0多Batch基线_20261222.md)，每步分别节省 1,944 和 1,535 cycles。此次交付为本地独立候选，保留原生产入口和各阶段对照。

## 1. B8 设备周期

| 模式 | 独立 Norm | 独立 GDN | 分离总计 | 融合 Core0 | 融合 Core1 | 净节省 | 周期降幅 |
|---|---:|---:|---:|---:|---:|---:|---:|
| RMSNorm | 6,172 | 70,542 | 76,714 | 74,661 | **74,770** | 1,944 | 2.53% |
| Add RMSNorm | 5,595 | 70,542 | 76,137 | 74,493 | **74,602** | 1,535 | 2.02% |

两步测得的周期相同。每次 launch 取最晚完成核。分离路径将两个串行 launch 的周期相加，融合路径每步只启动一次 sglang_norm_gdn_fused_tp4_kernel。计时不含 JIT、主机发射、权重打包或 CPU 比较。

两种模式的 Core1 都比 Core0 晚 109 cycles，与原独立 GDN 的核间终点差相同。融合相对独立 GDN 分别增加 4,228 和 4,060 cycles。前置同步、归一化结果的 BF16 写出与重读仍然保留。未采集详细 Trace，尚无法拆分各项对总周期的贡献。

## 2. 实现与边界

在 [P1-C](GDN_TP4_PreNorm_P1C_B6融合实测_20261222.md) 候选上仅修改 GDN 主文件。保留入口支持的五种 hidden 形状及共享参数校验。B8 的普通和 Add 两条路径复用两行分块函数，B6 普通模式继续使用 2+1 分块。

| 核 | 首块 | 第二块 | 相对 hidden 基址的元素偏移 |
|---|---|---|---|
| Core0 | Row0、1 | Row2、3 | 0、8,192 |
| Core1 | Row4、5 | Row6、7 | 16,384、24,576 |

每核加载一份归一化权重。每块形状为 2×4096，沿最后一维逐行做 FP32 平方和归约。令 gamma 为加过 offset 的权重，scale 为行均方加 eps 后的平方根倒数。

- 普通路径沿用分离版的 `(x * scale) * gamma`。
- Add 路径先将 hidden 和 residual 的 FP32 和舍入为 BF16，写回 residual，再将该值转回 FP32 计算 `(x * gamma) * scale`。两条路径保留各自乘法顺序以匹配对应的 BF16 舍入结果。
- 两核写出归一化结果后共同执行 barrier。B8 传入调度标记 8，B4 保留 0，其余分别为 101、102、106。JIT 元数据确认融合外层 BATCH、ADD、EPS 和 OFFSET，内层根据编译期分支选择调度标记。
- 在首个 barrier 前检查两种模式的 TTIR。核间步长为 16,384 个元素，同核块间步长为 8,192 个元素。每核两次读 hidden、两次写 norm_out，Add 路径另有两次 residual 读和两次写。末块覆盖到 Row7。逐行对比两步中全部八行的 norm_out、最终输出和适用的 residual，未发现差异。

## 3. P1 收尾验证

| 路径 | 对照 | RMSNorm | Add RMSNorm | 两步检查项 |
|---|---|---:|---:|---:|
| B8 融合，显式 norm_out | P0 分离 | 74,770 | 74,602 | 26 |
| B8 融合，内部 scratch | P0 分离 | 74,770 | 74,602 | 22 |
| B8 分离回归 | P0 分离 | 76,714 | 76,137 | 26 |
| B1 融合回归 | P1-B | 14,477 | 14,307 | 26 |
| B2 融合回归 | P1-A | 23,690 | 23,976 | 26 |
| B4 融合回归 | P0 融合 | 55,480 | 56,260 | 26 |
| B6 融合回归 | P1-C | 59,060 | 59,974 | 26 |

环境为 TP4 单 rank 双核，启动偏移 0/0，context 524288 的历史检查点，balanced 权重，runtime-default，eps=1e-6，offset=1.0。每组从相同基线复位，连续两步传递卷积 history、递归 State 和适用的 residual。仅验证普通场景，未覆盖非默认参数、其他场景或真机。

14 组测试共 178 项 CPU 校验、178 项设备零容差比较、64 条核完成记录全部通过。CPU 参考最大相对 L2 为 0.00869，设备对照最大绝对差为 0。检查覆盖输出、history、State、未触及槽位、适用的 residual 和显式 norm_out。内部 scratch 只检查外部可见结果。实验框架 9 项单元测试通过。退出时仿真器曾报告共享内存清理警告，复查本轮记录的 84 个共享内存名称均已释放。

B4 保留原融合版本，其周期仍高于 P0 分离路径的 40,717 / 40,856 cycles。此处的回归结论仅指 B4 相对原融合版没有新增回退。

## 4. 本地实现与复现

在 `/home/zhangds/workspace/gdn_repro/experiment_data/prenorm_b8_pair/` 下，候选文件为 `source/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py`。第 4021 行为分块归一化函数，第 4212 行为 B8 分支，第 4233 行选择下游调度。

- `b8.patch` 是相对原始 torch_zeus 的完整补丁，包含前序阶段的归一化共享函数调整。`b8_from_b6.patch` 是相对 P1-C source 的增量补丁。两者均通过 git apply --check。
- `p1d22_matrix.json` 保存汇总。原始记录位于 `torch_zeus/codex_work/gdn_git_merge_20261210/p1d22_b*`。按约定仅推送评估文档，候选和仿真数据留在工作区。

以下命令分别复核已审计的结果、逐行及 TTIR 检查、用新标签重跑全部 14 组。需保留本地前序基线，仿真需要允许绑定本地 Unix socket。

```bash
cd /home/zhangds/workspace/gdn_repro
python-env/bin/python experiment_data/prenorm_b8_pair/verify.py p1d22
python-env/bin/python experiment_data/prenorm_b8_pair/rows.py p1d22
bash experiment_data/prenorm_b8_pair/run.sh p1d_repeat01
```

## 5. P2 建议

优先为按 Head 打包的 B8 建立独立 Pre-Norm + GDN 对照，再把本次 2+2 归一化前缀接入同布局融合版。分别与同布局分离版及本次 balanced 融合版比较。此前 64,308 cycles 仅覆盖独立 GDN，未包含 Pre-Norm，不能直接作为本轮融合收益的分母。
