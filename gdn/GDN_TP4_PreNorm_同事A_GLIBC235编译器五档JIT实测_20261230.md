# GDN TP4 Pre-Norm 在同事 A 的 GLIBC2.35 工具链上的五档 JIT 测试

2026-12-30 · Qwen3.5-9B · TP4 单 rank · BF16 · 双核 CycleSim · ordinary

**建议用默认 ZBIN 0.1.0 的双核周期与同事 A 核对。** 已用交付包内的编译器和 CycleSim 测完五个 BS。BS=8 的 RMS 和 Add+RMS 两步平均分别为 **96,203.5** 和 **97,556 cycles**。两次独立冷编译得到的 20 步双核周期完全复现。

编译器、模拟器和指定的算子源码已确认来源。GLIBC2.35 包未提供同事 A 整套 torch_zeus 和 ZERT。为直接执行默认镜像，本次在隔离环境构建了支持 0.1.0 的运行时，未确认与模型服务器完全相同。对表时请先核对实际 ZBIN 版本、运行时、模拟器和是否启用 active_batch。

## 每步设备周期

每种组合连续执行两个 decode 步骤，第二步沿用第一步更新后的状态。每步取 Core0 与 Core1 的最大 cycles，然后取两步算术平均。RMS 表示仅做预归一化，Add+RMS 表示先原地更新残差再归一化，两者都与 GDN 融合。表内各组使用同事 A 的同一份源码。

| BS | 模式 | 默认第 1 步 | 默认第 2 步 | 默认 0.1.0 平均 | 兼容 0.0.6 平均 | 默认减兼容 |
|---:|---|---:|---:|---:|---:|---:|
| 1 | RMS | 16,611 | 16,611 | **16,611** | 16,610 | +1 |
| 1 | Add+RMS | 16,657 | 16,657 | **16,657** | 16,656 | +1 |
| 2 | RMS | 25,443 | 25,443 | **25,443** | 25,551 | -108 |
| 2 | Add+RMS | 25,656 | 25,656 | **25,656** | 25,738 | -82 |
| 4 | RMS | 49,278 | 49,225 | **49,251.5** | 49,163.5 | +88 |
| 4 | Add+RMS | 49,923 | 49,803 | **49,863** | 49,749 | +114 |
| 6 | RMS | 71,972 | 71,796 | **71,884** | 72,441 | -557 |
| 6 | Add+RMS | 72,908 | 72,858 | **72,883** | 73,440 | -557 |
| 8 | RMS | 96,239 | 96,168 | **96,203.5** | 95,234.5 | +969 |
| 8 | Add+RMS | 97,545 | 97,567 | **97,556** | 96,587 | +969 |

两列平均使用同一套新运行时和模拟器，兼容组仅增加 `--zbin-version=0.0.6`。BS=6 的默认格式在两种模式下均减少 557 cycles，BS=8 均增加 969 cycles。两组的 TTIR 逐字节相同，设备代码分别为 56,112 和 56,120 字节，两个镜像的入口指令不同。仅凭这次对照无法把全部周期差归因于某一条指令。

## 如何核对历史记录

[12 月 28 日同事 A 原版记录](GDN_TP4_PreNorm_同事A与当前纯JIT基线对照_20261228.md)使用旧工具链和旧模拟器。保持本次相同源码、输入与运行顺序，下表列出 BS=8 的分组对照。每行均为两步平均 cycles。

| 工具链 | CycleSim | JIT 与运行时 | 镜像格式 | RMS | Add+RMS |
|---|---|---|---|---:|---:|
| 冻结 | 旧 | 原版 | 0.0.6 | 88,050 | 89,008 |
| 冻结 | 新 | 原版 | 0.0.6 | 95,430.5 | 96,845 |
| A | 新 | 原版 | 0.0.6 | 95,234.5 | 96,587 |
| A | 新 | 新版 | 0.0.6 | 95,234.5 | 96,587 |
| A | 新 | 新版 | 0.1.0 | 96,203.5 | 97,556 |

冻结工具链配旧模拟器复现了历史 20 步的周期。冻结工具链的两组 TTIR、常量和设备代码逐字节相同，单独切换模拟器就使 BS=8 RMS 增加 7,380.5 cycles。保持新版模拟器、原运行时和 0.0.6 格式，再将整套编译工具换为同事 A 的版本，RMS 减少 196 cycles。历史差异主要随模拟器变化，不能直接解释成编译器回退。

## 模型集成需要对齐的环境

