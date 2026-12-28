# Qwen3.5-9B TP4 ｜ Pre-Norm + GDN 单文件交付与模型集成

**可按一个 Python 源文件和本说明交接。** 适用已具备 Zeus Triton JIT 环境的 BF16 单层 Decode。把 `sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py` 放入模型工程可导入目录，直接调用其中的权重打包、状态管理和融合入口。原模型代码仍负责接入调用、序列槽位和 TP 归约。

| 支持范围 | 约定 |
|---|---|
| 模型和并行度 | Qwen3.5-9B，TP4，每 rank 两核 |
| Batch | 1、2、4、6、8，传入真实行数。其他行数在发射前拒绝 |
| 模式 | RMSNorm，或带残差原地更新的 Add RMSNorm |
| 编译 | 纯 JIT，按 Batch 和模式特化。固定其余参数时共 10 种组合 |
| 单步 | 一次融合 Kernel，输出为 TP 归约前的部分和与前置归一化结果 |
| 权重与状态 | tp4_bs8_head，卷积历史与 FP32 V×K 状态常驻 |

## 1. 加载环境

沿用模型工程的 PyTorch、torch_zeus、Zeus 版 Triton、sgl_kernel_zeus_triton 原生 JIT 后端、zecc、zeus-compiler 和设备运行库。编译器子进程须能读到同一份源码及其运行依赖。建议将源码放在独立目录，保留文件名。无需另交 tp4_dispatch、tp4_decode、tp4_slots、tp4_state、Norm 源码、SGLang 补丁或预编译镜像。

在已激活模型环境的 shell 中切到源码所在目录，启动模型前执行以下命令。

```bash
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
export ZECC_KERNEL_MODE=jit
unset ZECC_AOT_BUNDLE
export ZECC_JIT_LOG=1
python -c 'import torch_zeus, sgl_gdn_in_proj_conv_recurrent_o_proj_triton as g; print(g.__file__)'
sha256sum sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py
```

若工程中已有同名模块，请确认打印的路径指向本次交付的文件，再核对摘要。

交付源码 SHA-256 为 `ea2132adfa77447adcd819b6880bbf38c4366db693daa890c47947bbe51846d6`。验收用原始冻结编译器 `29102d73750956d09f64698908b6a47b34d306266763767dbbb5fea55668f44e`。源码不追加 `--l2-isolate-store-reloads`，模型进程的额外编译参数也应排除它。首次验证建议使用独立的空 JIT 缓存。保留 `ZECC_JIT_LOG=1` 确认启动路径，正式服务可按需关闭。

## 2. 每层加载一次权重

下例接收 **TP 切分后、尚未打包** 的局部权重。先将当前进程绑定到本 rank 对应的 Zeus 设备。输入投影行顺序为 Q、K、V、Z，门控矩阵顺序为 B、A。若模型存储顺序不同，先恢复表中顺序再传参。

| 参数 | 形状 | 约定 |
|---|---|---|
| qkvz_cpu | [3072, 4096] | CPU BF16，Q/K/V/Z 行数为 512/512/1024/1024 |
| ba_cpu | [16, 4096] | CPU BF16，前 8 行 B，后 8 行 A |
| a_log、dt_bias | 各 8 个元素 | 建议 CPU FP32，传原始 A_log，不要预先求指数 |
| out_proj_cpu | [4096, 1024] | CPU BF16，本 rank 的输出投影 |
| conv | [2048, 4] | 原始四 tap 卷积权重，加载时转换为 BF16 |
| gate_norm | [128] | GDN 内部门控 Norm 权重 |
| pre_weight | [4096] | 前置 RMSNorm 原始 BF16 权重，内部计算 1 + weight，EPS 为 1e-6 |

```python
import torch
import torch_zeus
import sgl_gdn_in_proj_conv_recurrent_o_proj_triton as gdn

def load_layer(device_index, qkvz_cpu, ba_cpu, a_log, dt_bias,
               out_proj_cpu, conv, gate_norm, pre_weight):
    torch.zeus.set_device(device_index)
    device = torch.device("zeus", device_index)
    qkv, z = qkvz_cpu.split((2048, 1024), dim=0)
    b, a = ba_cpu.split((8, 8), dim=0)
    bundle = gdn.pack_tp4_weights(
        qkv=qkv, z=z, a=a, b=b, a_log=a_log, dt_bias=dt_bias,
        out_proj=out_proj_cpu, conv=conv, gate_norm=gate_norm,
    )
    pre = pre_weight.detach().to(device=device, dtype=torch.bfloat16).contiguous()
    return bundle, pre
```

