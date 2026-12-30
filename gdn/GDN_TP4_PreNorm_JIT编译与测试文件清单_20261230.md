# GDN TP4 Pre-Norm 纯 JIT 编译与测试文件清单

2026-12-30 · Qwen3.5-9B · 单 Rank 双核 CycleSim · BS 1 / 2 / 4 / 6 / 8

**只复制编译器、torch_zeus 和 runtime，无法直接跑通现有测试。** 还要带上 Triton 和 Zeus 后端、三个 CPython 扩展、ZENL、ZCCL、仿真器及拓扑、测试数据与验收脚本。当前配置有一项容易漏掉的外部依赖 `libzccl.so.0`。

- [可供 rsync 直接读取的 76 项文件与目录清单](GDN_TP4_PreNorm_JIT_20261230.files)。以 `gdn_repro/` 为根，按第 3 节的命令复制、排除冗余组件、补库和重建链接。清单含递归目录，76 是路径条目数。
- 范围为使用预编译工具链把算子源码编译成 ZBIN，并执行正确性、状态和双核性能测试。包含冻结版和 P4 两条路径。重新构建编译器和采集详细 Trace 的增量依赖见第 6 节。
- 实测副本约 **5.4 GiB**。这是按现有启动和审计脚本整理的可用集合，保留部分整目录以降低漏项风险。仅复制本文件或下载 GitHub 文档不会取得二进制、数据或源码。

## 1. 从源文件到性能结果

| 环节 | 需要保留的文件或目录 | 作用 |
|---|---|---|
| 算子入口 | `prenorm_jit_single/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py` | 包含打包、状态管理、调度和融合 Kernel，实际发射名为 `sglang_norm_gdn_fused_tp4_kernel` |
| Python 运行环境 | `python-env/bin/python{,3,3.13}`、`python-env/lib/`、`python-env/share/terminfo/` | CPython 3.13.12、PyTorch 2.10.0+cpu、NumPy 和本地运行库。排除与本次 CPU 仿真无关的 CUDA 大包和旧 editable 路径 |
| Triton 前端 | `triton_qmnpu/python/triton/`、清单列出的 `third_party/` 子目录 | Triton 3.6.0，含 `_C/libtriton.so`。保留相对软链接和目标 |
| Zeus 后端 | `triton_shared/backend/`、`triton_shared/tools/zecc/`、`triton_shared/zeus_compile.py` | 提供 `triton.backends.triton_shared.language`、`pe_dot` 和 `triton.tools.extra.zecc.gen_ttir` 等 |
| 编译工具 | `frozen_toolchain/triton_shared/tools/` | 包括 `zecc`、`triton-shared-opt`、冻结版 `zeus-compiler`，以及 Triton 工具链接目标。启动脚本会检查工具路径 |
| 框架与 JIT | `torch_zeus/torch_zeus/`、`torch_zeus/sgl-kernel-zeus-triton/python/` | PyTorch 设备接入、JIT 缓存、SGL 后端注册。下表列出三个原生扩展 |
| Runtime | `torch_zeus/runtime/build/libzert.so`、`torch_zeus/zenl/build/libzenl.so` 及 `libzenl.so.0`、额外补入的 `libzccl.so.0` | 运行时、ZENL 及扩展链接依赖。保留 SONAME 链接 |
| 仿真 | `cycle-sim/zeus3sim`、`sim_support/Zeus3FunctionalSimulator/`、`torch_zeus/zeus_sim_run/` | 由 SharedSimDaemon 启动 local-cpp，拓扑在 `topologies/zeus3_ps1_topology.json`。功能模拟器目录按现有环境变量保留 |
| 环境与入口 | `torch_zeus/tools/activate_torch_zeus_vcs.sh`、`baselines/prenorm_p3f/env.sh`、`torch_zeus/codex_work/gdn_git_merge_20261210/benchmark.py` | 配置库路径、关闭 CPU 回退、检查 CycleSim 和编译器、提供工具定位与哈希函数 |

三个扩展均使用 `_C.cpython-313-x86_64-linux-gnu.so` 这一文件名，不能平铺到同一目录。

| 扩展所属目录 | 缺少时的影响 |
|---|---|
| `torch_zeus/torch_zeus/` | `torch_zeus._C` 无法加载，Zeus 设备不可用 |
| `torch_zeus/torch_zeus/python/zecc_jit/` | 原生 JIT 接口无法导入 |
| `torch_zeus/sgl-kernel-zeus-triton/python/` | SGL 注册的后端模块不可用 |

### 三个编译器路径为何都保留

下文用 `O` 表示 `experiment_data/prenorm_jit_opt_20261228`。实际编译路径可从新实验的 `<标签>/<BS>/exec.log` 中检查成功的 `execve` 调用。

