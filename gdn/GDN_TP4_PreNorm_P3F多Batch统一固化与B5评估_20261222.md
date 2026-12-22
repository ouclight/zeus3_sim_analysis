# GDN TP4 Pre-Norm P3-F｜多 Batch 统一固化与 B5 评估

2026-12-22 · Qwen3.5-9B BF16 · 单层 TP4 单 rank 双核 CycleSim · 普通场景 · context 524288 · 13 个槽

本轮固定单层 Decode 的统一入口 `qw35_9b.TP4Decode`。加载后绑定一份 Head 权重、同一层的 VK 状态池以及 Pre-Norm 权重。调用者提供紧凑输入和槽号，按是否传入残差选择 RMS 或 Add。B3、B7 可由上游直接写入预留视图。旧入口、正式工具链和外部 SGLang 仓库均保持不变。

## 1. 固化的执行策略

| 实际 Batch | 默认执行 | 每步启动次数 | RMS cycles | Add cycles |
|---|---|---:|---:|---:|
| B1 | 专用 B1 | 1 | 12950 | 12740 |
| B2 | 专用 B2 | 1 | 20611 | 20904 |
| B3 | B4，末行槽号 −1 | 1 | 31311 | 31479 |
| B4 | 专用 B4 | 1 | 37783 | 37951 |
| B5 | B4 后接 B1 | 2 | 50733 | 50691 |
| B6 | 专用 B6 | 1 | 56835 | 56577 |
| B7 | B8，末行槽号 −1 | 1 | 63966 | 63798 |
| B8 | 原 B8 AOT | 1 | 68614 | 68446 |

各次启动取双核最大 cycles，同一步内相加。表内含 Pre-Norm、输入投影、卷积与递推、门控归一化和输出投影。未计编译、宿主调度、工作区复制、TP 归约与网络开销。每组连续两步的周期分别复核。

- 输入权重打包沿用 `tp4_bs8_head`。每层每 rank 一份 26 MiB 输入权重，不额外持有 balanced 副本。
- 状态由 `prepare_gdn_tp4_state` 在恢复时建立，卷积历史按 tap 和核内通道保存，FP32 递推按 V×K 保存。槽号属于每一层，模型调度方负责将序列映射到正确槽位。
- B3、B7 各补一行，槽号保持为 −1，跳过无效行更新。已提供紧凑输入和预留输入两种方式。工作区按批次和 Add 模式分别复用。
- B5 顺序执行 B4 和 B1。尾行索引单独复制 4 字节以满足设备指针对齐，结果直接写入同一输出的连续行。执行中途失败需恢复一致快照后重试。

## 2. B5 是否值得单独开发

实做一个单次启动的 B5 原型，内部依次复用 B4 与 B1 调度。末行索引使用 kernel 内偏移，消除额外的索引复制。保留原 B4 收尾同步，未重新设计五行间流水。

| B5 方案 | 启动次数 | RMS cycles | Add cycles |
|---|---:|---:|---:|
| P3-E 补齐至 B6 | 1 | 50950 | 50692 |
| 本次固化 B4+B1 | 2 | 50733 | 50691 |
| 本次 B5 单次启动原型 | 1 | 50319 | 50261 |
| 原型相对固化版节约 | 1 | 414（0.82%） | 430（0.85%） |

原型两种模式各两步，共 18 项结果与选定快照完全一致。若引入原型，需额外维护两项特化，镜像合计 158632 字节。减少一次启动可能有额外宿主收益，当前没有真实服务计时。

**建议维持 B4+B1 作为固化默认，保留单次启动原型。** 目前只证明复用原调度并合并启动可节约约 0.8%。若 B5 业务占比高，先实测两种实现从输入就绪至输出可用的延迟，再决定是否扩大镜像集合。该实验没有测定全新五行流水的性能上限。

## 3. 统一接口与状态生命周期

```python
from sgl_kernel_zeus_triton import qw35_9b as K

owner = K.prepare_gdn_tp4_state(history_cpu, state_kv_cpu).to(device)
op = K.TP4Decode(bundle, owner, pre_weight)
out, norm = op(hidden, indices, residual=residual)
```

`bundle` 依次包含 Head 输入权重、门控输出权重、卷积权重、输出 Norm 权重及 `bf16` 标签。输入为连续 BF16 [N,4096]，槽号为同设备 int32 [N]。RMS 省略 residual，Add 原地更新独立残差缓冲区。返回输出及归一化结果，池在设备上原地更新。

B3 和 B7 的生产者可用 `op.reserve(7, add=True).input_views()` 获得前七行视图，填好后调用 `op.run_prepared(7, add=True)`。实例绑定状态池，不允许对同一状态池并发修改。跨步复用实例前由调度方保证流顺序。

## 4. 验收方法

