# Qwen3.5-9B TP4 ｜ 五种 Batch 纯 JIT 融合交付验收

2026-12-28 · 单层 BF16 Decode · 双核 CycleSim · 普通场景 · context 524288 · 13 槽

**交付版本为 prenorm_jit。** 本次将 P3-F 中五种原生融合路径整理成独立的 JIT 集成包，验证原始冻结编译器兼容性。P3-F 和原交接包保留，不替换正式工具链。本轮不调整计算调度。

## 接口与边界

- 模型入口为 `qw35_9b.TP4Decode`，底层运行 `sglang_norm_gdn_fused_tp4_kernel`。仅接受 B1、B2、B4、B6、B8。B3、B5、B7 在发射前报错，删除此入口的补齐、拆分与分离执行分支。
- RMSNorm 与 Add RMSNorm 共用接口。传入 residual 时先按 BF16 边界更新残差并原地写回。调用返回 TP 归约前输出和前置归一化结果。每步只发射一次融合 Kernel。
- 权重沿用 `tp4_bs8_head`，每层绑定一次。卷积历史与 FP32 VK 状态在同一上下文中持续更新。调用方负责有效槽位、独占访问、流顺序和跨 rank 归约。
- 启动封装移除 `--l2-isolate-store-reloads`，保留其余编译选项和同步校验。进程使用 `ZECC_KERNEL_MODE=jit`，不加载 AOT 清单。交接包不带镜像和缓存。首次 JIT 仍需目标环境已安装匹配的运行库与编译工具。

## 原始编译器基线

| Batch | RMSNorm cycles | Add RMSNorm cycles |
|---|---:|---:|
| B1 | 12,950 | 12,740 |
| B2 | 20,611 | 20,904 |
| B4 | 37,786 | 37,954 |
| B6 | 60,725 | 60,468 |
| B8 | 78,519 | 78,351 |

每种组合从固定快照连续执行两步，慢核周期取两核最大值，两步一致。未计首次编译、宿主调度与 TP 归约，表内数据只用于建立兼容性基线。原始编译器摘要前缀为 `29102d737509`。同事的实际工具链版本仍需在模型环境核实。

## 交接与复验

相对工作区 `/home/zhangds/workspace/gdn_repro` 的文件如下。

| 文件 | 用途 |
|---|---|
| `gdn_tp4_prenorm_jit_integration.tar.gz` | 本次交接包 |
| `gdn_tp4_prenorm_jit_integration.tar.gz.sha256` | 包摘要 |
| `baselines/prenorm_jit/README.md` | 环境、参数及调用说明 |
| `baselines/prenorm_jit/main/source/sgl-kernel-zeus-triton/python/qw35_9b/gdn/` | 源码、TP4Decode 与 State 管理 |
| `experiment_data/prenorm_jit_native_20261228/` | 本地测试脚本、交接包解压副本与验证数据 |

交接包 SHA-256 为 `3f0270a38221306b177eadb5d1aff73e6fb6e483933134211ee82508c405e6cb`。在现有工作区复核本次结果可执行以下命令。

```bash
cd /home/zhangds/workspace/gdn_repro
sha256sum -c gdn_tp4_prenorm_jit_integration.tar.gz.sha256
cd experiment_data/prenorm_jit_native_20261228
python3 -B verify_jit.py test01
```

完整复跑用 `bash test.sh test02`，再执行 `python3 -B verify_jit.py test02`，需使用未占用的实验标签和支持本地 Unix socket 的环境。复验复用 P3-F 输入、CPU 参考和[四组对照实验](GDN_TP4_PreNorm_JIT编译器与SRAM调址四组对照_20261228.md)的 A 组结果。

## 本次验证范围

- 直接解压交接包，以原始冻结编译器和独立空缓存构建 10 个 JIT 特化。五种 Batch × 两种模式 × 两步，共 20 步、90 项 CPU 检查通过，最大相对 L2 为 0.008688，阈值 0.03。输出、归一化结果、完整 State、卷积历史及 Add 残差均与固化参考逐项摘要一致。
- 另起一个进程，每种模式使用同一状态池连续运行 B8 → B6 → B4 → B2 → B1。包含行顺序反转、槽 1 到 0 的复制、槽 0 到 10 的导出恢复。10 步、45 项 CPU 对照通过，最大相对 L2 为 0.011606。逐步检查未参与槽。CPU 使用上一步设备状态作为输入，未测长期独立累计误差。
- 共 30 步、30 次融合发射。10 次冷编译、10 次进程内命中、10 次跨进程磁盘命中、0 次 AOT 命中。通过 execve 及 JIT 元数据核对实际编译器、选项、源码和日志。10 个代码段及静态两步各核周期与原始编译器 A 组一致。
- 额外检查 B0、B3、B5、B7、B9，均在发射前拒绝。进程退出时发生共享内存清理告警，复核本次 36 个名称均无残留对象。

模型侧须在原先执行前置归一化的位置将未归一化的 hidden 和可选 residual 交给融合入口，避免再次执行独立 Norm 或 GDN。包内 sglang.patch 仅提供权重加载与独立投影参考。当前为参考加载器替身下的单层仿真，未在真实 SGLang 服务验证 Prefill 状态交接、多层并发、TP 归约或端到端精度与时延。
