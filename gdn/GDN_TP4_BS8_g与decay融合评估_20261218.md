# GDN TP4 BS8｜从输入投影 a 到 decay 的 VP 融合评估

2026-12-18 · 512K · tp4_bs8_head · CycleSim

**State 计算使用 decay。g 只是 exp 的输入。** 在当前 p1_mix 上，两种把乘法和指数写在一起的方案都没有减少 VP 指令，普通场景分别慢了 6,212 和 2,285 cycles。建议保留 69,975 cycles 的调度。

[双核门控指令明细](GDN_TP4_BS8_g与decay_VP指令_20261218.tsv) · [基线验收](GDN_TP4_BS8_P1_P2_归约优化研究与69975cycles验收_20261217.md)

## 一、谁使用 g

本机文件为 gdn_repro/experiment_data/candidates/p1_mix/sgl-kernel-zeus-triton/python/qw35_9b/gdn/sgl_gdn_in_proj_conv_recurrent_o_proj_triton.py。以下结论限定于 B8 且 HEAD_PACK 为真的路径。

- L350、414–431 在打包时计算并缓存 ae = exp(A_log)。这是权重常量。decay 中的 exp 依赖动态输入 a，每步都要算。
- L3780–3788 从输入投影的 FP32 result 取每行 4 个 a 和 4 个 b。每核每 tile 两行。g 和 beta 作为本地值返回，QKV 和 Z 另行舍入。该分支不写 g_ptr。外层仍创建 g 张量并传入以兼容接口。
- L3866、3873、3880–3888、3947 取 local_gate[0]，在发射可用的下一次投影后计算 decays = tl.exp(gates)。每核 4 个 tile，每次处理 8 个 FP32 值。保留 g 的代价主要是核内中间值的存活期，合并无法省掉本来就没有的全局写回与重读。
- L3825、3831、3927、3933 对 decays 按行切分，L3616、3646–3659 按 Head 取 d0、d1。L3483–3485 用 d 缩放估计，L3541–3543 用 d 衰减旧 State。L3490 的 Delta 函数虽然接收 decay 参数，函数体只用 beta、value 和 estimate。

```text
a → a + dt_bias → softplus → × (−ae) → g → exp → d
b → sigmoid → beta
estimate = sum_Dk(S_old * k) * d
delta    = beta * (v - estimate)
S_new    = S_old * d + delta[:, None] * k[None, :]
```

基线归档 kernel.ttir 首个 tile 的 L377、379、404 对应 arith.mulf → tt.reshape → math.exp。乘法结果只经 reshape 送入 exp。四次 math.exp 见 L404、1080、1753、2430。若直接把 g 代入 State 公式，会把对数衰减量当成乘法系数。

## 二、两种源码合并的实测结果

令 sp = softplus(a + dt)。基线先算 g = −ae × sp，再按原有调度算 exp(g)。decay_pub 在 publish 内用 tl.exp(-ae[None, :] * tl.zeus.softplus(a + dt[None, :])) 直接生成 decay，之后计算 beta。decay_late 在 publish 返回 sp，把乘法移到原 exp 位置，计算 tl.exp(-aexp_value[None, :] * sp)。两版保留 FP32 和原有非线性函数。

| 版本 | 两步均为 Core 0 / Core 1 | 相对基线 | 门控 VP 命令 | 门控覆盖 | exp 覆盖 | PE/VP 重叠 |
|---|---:|---:|---:|---:|---:|---:|
| p1_mix | 69,866 / 69,975 | — | 37 | 1,987 | 488 | 7,000 |
| decay_pub | 76,078 / 76,187 | +6,212 | 37 | 1,991 | 492 | 4,808 |
| decay_late | 72,151 / 72,260 | +2,285 | 37 | 2,048 | 492 | 7,089 |

统计取 ordinary 首步 Core 1，覆盖按命令时间区间并集计算。门控包括 beta。三版全核各 923 条正时长 VP 命令，其中门控均为 1 条取负、4 条加法、8 条 softplus 相关命令、4 条乘法、12 条 sigmoid 相关命令和 8 条 exp 相关命令。

## 三、为什么合并后没有提速

**当前编译产物仍分开发射。** 以基线首个 tile 为例，post-inject-sync.mlir 中 softplus 的两条 VP 配置为 %252、%253。随后 %257 做独立的乘法。exp 使用 %338 加载参数，%339 的两段流水分别启用 `Mul|Floor|Sum1|TensorOut` 和 `Param|Mul|Sum1|Shift`。指数计算本身已使用乘法和分段参数。两种改写中，逐 Head 乘法都仍有独立的 PC。源码内联没有让这条乘法消失。这只说明当前编译结果，不排除其他硬件映射。

**执行顺序影响整步。** 首 tile 基线的乘法在 [3533,3604)，随后 beta 完成于 3764。第二次输入投影在 4218 启动，exp 在 [4237,4359) 与 PE 并行。decay_pub 把 exp 提到 [3644,3767)，beta 完成推迟到 3927，第二次投影推迟到 4381。整步 PE/VP 重叠减少 2,192 cycles。基线 4 个 tile 的 exp 共覆盖 488 cycles，其中仅 326 cycles 没有其他 VP 命令活动。

decay_late 反而让第二次投影提前 108 cycles，但第 3 到第 4 个同类 CT_MAIL（指令字末尾 95）结束时刻的间隔由 16,360 增至 18,757 cycles。该段增加 2,397 cycles。两版全程 VP 忙时分别为 55,757 和 56,017，空闲分别为 14,218 和 16,243。增加的 2,285 cycles 中有 2,025 来自 VP 空闲增加。时间线能定位回退区间，尚未逐条证明所有新增等待的来源。

## 四、验收和下一步

三版运行编号依次为 r20261217_164019_8e520fdd、r20261218_145723_78725c59、r20261218_145723_d9742cab。两组新实验各通过 10 项 CPU、4 项核级检查和 10 组与冻结 A 的逐字节比较。两步计时一致。普通场景均回退，未扩展到 edge、六场景和独立复测。用相同编译选项加位置与同步诊断重建三版，核对代码段与归档一致，再用 PC、指令字和位置链映射双核共 222 条门控命令。附表 lines 列为候选源文件行号。

后续若继续优化，优先保留 exp 的原发射位置，先检查编译器能否在不改变 FP32 舍入顺序的前提下，把逐 Head 系数乘法并入指数前处理。验收要同时检查独立乘法 PC 是否减少、末次 PE 是否提前和多步 State 是否逐字节一致。直接给 softplus 与 exp 拟合一张复合表会引入按 Head 参数和额外近似，当前严格复现目标下不推荐。