**单进程空缓存。** 一次打包，RMS 和 Add 各跑 B1～B8，每组连续执行两步，各组从自己的普通场景快照恢复。共 32 步、36 次 kernel 启动、144 项 CPU 对照，最大相对 L2 为 0.009380。全部结果的原始字节摘要与前轮已选版本一致。逐步检查未参与的槽、残差、填充行和门控设备地址。B5 每步包含两次启动。

CPU 判据沿用 atol=rtol=0.03，且相对 L2 不超过 0.03。对照版本按实际路由选择。B1、2、4、6、8 使用已验收原生快照。B3、7 使用 P3-E 的补齐结果，B5 使用 P3-E 同输入拆分结果。RMS 对照输出、Norm、历史和完整 State。Add 额外比较残差。

**动态批次。** 每种模式使用一个实例，按 B8 → B7 → B6 → B5 → B4 → B3 → B2 → B1 运行，行顺序反转。在 B7 将槽 1 复制到槽 0，B5 将槽 0 单槽导出并恢复到槽 10。B7 和 B3 直接填充预留视图。16 步共 72 项 CPU 对照通过，最大相对 L2 为 0.010465。每种模式的池地址固定，两种模式共用同一份输入权重。

动态测试交替使用普通样本的两组输入。每步 CPU 对照从上一步设备的实际状态出发，检查本步状态转移及未参与槽的完整性。未测与独立 CPU 长序列累计误差，也不能据此保证任意换批与始终固定 B8 逐位相同。此前 B1 RMS 的敏感舍入样本仍需保留。

**镜像与归档。** 首轮使用空 JIT 缓存，B1、B2、B4、B6 各生成 RMS 和 Add 镜像，共八个。B7、B8 共用原先两份 B8 AOT。构建时校验源码摘要、镜像字节、重定位点、Head 标记与池大小。统一清单为 `tp4.bundle.json`。严格模式只适用于本次固定的 N_POOL=13、EPS=1e-6、权重偏移 1.0 等特化参数。更换池大小须重新构建和验收。

**解压复验。** 从 tar.gz 解压到独立的 baselines 目录，逐一核对 310 个文件和外部环境摘要。分四组启动严格 AOT 回放，每组使用新缓存目录。36 次启动全部命中 AOT，无 JIT 编译。32 步、144 项检查再次通过，逐次启动的两个核周期与空缓存回归逐项一致。归档复验后重新校验包及环境摘要。仿真退出告警涉及的 48 个共享内存对象已确认无残留。

## 5. 文件和复现

工作区根目录为 `/home/zhangds/workspace/gdn_repro`。源码和镜像随固化包放在本地，GitHub 只提交评估报告。

| 路径 | 内容 |
|---|---|
| `baselines/prenorm_p3f.tar.gz` | 约 129 MiB 的固化包 |
| `baselines/prenorm_p3f.tar.gz.sha256` | 归档校验值 |
| `baselines/prenorm_p3f/` | 实际解压并完成严格回放的版本 |
| `baselines/prenorm_p3f/main/source/sgl-kernel-zeus-triton/python/qw35_9b/gdn/tp4_dispatch.py` | 统一调度源码 |
| `baselines/prenorm_p3f/dispatch_from_p3e.patch` | 相对 P3-E 源码的增量，已在副本验证 |
| `baselines/prenorm_p3f/evidence/` | 空缓存、连续切换、B5 原型日志及参考接入补丁 |
| `experiment_data/prenorm_p3f/` | 本轮构建脚本、试验源码及原始结果 |

归档 SHA-256 为 `02fffd0f95a9d850eca8cdbee2aee2317589ca8ee60d66eb3d8d59ceacba4791`。归档内置源码、镜像、输入、参考摘要、CPU 数学参考、回放脚本和构建证据。Python、torch_zeus、编译工具及 CycleSim 复用同一 gdn_repro 中的环境。归档单独拷到无该环境的机器不能直接运行。

在已有解压目录复核结果和重新运行严格 AOT 的方法如下。复跑需要本地 Unix socket 权限，重复执行需使用新的目录前缀。

```bash
cd /home/zhangds/workspace/gdn_repro/baselines
sha256sum -c prenorm_p3f.tar.gz.sha256
cd prenorm_p3f
sha256sum -c --quiet SHA256SUMS
sha256sum -c --quiet ENVIRONMENT.sha256
python3 verify.py replay replay18 replay27 replay36 replay45
bash replay.sh newtest
python3 verify.py replay newtest18 newtest27 newtest36 newtest45
```

## 6. 使用边界

这是算子级固化版本。验证使用带参考加载器替身的单层环境。正式部署仍需接入真实模型池的层号映射和 CUDA Prefill 状态交接，检查图回放、TP4 跨 rank 归约、长期误差及端到端延迟。P3-E 的补齐策略优先搭配上游直接写入。紧凑输入经过适配器时的搬运成本仍需在服务环境测量。没有将本次普通场景结果外推到非法槽、重复槽或其他未验证场景。
