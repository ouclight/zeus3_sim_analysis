# GDN TP4 Pre-Norm P3-E｜奇数 Batch 补齐与 AOT 实测

2026-12-22 · Qwen3.5-9B BF16 · TP4 单 rank 双核 CycleSim · 普通场景，context 524288，13 槽，连续两步

**建议 B7 优先采用补齐至 B8，B3 采用补齐至 B4，B5 暂保留 B4+B1。** 前提是上游能直接写入预留缓冲区，或端到端测试确认补齐开销小于节省的时间。此次新增可选适配器，保留 P3-D 默认行为和现有融合 kernel。

## 1. 同输入实测

每个 Batch 分别运行补齐、拆分和满批对照。补齐使用一个无效槽，满批对照使用全部有效槽。表中为每步各 kernel 双核最大 cycles 之和。每项连续两步，周期一致。正数表示补齐更快。

| Batch | 模式 | P3-D 拆分 | P3-E 补齐 | 同尺寸满批 | 补齐相对拆分节约 | 周期降幅 |
|---|---|---:|---:|---:|---:|---:|
| **B7** | RMS | 69785 | **63966** | 68614 | **5819** | **8.34%** |
| **B7** | Add | 69317 | **63798** | 68446 | **5519** | **7.96%** |
| B3 | RMS | 33561 | **31311** | 37783 | 2250 | 6.70% |
| B3 | Add | 33644 | **31479** | 37951 | 2165 | 6.44% |
| B5 | RMS | **50733** | 50950 | 56835 | −217 | −0.43% |
| B5 | Add | **50691** | 50692 | 56577 | −1 | −0.002% |

B5 Add 仅相差 1 cycle，无法据此判断服务延迟高低。B5 补齐少一次启动，若上游已经提供补齐缓冲区，可以继续实测端到端延迟再定选型。

## 2. B7 为什么比完整 B8 更快

B7 RMS 的实测分解如下。三行均按执行顺序列出，未计宿主间隔。

| 调度 | 第一次启动 | 第二次启动 | 每步总计 |
|---|---:|---:|---:|
| B6+B1 | B6 56835 | B1 12950 | 69785 |
| 满 B8 | B8 AOT 68614 | — | 68614 |
| B7 补齐 | B8 AOT 63966 | — | 63966 |

原先按满 B8 估计只能节省 1171 cycles。实际末行被屏蔽后又少了 4648 cycles，合计 5819。Add 同样比满批少 4648 cycles。两种模式、每种两步，补齐调用共 4 次，日志均有 `aot_bundle_hit`，没有改动 B8 的源码、镜像或清单。两种模式的慢核都是 Core 1。

在 `sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py` 的 `_hybrid_bs8` 中，最后一组槽号共同决定是否走双行快速路径。第 8 行使用 int32 的 −1。无符号范围检查判定该行无效，最后一组转入逐行判断。

- 第 7 行仍正常更新自己的卷积历史和递推 State。
- 第 8 行预取地址用安全槽替代，随后跳过该行卷积与递推更新，写零中间结果。末两行输出投影仍执行。未向槽 0 写入虚拟行的历史或 State。
- 对照 Core 1 的 RMS 日志，满批与补齐的 VP 命令数为 951 和 871，ST 为 86 和 83，DMA 字节数为 4519332 和 3988132。4648 cycles 是末组整个分支变化的净收益，不能将其全部归到某条指令。

B3 和 B5 使用 `_head_b46` 的尾对逐行检查。补齐相对满批分别少 6472 和 5885 cycles。B3 由此超过 B2+B1，B5 仅接近 B4+B1。

## 3. 无效行、状态和数值验证

| 验证 | 结果 |
|---|---|
| 无效行 | 每步检查槽号仍为 −1，补齐的隐藏向量、Norm、输出及 Add 残差均为零 |
| 未参与的槽 | 每步全量检查卷积历史、FP32 State，均与初始值逐项一致 |
| 与 P3-D 拆分对照 | 三种 Batch、两种模式、两步共 54 项，输出、Norm、历史、完整 State 及 Add 残差均零容差一致 |
| 与满批对照 | 末行改为真实输入和有效独立槽，前 N 行输出、Norm、残差及其对应有效槽的历史与 State 均逐项一致 |
| CPU 数学参考 | 补齐和拆分各 54 项通过，补齐最大相对 L2 为 0.009380。沿用仓库 atol、rtol 和相对 L2 上限 0.03 |
| B8 → B7 → B1 | RMS、Add 均通过，27 项结果零容差一致，权重、门控和两个池的地址保持不变 |