若卷积参数形状为 [2048, 1, 4]，调用前使用 `conv.squeeze(1)`。不要给已打包的权重手工改布局标记。模型若另有 Prefill 或回退路径，需确认这些路径支持相应权重格式。

## 3. 建立当前层的状态池

`history_cpu` 是 BF16 [pool, 2048, 3] 的通道优先卷积历史。`state_kv_cpu` 是 FP32 [pool, 8, 128, 128] 的 K×V 状态。两者按同一套槽号组织。即使最后两维长度相同，K×V 与 V×K 的语义也不同。

```python
def bind_layer(bundle, pre, history_cpu, state_kv_cpu):
    owner = gdn.prepare_gdn_tp4_state(history_cpu, state_kv_cpu).to(pre.device)
    return owner, gdn.TP4Decode(bundle, owner, pre)
```

每层每个并发上下文持有一份 owner 与 op。权重可以共享。新序列可用零状态，接续 Prefill 时必须导入该层真实历史和状态。转换只在初始化或恢复时进行，逐步执行沿用同一 owner。验收池容量为 13，改变容量会触发新的特化，需在实际容量下验收。

## 4. 接入 Decode

在原先执行前置归一化的位置传入未归一化的 hidden。跳过原来的独立 Norm、GDN 和重复残差加法。以下两种方式每步只选一种。

```python
# RMSNorm
out, norm = op(hidden, slot_indices)

# 或 Add RMSNorm
out, norm = op(hidden, slot_indices, residual=residual)
```

- hidden、可选 residual 为连续 BF16 [B,4096]，slot_indices 为连续 int32 [B]，均位于该 rank 的 Zeus 设备，输入首地址按 4 KiB 对齐。不要用有偏移且未对齐的切片。residual 单独分配。
- slot_indices 逐行指定状态池槽位，使用有效且互异的槽号。换批时维护序列到槽号的映射。B3、B5、B7 需由调用方另行调度。
- out 和 norm 都是 BF16 [B,4096]。out 由上层按模型原有 TP4 分组执行归约，norm 是前置归一化后的数据。Add 会将 residual + hidden 的 BF16 舍入值写回 residual，返回值不额外包含残差。卷积历史和递推状态原地更新。
- 仅在调度器独占对应槽位且前序设备操作完成时调用 `owner.copy_slot(destination, source)`、`owner.reset_slot(slot)`、`gdn.export_slot(owner, slot)` 或 `gdn.restore_slot(owner, slot, history, state)`。单槽导入导出使用 CPU 标准布局，去掉 pool 维。异常后从一致快照恢复。
- 预热时使用独立池和残差副本，避免污染真实序列。常规验收建议先检查每步只发射一次 `sglang_norm_gdn_fused_tp4_kernel`，无 AOT 命中，再复核输出、Norm、残差、历史、完整 State 和未触及槽。

## 5. 单文件可行性与验收边界

旧包主文件依赖多 Batch 版的 `validate_pre_norm(batch=...)` 和 `pre_norm_write_tp4(ROWS_PER_CORE=...)`。原始环境中的同名函数只适配 B4。此交付文件内置相应实现、权重打包及调度入口，模型侧不需要替换公共 Norm 模块。一个源文件仍允许按形状和模式编译专用代码。

以下为单层双核 CycleSim 普通场景的基线与单文件实测值，两者逐核一致。表内取慢核周期，排除编译、宿主调度与 TP 归约。

| Batch | RMSNorm cycles | Add RMSNorm cycles |
|---|---:|---:|
| B1 | 12,950 | 12,740 |
| B2 | 20,611 | 20,904 |
| B4 | 37,786 | 37,954 |
| B6 | 60,725 | 60,468 |
| B8 | 78,519 | 78,351 |

- 采用原始冻结编译器，从本文件直接打包权重，未加载旧交接包中的模型辅助代码。10 个 JIT 特化均实际编译，代码段摘要与已验收基线相同。静态 20 步共 90 项 CPU 对照通过，输出、Norm、历史、完整 State 和 Add 残差摘要与基线一致。另验证了 B0、B3、B5、B7、B9 在发射前被拒绝。
- 新进程中两种模式各连续运行 B8 → B6 → B4 → B2 → B1，10 次磁盘缓存命中，45 项 CPU 对照通过，包含槽位复制及导出恢复。全程 30 步、30 次发射、0 次 AOT 命中。最大相对 L2 为 0.011606，阈值 0.03。仿真退出时有共享内存清理提示，复核相应 36 个名称均无对象残留。
- 此次验证范围限于单层算子。模型团队仍需在目标版本上检查调用点、真实 Prefill 交接、跨层槽位映射、TP 归约、图回放及长期误差。其他编译器或槽数的周期可能不同。