- 仓库实际目录为 `gdn_repro/`。JIT 直接编译 `gdn_repro/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py` 的 `sglang_gdn_fused_tp4_kernel`，源码 SHA-256 为 `9af16b76563edf76450a08911401e2b198ff308f08975e6d94d3c506f5e385d1`。
- 交付文件为 `GLIBC2.35/zeus-compiler/triton-3.6.0+git8ebe2f5a-cp312-cp312-linux_x86_64.whl`。构建流水线 8274，triton_shared 提交 `da486b2`，triton_qmnpu 提交 `8ebe2f5`。编译器位于 wheel 内 `triton/tools/zeus_bin/zeus-compiler`，SHA-256 为 `ee2da033065db76766ef3a3a46842547d6ba5d2e42d75a024a4b13672f098005`。
- 使用 `GLIBC2.35/zeus3sim-cycle/zeus3sim`，提交 `0ca1ee90`，SHA-256 为 `750cbb59cc7e72572aaef1b6190844c4b3a0f8d613a7333539a09dc922b8bba7`。双核启动偏移 `0,0`，启用 `ZEUS3SIM_LOCKFREE_LOCAL_WEIGHT_READS=1`。沿用现有仓库的 torch_zeus 主进程、SGL 调用逻辑和拓扑。宿主 glibc 2.31，实验使用独立挂载空间加载 Ubuntu glibc 2.35。主进程 Python 3.13，TTIR 编译子进程 Python 3.12，加载交付 wheel 的 Triton。未替换系统库或正式工具链。
- 本仓库原 JIT 加载器对默认产物报 `unknown zbin format`。本次从共享的 torch_zeus 运行时源码（实验目录 `rt010/`） 构建仿真版 ZERT，并将交付 wheel 中的 `libzecc_jit.a` 与原仓库的 JIT 适配对象重新链接。仅在隔离进程中挂载，未重编编译器。运行中读取已加载文件复核 SHA-256，ZERT 为 `77fbb70b17ed227cbc092544dff63639b24e69bab02a11360103870e263e4a0c`，JIT 扩展为 `3db7c354da1b8c65f1161dbd80813852025df1c4081f2a046ef38a6d0181048e`。
- 默认组指定 `ZEUS_REQUIRED_ZBIN_VERSION=0.1.0` 让运行时核验版本。原生镜像 63,152 字节，设备代码与首次默认编译的镜像一致。兼容镜像 62,220 字节。以下实际参数全部来自源码，未启用 `l2-isolate-store-reloads`。

```text
--preserve-vp-out-of-place
--inject-sync-verify-vp-out-of-place
--inject-sync-verify-reference-model
--enable-bank-conflict-padding
--incremental-inflight-replay=all
```

## 验证结果与范围

1. A 工具链默认组两次从空缓存启动，每轮仅编译一次、进程内命中 19 次，共启动 20 次融合 Kernel。运行时参数 rows 与 mode 选择 BS 和模式。两轮对应步骤的双核周期和全部张量摘要分别一致。开启严格 JIT，关闭 CPU 回退，无 AOT 命中。编译路径由 execve 日志、源码哈希、镜像与缓存比对确认。
2. 默认组每轮 90 项 CPU 参考检查均通过，覆盖输出、Norm、卷积历史、完整 State 和 Add 残差。检查有限值、atol=rtol=0.03、相对 L2 ≤ 0.03，实测最大相对 L2 为 0.008688。未参与槽保持不变，Add 残差原地更新通过。
3. 同一新版模拟器上，新旧工具链和两种镜像格式的 90/90 项逐字节一致。对历史冻结摘要，新模拟器各组均为 56/90 一致，差异涉及 State 20 项、输出 6 项、卷积历史 5 项和 Norm 3 项。切回冻结工具链与旧模拟器后为 90/90 一致。若模型集成要求与历史逐位一致，当前环境尚未达到该要求。
4. 采用 P3-F ordinary.pt，13 槽、context 524288、按 Head 打包，按实际 BS 运行。周期不含冷编译、框架调度、跨 rank 归约和模型服务开销。未测固定容量 8 的 active_batch 图回放或长序列。退出时出现共享内存清理告警，进程退出后复查本次命名的共享内存无残留。

## 本机复测

实验目录为 `/home/zhangds/workspace/gdn_repro/experiment_data/colleague_glibc235_20261230/`。主结果在 `default1/` 和 `default2/`，新版运行时的格式对照在 `newcompat/`。原运行时的默认格式加载失败证据在 `cold1/`，兼容组在 `compat/` 与 `compat_repeat/`，冻结工具链配新版与旧版模拟器分别为 `control/` 和 `reference/`。各目录有执行日志、编译命令与 dump，完整测量组另有 checks.json，汇总为 verified.json。

```bash
cd /home/zhangds/workspace/gdn_repro/experiment_data/colleague_glibc235_20261230
python3 -B verify.py
RUNTIME=v010 ZEUS_REQUIRED_ZBIN_VERSION=0.1.0 bash isolated.sh "rerun_$(date +%s)"
```

首条 Python 命令复核已保存的七轮测量与默认格式编译证据。最后一条启动一次独立空缓存复测，需允许 bwrap、strace 及本地 Unix socket。复测数据写入新目录，原始结果保持不变。