切换验证先以完整 B8 开始，随后将序列 6 从槽 7 复制到槽 0。B7 有效槽重排为 `[4,2,5,3,1,6,0]`，最后补 `-1`。此时真实第 7 行使用槽 0，可检查虚拟行是否污染同一槽。B7 对照 B8 已验收第二步的对应行与槽，B1 从迁移后的槽 0 继续，另以规范快照恢复后独立执行 B1 对照。

本轮零容差结果限于实测输入。P3-D 的敏感性样本已说明 B1 与 B8 的 RMSNorm 归约、乘法顺序不同，部分输入会在 BF16 舍入后相差一个元素。不能承诺任意输入下补齐和拆分逐位等价。

## 4. 补齐成本与接入方式

新增 `qw35_9b/gdn/tp4_padding.py` 中的 `PaddedDecode`。每个并发执行流使用独立实例，在初始化时分配 N+1 行缓冲区，隐藏向量和可选残差清零，槽号初始化为 −1。执行时只覆盖前 N 行，输出和 Norm 返回前 N 行视图。

**已有紧凑输入**可直接调用适配器。每步复制隐藏向量和槽号。Add 还要复制残差并将更新值写回调用方。下表按复制的有效载荷计算，不含读写放大、初始化和分配器开销。

| Batch | RMS 每步复制 | Add 每步复制 |
|---|---:|---:|
| B3 | 24588 B | 73740 B |
| B5 | 40980 B | 122900 B |
| B7 | 57372 B | 172060 B |

**上游可直接写入时**，通过 `input_views()` 取得前 N 行视图，在同一流准备输入，然后调用 `run_prepared()`。Add 残差在借用的视图中原地更新。跨 Batch 测试采用此入口。测试用 CPU 输入填充视图，验证了接口和结果，未改动真实上游生产者。

```python
from sgl_kernel_zeus_triton.qw35_9b.gdn.tp4_padding import PaddedDecode

adapter = PaddedDecode(7, device, add=True)
hidden, indices, residual = adapter.input_views()
# 上游在同一流写入七行输入、槽号和残差，保留第八行。
output, normalized = adapter.run_prepared(bundle, owner, pre_weight)
```

CycleSim 的 kernel 周期未覆盖框架 copy、分配、启动间空隙、宿主调度和跨 rank 通信。P3-D 也有尾行索引复制。B7 RMS 和 Add 分别能容纳 5819 和 5519 cycles 的额外净开销。若实际额外成本超过该值，补齐不再有整步优势。正式切换前建议在部署环境测从输入就绪至输出可用的延迟，优先比较上游直接写入方案和 P3-D。未测真机、图回放、整模型或实际 TP4 通信。

## 5. 复核

本地目录为 `/home/zhangds/workspace/gdn_repro/experiment_data/prenorm_p3e`。`padding_from_p3d.patch` 相对 P3-D 的 `main/source`，已在副本重新应用并核对全部 Python 源码。原有版本摘要复查通过。验收日志中退出告警列出的 48 个共享内存名称已无残留。

```bash
cd /home/zhangds/workspace/gdn_repro/experiment_data/prenorm_p3e
sha256sum -c --quiet SHA256SUMS
python3 patch.py
../../python-env/bin/python -B verify.py
```

保留原仿真环境、已验收的 JIT 缓存和 AOT 文件后，可用新目录前缀复跑。需要本地 Unix socket 权限。

```bash
set -e
for m in rms add
do
    for n in 7 3 5
    do
        bash sequence.sh "nextb${n}${m}" "$n" "$m"
    done
    bash switch.sh "nextswitch${m}" "$m"
done
../../python-env/bin/python -B verify.py next
```

主结果见 `results.json` 与 `verify.log`。每个 `b{N}{mode}` 目录保留两个执行步骤的对照张量、CPU 比对和模拟器日志。`switchrms`、`switchadd` 保留连续执行和换槽记录。