| 路径 | SHA-256 前缀 | 现有脚本的使用方式 |
|---|---|---|
| `frozen_toolchain/triton_shared/tools/zeus-compiler/zeus-compiler` | `29102d737509` | `trial.py` 实际编译，P4 启动和审计也核验它 |
| `O/p4v2build/zeus-compiler` 和同目录 `sha` | `ab5833691d78` | `p4v2_trial.py` 实际调用，实验脚本将 `combined` 转成 `--l2-parallel-plan=combined` |
| `toolchain/gdn_20261221/bin/zeus-compiler` | `f131dcb08e83` | 激活脚本检查并设为初值，两个入口随后分别覆盖。仅因兼容启动脚本保留 |

## 2. 测试和验收额外读取什么

当前使用 Pre-Norm + GDN 入口。仓库根目录的 `run_a.sh` 和 `verify_bundle.sh` 对应历史 70,542 cycles 的非融合 A 环境，自测请用第 4 节入口。

| 文件 | 用途 |
|---|---|
| `baselines/prenorm_p3f/ordinary.pt` | 约 140 MiB，含权重、输入、历史、State 和槽位。无需整套模型权重 |
| 同目录 `cpu_reference.py`、`gold.json` | CPU 参考和冻结输出哈希，覆盖 output、norm、conv、state 及适用的 residual |
| 同目录 `verify.py`、`main/plan.json`、`main/source/` | 审计导入时即核验历史源文件哈希，即使当前执行纯 JIT 也需要 |
| `experiment_data/prenorm_single_eval_20261228/probe01/accepted.json` | 冻结源码、编译器身份与基线周期 |
| 同目录下 `baseline02/{1,2,4,6,8}/dump/<key>/` | 每种特化各保留 `metadata.json`、`kernel.ttir`、`kernel.zbin`。这 30 个文件用于对照签名、参数、IR 和代码段，不作为启动镜像 |
| `frozen_toolchain/compiler_source/ci/zeus518_zbin.py` | 解析并检查 ZBIN 重定位 |
| `O/trial.py`、`launch.sh`、`run.py`、`audit.py`、`switch_case.py` | 冻结编译器的实验入口及跨 Batch 切换。P4 也会导入 trial 并读取 switch_case |
| `O/p4v2_{trial,run,audit}.py`、`O/p4v2_launch.sh`、`O/p1a_src/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py` | P4 入口及其源码白名单检查。P1-A 源码也会被读取，默认编译对象仍是交付单文件 |

**两个迁移陷阱**

1. 原环境的 `torch_zeus._C` 在 ELF 依赖中声明了 `libzccl.so.0`。本机进程映射证实它加载了 `/DATA210/Application/chenkc/torch_zeus_deps/zccl/lib/libzccl.so.0.1.0`。屏蔽共享盘后，即使只跑单 Rank 也会报缺库。按下文复制实际库到副本，保留加载器需要的文件名。若在有原共享盘的机器上验收，旧 RPATH 仍可能优先命中共享盘，建议用第 4 节的隔离方法检查。
2. 原环境的 `O/runtime` 指向旁边实验目录，内层 `sgl_kernel_zeus_triton` 又指向原工作区绝对路径。副本中直接建立本地目录和相对链接。这里是 Python 包名映射，设备运行库另在 `torch_zeus/runtime/build/`。

## 3. 按清单组装副本

在有源文件和 ZCCL 库的机器上执行。需要 GNU/Linux x86-64、Bash、rsync、GNU coreutils、find 和支持 `--seccomp-bpf` 的 strace。当前验证机 glibc 2.31。目标盘需允许执行本地二进制，运行时需允许 Unix socket、共享内存和跟踪本次启动的子进程。建议先留出 7 GiB 以上空间，完整 Trace 另计。

以下命令放在同一个 Bash 会话中运行。先把 `D` 设为**尚不存在**的绝对路径。若要搬到其他机器，先组装完，再保留软链接和执行位复制整个副本。原仓库及冻结工具链无需修改。

```bash
D="$HOME/gdn_jit_check"
set -euo pipefail
R=/home/zhangds/workspace/gdn_repro
L=/home/zhangds/zeus3_sim_analysis/gdn/GDN_TP4_PreNorm_JIT_20261230.files
Z=/DATA210/Application/chenkc/torch_zeus_deps/zccl/lib/libzccl.so.0
O=experiment_data/prenorm_jit_opt_20261228
: "${D:?请预先设置新目录的绝对路径 D}"
[[ "$D" == /* && ! -e "$D" && ! -L "$D" ]]
test -r "$L"
test -r "$Z"
mkdir -p "$D"
rsync -arR --no-owner --no-group --files-from="$L" \
  --exclude=__pycache__ --exclude='*.pyc' --exclude='.git' --exclude='__editable__*' \
  --exclude='/python-env/lib/python3.13/site-packages/nvidia/' \
  --exclude='/python-env/lib/python3.13/site-packages/cusparselt/' \
  "$R/" "$D/"
cp -L "$Z" "$D/torch_zeus/runtime/build/libzccl.so.0"
mkdir -p "$D/$O/runtime"
ln -sr "$D/torch_zeus/sgl-kernel-zeus-triton/python" "$D/$O/runtime/sgl_kernel_zeus_triton"
```

