# GDN 纯 JIT 异机复现精简交付评估

2026-12-30 · Pre-Norm + GDN · Qwen3.5-9B TP4 · BS 1、2、4、6、8

**建议给同事一个压缩包和一份 SHA-256 校验文件。** 对方用现成的 P4 编译器从 Kernel 源码冷编译并运行测试。两种模式共用同一个编译器，通过选项切换，无需重新构建编译器或安装 LLVM。解压后约 1.3 GiB，比[原先约 5.4 GiB 的清单](GDN_TP4_PreNorm_JIT编译与测试文件清单_20261230.md)减少约 76%。

## 1. 需要传递的文件

发送端在 `/home/zhangds/workspace/gdn_repro/` 下取以下两份文件。压缩包包含权重、原生库和内部编译器，请通过获授权的内部渠道传递。GitHub 仅存放评估说明。

| 文件 | 内容 |
|---|---|
| `gdn_tp4_prenorm_jit_portable_20261230.tar.gz` | 469,064,787 字节，约 447.3 MiB。含 README、源码、运行环境、预编译工具链、测试数据与验收入口 |
| `gdn_tp4_prenorm_jit_portable_20261230.tar.gz.sha256` | 整包校验值，前缀 `24d31b5c048b` |

## 2. 接收端操作

在 x86-64 Linux 的可写、允许执行文件的目录中操作。建议留出 3 GiB 空间，保证 /tmp 和 /dev/shm 可用，允许创建本地 Unix socket、子进程和共享内存。需要 Bash、tar、gzip 和 GNU coreutils。验证机 glibc 为 2.31，尚未在接收方实际服务器上执行。

```bash
set -e
sha256sum -c gdn_tp4_prenorm_jit_portable_20261230.tar.gz.sha256
tar -xzf gdn_tp4_prenorm_jit_portable_20261230.tar.gz
cd gdn_jit
sha256sum --quiet -c SHA256SUMS
./run.sh combined 8
```

B8 先看最终 PASS，预期 RMSNorm 为 73,195 cycles，Add RMSNorm 为 73,027 cycles。需要全量复现时再运行下列命令。

```bash
./run.sh both all
```

只要当前优化结果可运行 `./run.sh`。内存紧张时可用 `./run.sh both all --jobs 1`。每次新建独立输出目录，汇总在 `out/jit_*/模式/results.json`，日志和编译产物在对应 Batch 目录。每个全档模式应显示 135 checks、10 cold compiles、30 launches。

## 3. 具体省去哪些内容

| 原交付依赖 | 精简方式与边界 |
|---|---|
| 三条编译器路径 | 只保留 P4 `zeus-compiler`，SHA-256 前缀 `ab5833691d78`。report 保留原布局，combined 启用并行感知分配。冻结编译器及兼容启动脚本检查的旧版均可省去 |
| 独立 `triton-shared-opt` | 本路径由 zecc 生成 TTIR，再调用 zeus-compiler。去掉这个约 1 GiB 的程序后前端仍会提示未找到工具。该提示仅限本包已验证路径，不宜推广到其他 Triton 算子 |
| Triton 前端和其他后端 | 对打包副本的 libtriton.so 去调试信息，约 1 GiB 降至 201 MiB。保留 Python 后端发现所需模块，省去 CUDA 大型工具和调试组件 |
| Python 和框架 | 保留 CPython 3.13.12、torch 2.10.0+cpu、NumPy、必需包和 torch_shm_manager。SGL 入口精简到 JIT 注册和原生扩展加载 |
| 仿真及通信 | 保留 C++ CycleSim、拓扑、torch_zeus、zecc_jit、SGL 原生扩展和 ZERT、ZENL、ZCCL。去掉 Python 功能模拟器。即使单 Rank 运行也保留 libzccl.so.0 |
| 测试和审计 | 保留 ordinary.pt、CPU 参考、gold.json、原始双核周期与代码段哈希。以精简入口替代旧实验脚本的历史源码白名单、旧镜像和 strace 追踪。包中无预生成的 ZBIN 和 JIT 缓存 |

保留的目录为 `bin/`、`lib/`、`modules/`、`python-env/`、`src/`、`check/`。完整文件级校验表在包内 `SHA256SUMS`。算子仍为 `src/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py`，源码 SHA-256 前缀 `ea2132adfa77`。

## 4. 对照结果和适用范围

在本机用独立挂载环境屏蔽原工作区、用户目录和 /DATA210。两种模式都从空缓存编译，各 10 个特化、30 次发射、135 项数值检查。核对了冷编译、第二步缓存命中、换档进程的磁盘缓存命中、状态槽位、输出及历史状态。逐核周期和代码段哈希与既有记录一致。以下为单次融合发射的慢核周期。

| BS | report RMSNorm | combined RMSNorm | report Add RMSNorm | combined Add RMSNorm |
|---|---:|---:|---:|---:|
| 1 | 12,950 | 12,950 | 12,740 | 12,740 |
| 2 | 20,611 | 20,611 | 20,904 | 20,904 |
| 4 | 37,786 | 37,783 | 37,954 | 37,951 |
| 6 | 60,725 | 56,835 | 60,468 | 56,577 |
| 8 | 78,519 | 73,195 | 78,351 | 73,027 |

另将压缩包解压至不同路径，核对 6,980 个文件后运行 B8 优化配置。两种 Norm 的连续两步共 18 项检查通过，代码段和双核周期与预期一致。仿真退出时曾出现共享内存清理提示，本次采用随隔离环境退出销毁的临时 /dev/shm。

**适用范围**　目标是复现已交付的 Pre-Norm + GDN 普通场景。report 已对齐冻结版十个特化的代码段和性能，使用的是 P4 编译器。若要调查冻结编译器本身、核验原始编译器二进制身份、全量追踪工具调用或开展其他算子开发，请保留原方案。本包对源码和代码段执行严格哈希校验，直接改写源码将触发验收失败。
