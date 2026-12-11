你的思路是对的，但建议调整为：

> 先用文档建立全局地图，再沿 B8 专用执行路径阅读源码，最后用 baseline 和 trace 验证理解。

不要从源码第一行开始通读。这个文件包含通用路径、兼容路径和多个历史优化分支，线性阅读效率很低。

建议按以下顺序。

1. 先读复盘文档，明确优化结论和边界

重点阅读：

[GDN_TP4_BS8_百万级到7万cycles优化复盘_20261210.md (line 1)](/home/zhangds/workspace/gdn_repro/GDN_TP4_BS8_百万级到7万cycles优化复盘_20261210.md:1)

先回答三个问题：

- 原始百万级 cycles 主要耗在哪里？
- 哪些优化改变了数据布局、访存方式和执行调度？
- 哪些结果是同一 fixture、同一工具链下的可比结果？

需要特别注意：文档明确说明最终收益来自 layout、fusion、scheduling 等组合优化，不能简单归因于某一个 transpose、某一个 barrier 或某一次 launch 合并。文档中的历史数字应当视为“设计背景和优化假设”，最终仍要以 `functional.json`、`accepted_performance.json`、trace 和 JIT metadata 为准。

1. 再理解算子的功能和数据流

当前 A baseline 是：

- 输入：BS8、hidden size 4096 的 BF16 hidden states
- 中间结果：输入投影产生 q/k/v、z、gate、beta
- 中间计算：4-tap convolution、q/k normalization、recurrent state 更新
- 输出：RMSNorm、SiLU gate、output projection
- 持久化数据：conv history 和 recurrent VK state
- 最终输出：形状回到 `[8, 4096]`

可以把它理解成：

```
hidden states
    ↓
input projection
    ↓
q/k/v + z + gate + beta
    ↓
4-tap convolution
    ↓
q/k normalization
    ↓
recurrent state read/update/write
    ↓
normalization + gate
    ↓
output projection
    ↓
hidden states
```

这里最重要的是：这不是一个只读输入、只写输出的普通矩阵乘算子。它还会修改历史状态。因此正确性不仅包括最终输出，还包括：

- conv history
- recurrent state
- 不同 slot 的状态隔离
- 多 step 连续执行后的状态演化

1. 源码只看当前 B8 的实际路径

建议优先阅读这些位置：

- 公共 wrapper：[sgl_gdn_fused_tp4_kernel.py (line 4042)](/home/zhangds/workspace/gdn_repro/torch_zeus/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py:4042)
- Python wrapper 和编译参数：[同一文件 (line 4057)](/home/zhangds/workspace/gdn_repro/torch_zeus/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py:4057)
- B8 专用调度：[同一文件 (line 3816)](/home/zhangds/workspace/gdn_repro/torch_zeus/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py:3816)
- B8 ABI 选择逻辑：[同一文件 (line 3980)](/home/zhangds/workspace/gdn_repro/torch_zeus/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py:3980)
- tap convolution 和 recurrent 主体：[同一文件 (line 3433)](/home/zhangds/workspace/gdn_repro/torch_zeus/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py:3433)
- 输入/输出投影辅助路径：[同一文件 (line 3715)](/home/zhangds/workspace/gdn_repro/torch_zeus/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py:3715)

当前 B8 路径有几个关键事实：

- 使用专门的 `_packed_gdn_tp4_bs8` 调度器；
- 内部 `TILE=2`，总共处理 4 个 tile；
- 输入投影、recurrent 计算和 output projection 有重叠调度；
- state 的读、改、写都在 kernel 内完成；
- 多个 barrier 和 prefetch 是执行时序的重要组成部分；
- 不能只看 wrapper 里的 `PROJECTION_TILES` 等常量，因为 B8 专用路径可能使用自己的硬编码调度。

1. 用当前 baseline 验证自己的理解

当前 A 的事实基线是：

- 性能：70542 cycles
- kernel：`sglang_gdn_fused_tp4_kernel`
- 两个 core，critical path 是 core1 的 70542 cycles
- 输入 fixture sha：`fc6bbb43...e4c5ed6`
- 编译源代码 sha：`9f2ba00b...ec514fd`

对应记录：

[accepted_performance.json (line 1)](/home/zhangds/workspace/gdn_repro/torch_zeus/codex_work/gdn_git_merge_20261210/deson_rerun_a/accepted_performance.json:1)

建议先跑一次 baseline，然后对照 trace 看每个阶段：

- VP：主要承担投影、向量计算和调度
- ST：state 读写及相关同步
- LD：加载历史、权重和 state
- PE：矩阵乘和投影计算
- frontend：指令解码、队列和 barrier 等等待

当前 trace 中，core1 的 `predecode_stall`、VP/ST 的 mail wait 和 occupied 时间比较突出。这说明后续优化重点大概率不只是减少 PE 算术量，还包括：

- VP/ST 之间的依赖；
- barrier 数量和位置；
- state 访问布局；
- projection 与 recurrent 阶段的重叠；
- frontend/predecode 压力。

1. 最后再读历史优化，并把每个结论映射回源码

推荐对历史优化使用下面的格式记录：

| 历史优化           | 改动对象           | 当前代码位置                             | 性能影响               | 正确性风险    |
| ------------------ | ------------------ | ---------------------------------------- | ---------------------- | ------------- |
| packed layout      | qkv/state 数据布局 | `_packed_gdn_tp4_bs8`                    | 减少搬运和重排         | index、stride |
| tap-major history  | conv history 访问  | `_load_tp4_bs8_conv_history`             | 改善连续访问           | history slot  |
| fused recurrence   | 融合 state 更新    | `sgl_gdn_tp4_tap_native_narrow_schedule` | 减少 launch 和中间结果 | 状态写回      |
| projection overlap | PE 与 VP/ST 重叠   | `_packed_gdn_tp4_bs8`                    | 隐藏投影开销           | barrier、依赖 |
| compiler flags     | 调度和 replay 行为 | Python wrapper                           | 改变硬件执行行为       | 可复现性      |

每个历史结论都要问：

- 它修改的是 layout、计算、访存，还是调度？
- 它是否影响 persistent state？
- 它的收益是否来自同一输入规模和同一 fixture？
- 是否有独立的 ablation 证据？
- 当前 B8 路径是否真的走到了这段代码？

总体来说，你的方向完全正确。更适合接手这个算子的顺序是：

```
复盘文档
  ↓
输入/输出/状态数据流
  ↓
B8 专用源码路径
  ↓
70542 baseline + trace
  ↓
历史优化逐项映射
  ↓
一次只改一个调度或布局因素
  ↓
functional + performance + 多 step state 校验
```

最初阶段的目标不应是马上找到优化点，而是能够准确回答：

> 一个 batch-8 token 从进入 kernel 到输出，经过了哪些 buffer、哪些状态、哪些 core、哪些 barrier，以及每一阶段分别花了多少 cycles？

能回答这个问题后，再做性能优化会安全得多。