在副本根目录校验关键文件。以下是本次实测版本的 18 项校验值。不同工具链的哈希需要单独建立基线。

```bash
set -euo pipefail
cd "$D"
O=experiment_data/prenorm_jit_opt_20261228
test -z "$(find . -xtype l -print -quit)"
test -z "$(find . -type l -lname '/*' -print -quit)"
(
  sha256sum -c <<'HASHES'
ea2132adfa77447adcd819b6880bbf38c4366db693daa890c47947bbe51846d6  prenorm_jit_single/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py
7695567cdf81b9c775ca1e082ba5b0ec058499679be9eb09f31f649cb3380b09  python-env/bin/python3.13
c456da329497e46192325d3b79341954f2dd0d1b556310d41a5553a7342d6053  triton_qmnpu/python/triton/_C/libtriton.so
2d83ebc68c675eddea8f928b99f9fb8a840981e75dfca96d1ca8176c1ae5e593  frozen_toolchain/triton_shared/tools/zecc/zecc
e21194b25a6721a36eb41016169f64d5c615eebb481050e4b2e8aa8a3acfd590  frozen_toolchain/triton_shared/tools/triton-shared-opt/triton-shared-opt
29102d73750956d09f64698908b6a47b34d306266763767dbbb5fea55668f44e  frozen_toolchain/triton_shared/tools/zeus-compiler/zeus-compiler
f131dcb08e83e562c92bad2eb1745fecb1ba563d76ba8ed796c71deeb3c8ba59  toolchain/gdn_20261221/bin/zeus-compiler
ab5833691d7883234f61fe9f47124aca1baa45b84dfe7afac632164913cb2493  experiment_data/prenorm_jit_opt_20261228/p4v2build/zeus-compiler
27b40ddc71a9b334ab10ef7c6d60ea7f60f0ab8b8341f3a8dda7ffc4237a7807  torch_zeus/torch_zeus/_C.cpython-313-x86_64-linux-gnu.so
111cb40663145303408291e40104cf9158d0047e1dfd880c11cf8821ea9c539a  torch_zeus/torch_zeus/python/zecc_jit/_C.cpython-313-x86_64-linux-gnu.so
deceb0264f86f6f1a3dbb8830dbd979bd99d55009775ffaa10c44d083b52207d  torch_zeus/sgl-kernel-zeus-triton/python/_C.cpython-313-x86_64-linux-gnu.so
bb9b43ac0be44a741ac7c5228d0141a4107f418f8d7402345084b6bfc9490cad  torch_zeus/runtime/build/libzert.so
fb93f61c2f4feb46aca91d7903aefe97a9b7dac3c2908bca4972605c7c3a408a  torch_zeus/runtime/build/libzccl.so.0
ce58316cf79b521196fe36279e799148df58a9e289f57525694accbd3657701c  torch_zeus/zenl/build/libzenl.so
a4d55cf8a2917d12c2d5850903bdb096544c8b69467882b0fa5353b73f9209f6  torch_zeus/zeus_sim_run/topologies/zeus3_ps1_topology.json
058456aa408ef05231f34ba3e711db001daec037e6e1e0ffec5a8b25355789c7  cycle-sim/zeus3sim
6469b0fab2e71aa0f5aeb238c8680374f666040465e0b5cd07a93db66b2c5681  baselines/prenorm_p3f/ordinary.pt
4e75dbccdf39daf2d901b2ce5bdcf8aee6380f60234161fb0ca4bdc84dd78115  baselines/prenorm_p3f/gold.json
HASHES
)
```

## 4. 编译和运行

普通场景下每个 Batch 执行 RMSNorm 和 Add RMSNorm 各两步，再做 8 → 6 → 4 → 2 → 1 的连续切换。全档脚本会并发启动五个进程，建议两版顺序执行。测试标签作为输出目录名，重复运行需换新标签。

以下函数使用 `bwrap` 让测试只看到副本和宿主系统目录。没有挂载原工作区或 `/DATA210`。请用单独的普通目录作为副本目录，避免在其下挂载其他文件系统。隔离验收需允许用户命名空间并安装 bubblewrap。若目标机器本来就没有共享盘，可改用后面的直接运行方式。

