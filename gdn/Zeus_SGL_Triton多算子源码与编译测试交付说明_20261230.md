# Zeus SGL Triton 多算子源码与编译测试交付说明

2026-12-30 · Linux x86-64 · 预编译 Zeus 工具链 · C++ CycleSim

此交付包供同事在另一台服务器查看、修改、编译和测试多个算子。使用统一的 pytest 入口选择算子和用例，也可运行自定义 Python 脚本。原 Pre-Norm + GDN 的冻结数据验收独立保留。

## 发给同事的文件

交付包通过 Git LFS 存放在本仓库的 `gdn/` 目录中。已有仓库的用户请先更新到包含此包的版本，在仓库根目录执行以下命令。获取文件的机器需要安装 Git LFS。

```bash
git lfs install --local
git lfs pull --include="gdn/zeus_sgl_triton_ops_20261230.tar.xz" --exclude=""
cd gdn
sha256sum -c zeus_sgl_triton_ops_20261230.tar.xz.sha256
```

若压缩包只有 134 字节，说明当前文件是 LFS 指针，请先完成 LFS 下载并确认校验通过。离线测试机只需接收以下两个文件，无需安装 Git LFS。无需再传旧 GDN 包，也无需复制原仓库、安装系统 Python 包或重新构建编译器。

- `zeus_sgl_triton_ops_20261230.tar.xz`，约 354.8 MiB，解压后约 1.4 GiB，占用空间以接收端文件系统为准。
- `zeus_sgl_triton_ops_20261230.tar.xz.sha256`，SHA-256 为 `12c0d1c068bf03e091e07dc1fd42deb91648d014974efa208b0c849fea6ba4b5`。

包内含内部源码、原生库和 GDN 测试数据，请仅向获得授权的同事分发。目标机器应有可执行的解压目录、可写的 /tmp 和 /dev/shm、Bash、tar、xz 及 GNU coreutils。需允许本地子进程、Unix socket 和共享内存。建议至少预留 3 GiB 磁盘空间，大模型用例另计。验证机使用 glibc 2.31，尚未登录同事的实际服务器验证。

## 接收端快速验收

在新建空目录中放入上述两个文件，使用普通用户运行。

```bash
set -e
sha256sum -c zeus_sgl_triton_ops_20261230.tar.xz.sha256
tar -xJf zeus_sgl_triton_ops_20261230.tar.xz
cd zeus_ops
sha256sum --quiet -c SHA256SUMS
./ops.sh smoke
```

预期出现 `SMOKE PASS`。首次校验覆盖 9,546 个文件，修改源码后出厂哈希自然会发生变化。通用入口会为每次命令创建新的缓存，可直接编辑源码后重跑。运行时从包内加载 Triton、PyTorch、torch_zeus、zecc_jit、SGL、ZERT、ZENL 和 ZCCL。

## 如何定位算子、编译和测试

- 源码在 `operators/sgl-kernel-zeus-triton/python/`。保留 common、glm53_flash、dsv4_flash、dsv41_flash、qw35_08b、qw35_35b、qw35_9b、qw36_35b、qw38_27b、qw38_flash_next 等目录。连同历史备份和包初始化文件共 1,065 个 Python 文件。
- 测试在 `operators/sgl-kernel-zeus-triton/tests/`，共 556 个 `test_*.py` 文件。使用相对于该项目的 tests 路径，参数化节点名包含中括号时加引号。
- `operators/example.py` 可作为自定义脚本模板。python 模式按解压根目录解析路径，运行前已启动本地模拟器并选择设备。
- `./ops.sh gdn combined 8` 走专项入口，使用独立的 `src/` 交付文件和冻结哈希。若要修改模型目录内的 GDN 实现，使用 test 或 python 入口。

```bash
# 列出指定文件的测试节点
./ops.sh collect tests/common/test_embedding.py

# 分别验证 GLM Embedding 和 DSV4.1 FP8 解码
./ops.sh test 'tests/common/test_embedding.py::test_embedding_bf16_lmem_two_core_single_index[index_dtype0-small-two-core]'
./ops.sh test tests/dsv41_flash/test_dsv41_engram_embedding.py::test_embedding_decode_all_fp8_codes_and_e8m0_edges

# 双模拟设备的 DSV4 测试
ZEUS_SIM_DEVICE_COUNT=2 ./ops.sh test 'tests/dsv4_flash/test_dsv4_embedding_contract.py::test_default_output_follows_noncurrent_input_device[repeat4-dtype0-2]'

# 运行自定义脚本
./ops.sh python operators/example.py
```

输出位于 `out/ops_*/`。从 run.log 检查 pytest 结果、`jit_cache_miss` 和 `jit_launch`。查看 dump 下的 metadata.json、kernel.ttir、kernel.zbin。summary.json 按实际发射记录 Kernel 名、各核周期和较慢核周期。一个用例可发射多个 Kernel，不能把用例数当作编译次数。

## 覆盖与限制

| 本次执行项 | 核查内容 |
|---|---|
| 常规测试收集 | 发现 8,094 项参数化用例，排除 backup、cyclesim_performance 和 hardware_validation。没有执行全部 8,094 项 |
| 四个基本用例 | Embedding、融合 Add RMSNorm、RoPE、Token ID 解析均检查 CPU 对照、冷编译、JIT 发射及实际参与执行的核 |
| 指定 pytest 节点 | DSV4.1 Engram FP8 解码通过。DSV4 Embedding 使用两个模拟设备运行，验证非当前设备上的输入与输出归属 |
| 自定义 Python | Token ID 示例输出为 `[101, 7, 103, 0]`，与 CPU 预期一致 |
| GDN 兼容性 | 保留专项入口。B1 combined 两种 Norm 共 18 项检查，分别为 12,950 和 12,740 cycles |

核数按各次发射判断。以本次四项基本测试为例，融合 Add RMSNorm 的输入只有一行，使用 Core 0。其余三项使用两个核。模拟设备数量与一个 Kernel 发射的核数是两个配置。

本包面向 `torch_zeus/sgl-kernel-zeus-triton` 的 Triton JIT 路径。保留原源码目录中个别算子的原生镜像。通用测试使用包内已编译的 Zeus 工具链，未为其他算子统一注入 GDN 的特定参数。单独的 triton-shared-opt、完整 LLVM 构建树、真机环境、完整模型权重均未包含。若其他用例依赖这些组件或额外的 Python 包，需按对应模型说明另行准备。模拟结束时可能出现共享内存清理提示，需在进程退出后核对相关对象。本次复验使用随隔离环境退出销毁的临时共享内存。

最终压缩包在未挂载原工作区、用户目录和共享盘的环境下解压，完成文件和链接校验、常规测试收集、四项冒烟测试和 GDN B1 回归。另在临时副本的 Token ID 源文件末尾添加注释后，通过自定义 Python 入口重新运行。编译记录中的源码路径和 SHA-256 对应更改后的文件，出现冷编译记录，输出检查通过。这个测试只验证编辑后会采用新源码，不改变交付包中的算子实现。
