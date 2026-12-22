# GDN TP4 P1-B · B1 Pre-Norm 融合实测

2026-12-22 · Qwen3.5-9B · Zeus CycleSim · 普通场景连续两步

**B1 已支持 RMSNorm 和 Add RMSNorm 融合。** 基于 [P1-A B2 候选](GDN_TP4_PreNorm_P1A_B2融合实测_20261222.md) 实施。B1 一行只由 Core0 归一化，Core1 跳过归一化读写。两核经过同一个 barrier 后进入原有 GDN 101 调度。已保留 BF16 中间结果写出和重读。

## 设备周期

以下为每步 cycles。每种模式两步结果相同，显式传入 norm_out 和内部申请 scratch 的周期相同。分离执行时两次串行 launch 分别取最晚完成核，再求和。融合执行时取一次 launch 的最晚完成核。未计入主机发射、JIT、打包和校验。

| B1 模式 | 独立 Norm | 独立 GDN | [P0 分离](GDN_TP4_PreNorm_P0多Batch基线_20261222.md) | 融合 Core0 | 融合 Core1 | 每步节省 | 降幅 |
|---|---:|---:|---:|---:|---:|---:|---:|
| RMSNorm | 2,017 | 12,866 | 14,883 | **14,477** | 14,474 | 406 | 2.73% |
| Add RMSNorm | 1,757 | 12,866 | 14,623 | **14,307** | 14,304 | 316 | 2.16% |

相对单独 GDN，融合后分别增加 1,611 和 1,441 cycles。Add 的独立归一化已比普通模式快 260 cycles，融合后快 170 cycles，因而净收益比普通模式少 90 cycles。两核结束只差 3 cycles，不能据此推断 Core1 在前置屏障只等待 3 cycles。本轮关闭详细 Trace，无法单独量化等待成本。

## B1 的行归属与同步

1. 在 gdn_fused_tp4 入口将可融合 batch 扩展到 1、2、4。校验 hidden、residual、norm_out 时使用实际 batch。B1 的形状为 [1,4096]。
2. 在 sglang_norm_gdn_fused_tp4_kernel 中用编译期 BATCH=1 分支和运行期 program_id(0)==0 选择唯一生产核。普通 RMSNorm 调用 _norm_matrix_4096，使用 16×256 两级归约。Add 复用 ROWS_PER_CORE=1 的归一化函数，先将 hidden 与 residual 相加，按 BF16 舍入并写回 residual，再将舍入值用于 RMSNorm。
3. 核对两种模式生成的 kernel.ttir，归一化读写都在 scf.if 内。普通模式第 312 行、Add 模式第 310 行的首个 tt.zeus_barrier 均位于条件块外。Core1 不提前返回，避免漏同步或读取不存在的第二行。
4. 两核消费同一行 BF16 结果。B1、B2 由编译期表达式 100 + BATCH 选择 101 和 102，B4 仍传 0。JIT 元数据核对外层 BATCH、ADD、EPS 和 OFFSET。分离版另核对 GROUPED_GATE_IO=101。

## 为什么保留 14,477 cycles 的版本

首版 p1b22 直接复用 B2 的整行归约，普通 RMSNorm 只需 14,018 cycles，CPU 参考也通过。但与分离设备结果比较，第二步 norm_out 的 4,096 个 BF16 元素中有 1 个不同，最大绝对差 0.0078125。后续输出有 2,472 个元素不同，history 最大绝对差 0.03125，State 最大绝对差约 0.000341。递归状态会参与下一步，因此不能仅凭当前输出满足容差判断两版等价。

最终候选 p1bmat22 恢复分离版的两级归约。生成的 TTIR 先沿 axis=1、再沿 axis=0 求和。普通模式相比首版多 459 cycles，本次两步的所有可见结果与分离版完全一致，同时仍比 P0 分离调用节省 406 cycles。Add 版本沿用首版路径。验收脚本将设备之间的比较收紧为零容差，CPU 参考仍按原有标准。

## 验证范围

使用 TP4 单 rank 双核、balanced 权重、runtime-default、启动偏移 0/0、context 524288 的历史检查点、eps=1e-6、weight offset=1.0。每组复位初始状态，连续两步传递 history、State 及适用的 residual。B1 以 P0 分离版为对照，B2 以 P1-A 融合版为对照，B4 以 P0 融合版为对照。

| 最终候选 | 模式数 | 两步检查项 | RMSNorm / Add RMSNorm 周期 |
|---|---:|---:|---:|
| B1 融合，显式 norm_out | 2 | 26 | 14,477 / 14,307 |
| B1 融合，内部 scratch | 2 | 22 | 14,477 / 14,307 |
| B1 分离回归 | 2 | 26 | 14,883 / 14,623 |
| B2 融合回归 | 2 | 26 | 23,690 / 23,976 |
| B4 融合回归 | 2 | 26 | 55,480 / 56,260 |

最终候选 10 组共 126 项 CPU 检查、126 项设备零容差比较、44 条核完成记录均通过。CPU 参考最大相对 L2 为 0.00869。检查覆盖输出、history、State、未触及槽位、适用的 residual 以及显式 norm_out，内部 scratch 不直接读取。未测其他场景或真机。仿真器退出时有共享内存清理警告，复查两轮日志记录的 120 个名称，均已释放。

## 本地复现

工作区根目录为 `/home/zhangds/workspace/gdn_repro`。采用独立候选，生产入口和 P1-A 基线保留。以下命令分别复核已审计的数据和启动全新仿真。需要本地 P0、P1-A 基线以及可绑定 Unix socket 的 CycleSim 环境。

```bash
cd /home/zhangds/workspace/gdn_repro
python-env/bin/python experiment_data/prenorm_b1_matrix/verify.py p1bmat22
bash experiment_data/prenorm_b1_matrix/run.sh p1b_repeat01
```

- 推荐候选在 `experiment_data/prenorm_b1_matrix/`。首版 `experiment_data/prenorm_b1/` 仅用于归约对照。
- 源码相对候选目录位于 `source/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py`。相对 B2 只改此文件。完整补丁 `b1.patch` 还包含 P1-A 对归一化辅助函数的修改。增量补丁 `b1_from_b2.patch` 以 B2 候选为基础。两者均已用 git apply --check 校验。
- 汇总见 `p1bmat22_matrix.json`，原始证据位于 `torch_zeus/codex_work/gdn_git_merge_20261210/p1bmat22_b*`。按约定仅推送评估文档。