```bash
O=experiment_data/prenorm_jit_opt_20261228
run_gdn_isolated() {
  env -i PATH=/usr/bin:/bin LANG=C.UTF-8 USER="${USER:-gdn}" HOME=/tmp \
    ZEUSHIGH_L2_PARALLEL_PLAN=combined \
    bwrap --ro-bind /bin /bin --ro-bind /usr /usr --ro-bind /lib /lib \
      --ro-bind /lib64 /lib64 --ro-bind /etc /etc --ro-bind /sys /sys \
      --proc /proc --dev /dev --tmpfs /dev/shm --tmpfs /tmp \
      --bind "$D" "$D" --chdir "$D/$O" -- "$D/python-env/bin/python" -B "$@"
}
run_gdn_isolated trial.py boxref all
run_gdn_isolated p4v2_trial.py boxp4 all
```

直接运行方式如下。两个入口分别选择冻结版和 P4，`combined` 只由 P4 脚本转成编译参数。仅测试某一档时可把 `all` 换成 1、2、4、6 或 8，此时不做跨档验证。

```bash
cd "$D/experiment_data/prenorm_jit_opt_20261228"
"$D/python-env/bin/python" -B trial.py ref01 all
ZEUSHIGH_L2_PARALLEL_PLAN=combined "$D/python-env/bin/python" -B p4v2_trial.py p401 all
```

## 5. 如何判定通过

每组应有 10 个冷编译特化、30 次发射、135 项张量检查。连续两步匹配 CPU 参考及冻结哈希，切换时复用缓存并核对槽位、指针和数值。查看 `O/<标签>/results.json` 的 `checks`、`max_rel`、`images`、`cases`。逐核周期取 `cases` 中两核的较大值。若无 results.json，优先看 `<标签>/<BS>/run.log` 和 `exec.log`。

在本机新目录中按清单组装副本，使用独立缓存。隔离环境屏蔽原工作区和 /DATA210，未挂载其他用户目录。两组各通过 135 项检查，十种特化的机器码代码段和 30 次发射的逐核周期分别与此前的对照和 P4 记录一致。下表取单次发射的慢核 cycles。

| Batch | 冻结 RMSNorm | P4 RMSNorm | 冻结 Add RMSNorm | P4 Add RMSNorm |
|---|---:|---:|---:|---:|
| 1 | 12,950 | 12,950 | 12,740 | 12,740 |
| 2 | 20,611 | 20,611 | 20,904 | 20,904 |
| 4 | 37,786 | 37,783 | 37,954 | 37,951 |
| 6 | 60,725 | 56,835 | 60,468 | 56,577 |
| 8 | 78,519 | 73,195 | 78,351 | 73,027 |

验证限定为上述主机、普通场景与现有二进制。跨主机还需核对 CPU 指令集、glibc、动态库兼容性和容器权限。若出现 PTRACE_TRACEME 权限错误，应在允许跟踪自己子进程的环境里运行现有审计脚本。

本轮仿真退出时出现过共享内存清理提示。隔离命令为每组创建临时 `/dev/shm`，随隔离环境退出销毁。普通主机直接运行时，若出现提示，可在进程退出后按日志中的对象名复核。

## 6. 哪些内容可以省，哪些需要另外准备

- **只跑冻结版**可去掉清单第 7 组。只跑 P4 仍需第 6 组中的 `trial.py` 和 `switch_case.py`，且要保留冻结编译器和第 5 组审计数据。无须复制历史优化目录、旧缓存、AOT bundle、完整 LLVM 工程或整套模型。
- **修改 Kernel 后测试**时，保留交付原件供哈希校验。冻结入口支持 `trial.py <新标签> 8 --source /绝对路径/候选.py`。P4 审计仅接受交付版和 P1-A 两个源码哈希，新候选需先独立登记预期源码和参数。现有测试也要求冻结数值哈希，数学上近似等价的输出仍可能未通过。
- **采集详细 Trace**需另带 `O/summary.py`、`O/inspect_trace.py`、`$HOME/.codex/skills/zeus-operator-optimize/scripts/trace_compare.py` 和 gzip。当前脚本按用户主目录定位最后一项，隔离时也要显式提供这个文件。普通验收无需它们。
- **重新构建 P4 编译器**需要 `O/p4v2build/` 下的 `build.py`、`options.inc`、`report.inc`、`pe.inc`、`stores.inc`，以及冻结的 `AddressAllocation.cpp`、`experiment_data/diagnostics/jit_layout/{commands,link.json}` 和配套对象文件。已有补丁为 `O/p4v2build/l2-parallel-plan.patch`。当前构建命令还引用共享 LLVM/MLIR、Triton 头文件、构建树和链接库，例如 `/DATA210/Application/liumx/llvm-project/build/bin/clang++`。本清单验证的是用现成编译器编译算子，未验证离线重编编译器、torch_zeus 或 runtime。
- **模型集成**若已有兼容运行环境，可单独交付算子源码及集成说明。运行自测用的 fixture、冻结审计文件和 CycleSim 无需放到模型执行链路中。
